import base64
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from django.conf import settings

from users import devices
from users.errors import MobileError
from users.push.preview import encode, public_key
from users.v1.personal import ErrorSerializer, PersonalView


class DeviceSummary(serializers.Serializer):
    """Expose only the caller's current sign-ins."""

    device_id = serializers.UUIDField()
    session_id = serializers.UUIDField()
    platform = serializers.CharField()
    model = serializers.CharField()
    os_version = serializers.CharField()
    app_version = serializers.CharField()
    last_seen_at = serializers.DateTimeField()
    current = serializers.BooleanField()
    session_started_at = serializers.DateTimeField()


class Snapshot(serializers.Serializer):
    """Registration versions and non-sensitive preferences."""

    device_id = serializers.UUIDField()
    session_id = serializers.UUIDField()
    token_generation = serializers.IntegerField()
    registration_revision = serializers.IntegerField()
    push_provider = serializers.CharField()
    has_push_token = serializers.BooleanField()
    notifications_enabled = serializers.BooleanField()
    timezone = serializers.CharField()
    local_unread = serializers.IntegerField()
    apns_environment = serializers.CharField()


class RegistrationConflict(ErrorSerializer):
    """Ordinary revision conflicts include the latest caller snapshot."""

    device_id = serializers.UUIDField(required=False)
    session_id = serializers.UUIDField(required=False)
    token_generation = serializers.IntegerField(required=False)
    registration_revision = serializers.IntegerField(required=False)
    push_provider = serializers.CharField(required=False)
    has_push_token = serializers.BooleanField(required=False)
    notifications_enabled = serializers.BooleanField(required=False)
    timezone = serializers.CharField(required=False)
    local_unread = serializers.IntegerField(required=False)
    apns_environment = serializers.CharField(required=False)


class Withdrawal(serializers.Serializer):
    """Require a known generation before clearing the caller's token."""

    expected_token_generation = serializers.IntegerField(min_value=0, max_value=2**31 - 1)


class Registration(Withdrawal):
    """Validate the entire registration intent before entering the lock hierarchy."""

    session_id = serializers.UUIDField()
    operation_id = serializers.UUIDField()
    recovery_id = serializers.UUIDField(required=False, allow_null=True)
    expected_registration_revision = serializers.IntegerField(min_value=0, max_value=2**31 - 1)
    push_token = serializers.RegexField(
        r"^[a-zA-Z0-9_:.-]+\Z",
        max_length=512,
        required=False,
        allow_null=True,
        trim_whitespace=False,
        write_only=True,
    )
    push_provider = serializers.ChoiceField(choices=["apns", "fcm"], allow_null=True, allow_blank=True)
    apns_environment = serializers.ChoiceField(choices=["sandbox", "production"], allow_null=True, allow_blank=True)
    notifications_enabled = serializers.BooleanField()
    preview_kid = serializers.CharField(max_length=16, required=False, allow_null=True, trim_whitespace=False)
    preview_pubkey = serializers.CharField(max_length=87, required=False, allow_null=True, trim_whitespace=False)
    os_version = serializers.CharField(max_length=32)
    app_version = serializers.CharField(max_length=32)
    locale = serializers.CharField(max_length=16)
    timezone = serializers.CharField(max_length=64)
    local_unread = serializers.IntegerField(min_value=0, max_value=2**31 - 1)

    def validate_timezone(self, value):
        """Require an installed IANA time zone."""
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise serializers.ValidationError("Invalid time zone") from exc
        return value

    def validate(self, attrs):
        family = self.context["request"].family
        provider = attrs["push_provider"]
        token = attrs.get("push_token")
        key, kid = attrs.get("preview_pubkey"), attrs.get("preview_kid")
        if settings.REVIEW_ENVIRONMENT and any(
            self.initial_data.get(field) is not None
            for field in (
                "push_provider",
                "push_token",
                "preview_pubkey",
                "preview_kid",
                "recovery_id",
                "push_recovery",
                "apns_environment",
            )
        ):
            raise serializers.ValidationError("Push is disabled on review")
        expected = "apns" if family.device.platform == "ios" else "fcm"
        if (provider or token) and provider != expected:
            raise serializers.ValidationError("Provider does not match platform")
        if (provider == "apns") != bool(attrs["apns_environment"]):
            raise serializers.ValidationError("Invalid APNs environment")
        if attrs.get("recovery_id") and not token:
            raise MobileError("token_ownership_conflict", 409)
        if key or kid:
            try:
                raw = base64.urlsafe_b64decode((key or "") + "=")
                if encode(raw) != key:
                    raise ValueError
                public_key(raw, kid or "")
            except ValueError as exc:
                raise serializers.ValidationError("Invalid preview key") from exc
            attrs["preview_pubkey"] = raw
        return attrs


class RevokeRequest(serializers.Serializer):
    """Confirm exactly one sign-in on the selected installation."""

    operation_id = serializers.UUIDField()
    expected_session_id = serializers.UUIDField()


class RevokeOthersRequest(serializers.Serializer):
    """Supply only the original sign-ins shown on the confirmation screen."""

    operation_id = serializers.UUIDField()
    expected_session_ids = serializers.ListField(child=serializers.UUIDField(), allow_empty=False)


class RevokeResult(serializers.Serializer):
    """Return the immutable outcome of the first commit."""

    revoked = serializers.ListField(child=serializers.UUIDField())
    skipped = serializers.ListField(child=serializers.UUIDField())


class Devices(PersonalView):
    """List active devices for the current user."""

    serializer_class = DeviceSummary

    @extend_schema(responses=DeviceSummary(many=True))
    def get(self, request):
        """List current and remote sign-ins."""
        return Response(devices.devices_for(request.family))


class CallerDevice(PersonalView):
    """Reject other installations even when signed into the same account."""

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.family.device_id != kwargs["device_id"]:
            raise MobileError("not_found", 404)


class Register(CallerDevice):
    """Read and conditionally update registration state."""

    serializer_class = Registration

    @extend_schema(responses=Snapshot)
    def get(self, request, **kwargs):
        """Fetch the latest version pair for an ordinary rebase."""
        return Response(devices.snapshot(request.family.device))

    @extend_schema(responses={200: Snapshot, 409: RegistrationConflict})
    def put(self, request, **kwargs):
        """Commit or replay one immutable registration operation."""
        return Response(devices.register(request.family, self.validated(request)))


class Withdraw(CallerDevice):
    """Clear the provider registration independently of logout."""

    serializer_class = Withdrawal

    @extend_schema(request=Withdrawal, responses={204: None, 409: RegistrationConflict})
    def delete(self, request, **kwargs):
        """Withdraw only a matching generation."""
        devices.withdraw(request.family, self.validated(request))
        return Response(status=204)


class RevokeDevice(PersonalView):
    """Remotely end one confirmed session."""

    serializer_class = RevokeRequest

    @extend_schema(responses={200: RevokeResult, 409: ErrorSerializer})
    def post(self, request, device_id):
        """Skip replaced sign-ins and the calling family."""
        data = self.validated(request)
        return Response(
            devices.revoke(request.family, data["operation_id"], [data["expected_session_id"]], device_id)
        )


class RevokeOthers(PersonalView):
    """End only confirmed remote sign-ins."""

    serializer_class = RevokeOthersRequest

    @extend_schema(responses={200: RevokeResult, 409: ErrorSerializer})
    def post(self, request):
        """Persist the original set and replay its result."""
        data = self.validated(request)
        return Response(devices.revoke(request.family, data["operation_id"], data["expected_session_ids"]))
