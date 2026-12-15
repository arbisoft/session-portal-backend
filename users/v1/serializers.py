from rest_framework import serializers

from django.contrib.auth import get_user_model
from django.db.models import Q

from events.visibility import client_for, visible_events_for

User = get_user_model()


class LoginUserSerializer(serializers.Serializer):
    """Serializer for the login user"""

    auth_token = serializers.CharField(required=True)


class EmailLoginSerializer(serializers.Serializer):
    """Serializer for email/password login"""

    email = serializers.EmailField(required=True)
    password = serializers.CharField(required=True, write_only=True)


class UserSearchSerializer(serializers.ModelSerializer):
    """Serializer for user search results"""

    full_name = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ("id", "first_name", "last_name", "full_name", "email")

    @staticmethod
    def get_full_name(obj) -> str:
        """Full name of the user, falling back to the email because Google-created usernames are synthesized"""
        return obj.get_full_name() or obj.email


class CurrentUserSerializer(UserSearchSerializer):
    """Serializer for the authenticated user's basic information"""

    class Meta(UserSearchSerializer.Meta):
        fields = UserSearchSerializer.Meta.fields + ("is_staff", "avatar", "unread_notifications")
        read_only_fields = fields

    avatar = serializers.URLField(source="profile.avatar_url", default=None, read_only=True)
    unread_notifications = serializers.SerializerMethodField()

    def get_unread_notifications(self, user) -> int:
        """Count only unread rows still visible to this principal."""
        request = self.context.get("request")
        eligible = visible_events_for(user, client=client_for(request) if request else "mobile")
        return (
            user.notifications.filter(read_at=None)
            .filter(Q(type="system", event=None) | Q(event__in=eligible))
            .count()
        )


class DeviceSerializer(serializers.Serializer):
    """Describe one installation without carrying provider credentials."""

    device_id = serializers.UUIDField()
    platform = serializers.ChoiceField(choices=["ios", "android"])
    model = serializers.CharField(max_length=64, required=False, allow_blank=True)
    os_version = serializers.CharField(max_length=32, required=False, allow_blank=True)
    app_version = serializers.CharField(max_length=32, required=False, allow_blank=True)
    locale = serializers.CharField(max_length=16, required=False, allow_blank=True)
    timezone = serializers.CharField(max_length=64, required=False, allow_blank=True)


class LoginSerializer(serializers.Serializer):
    """Require an ordered attempt and installation identifier for every sign-in."""

    login_seq = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    login_attempt_id = serializers.UUIDField()
    device = DeviceSerializer()
    installation_secret = serializers.JSONField(required=False, allow_null=True, write_only=True)


class GoogleLoginSerializer(LoginSerializer):
    """Carry the signed Google proof without trimming it."""

    id_token = serializers.CharField(write_only=True, max_length=16384, trim_whitespace=False)


class ReviewLoginSerializer(LoginSerializer):
    """Reject remote notification material on review accounts."""

    def to_internal_value(self, data):
        values = super().to_internal_value(data)
        for container in (data, data["device"]):
            for field in ("push_token", "push_provider", "push_recovery", "preview_pubkey", "preview_kid"):
                if container.get(field) is not None:
                    raise serializers.ValidationError({field: "Remote notifications are unavailable in review."})
        return values

    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, trim_whitespace=False, max_length=1024)


class LogoutSerializer(serializers.Serializer):
    """Accept the refresh credential independently of access expiry."""

    refresh = serializers.CharField(write_only=True, max_length=4096)


class RefreshSerializer(LogoutSerializer):
    """Require installation binding before any rotation or reuse decision."""

    installation_secret = serializers.JSONField(required=False, allow_null=True, write_only=True)


class RecoverySerializer(serializers.Serializer):
    """Bind a pending ownership recovery to one token and operation."""

    operation_id = serializers.UUIDField()
    recovery_id = serializers.UUIDField()
    token_hash = serializers.RegexField(r"^[a-f0-9]{64}$")


class ReattestSerializer(RefreshSerializer):
    """Pair a refresh credential with a fresh proof and optional recovery."""

    id_token = serializers.CharField(write_only=True, max_length=16384, trim_whitespace=False)
    push_recovery = RecoverySerializer(required=False, allow_null=True)


class RevokeSerializer(serializers.Serializer):
    """Scope a deferred revocation to one immutable family."""

    session_id = serializers.UUIDField()
    revoke_credential = serializers.CharField(write_only=True, trim_whitespace=False, max_length=64)
