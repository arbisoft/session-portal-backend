import re

from drf_spectacular.utils import OpenApiParameter, PolymorphicProxySerializer, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from django.db import transaction
from django.utils.decorators import method_decorator

from users import inbox, subscriptions
from users.v1.personal import ErrorSerializer, PersonalView


class Mutation(serializers.Serializer):
    """Immutable desired-state operation."""

    mutation_id = serializers.UUIDField()
    base_revision = serializers.IntegerField(min_value=0, max_value=2**63 - 1)


class FollowRequest(Mutation):
    """Subscribe or unsubscribe without toggling twice on replay."""

    following = serializers.BooleanField()


class FollowResult(serializers.Serializer):
    """Committed subscription revision."""

    following = serializers.BooleanField()
    revision = serializers.IntegerField()
    mutation_id = serializers.UUIDField()


class Subscription(serializers.Serializer):
    """Resolved target and current state."""

    type = serializers.ChoiceField(choices=list(subscriptions.TARGETS))
    id = serializers.IntegerField()
    name = serializers.CharField()
    following = serializers.BooleanField()
    revision = serializers.IntegerField()


class QuietHours(serializers.Serializer):
    """Device-local interval boundaries."""

    start = serializers.TimeField(format="%H:%M")
    end = serializers.TimeField(format="%H:%M")


class Preferences(serializers.Serializer):
    """Account controls including per-field revisions."""

    new_sessions = serializers.BooleanField()
    followed = serializers.BooleanField()
    show_previews = serializers.BooleanField()
    quiet_hours = QuietHours(allow_null=True)
    field_revisions = serializers.DictField(child=serializers.IntegerField())


class PreferenceRequest(Mutation):
    """Change exactly one field with a strictly typed value."""

    field = serializers.ChoiceField(choices=subscriptions.FIELDS)
    value = serializers.JSONField(
        allow_null=True, help_text="Boolean, or quiet hours {start, end} in HH:MM or null."
    )

    def validate(self, attrs):
        value = attrs["value"]
        if attrs["field"] == "quiet_hours":
            if value is not None and (
                not isinstance(value, dict)
                or set(value) != {"start", "end"}
                or not all(
                    isinstance(v, str) and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", v)
                    for v in value.values()
                )
            ):
                raise serializers.ValidationError("Expected two HH:MM times or null")
        elif not isinstance(value, bool):
            raise serializers.ValidationError("Expected boolean")
        return attrs


class PreferenceResult(serializers.Serializer):
    """Canonical value of the submitted field."""

    field = serializers.CharField()
    value = serializers.JSONField(allow_null=True)
    revision = serializers.IntegerField()
    mutation_id = serializers.UUIDField()


class Follows(PersonalView):
    """Synchronize recent desired states, including tombstones."""

    serializer_class = Subscription

    @extend_schema(responses=Subscription(many=True))
    def get(self, request):
        """Return visible follow targets."""
        return Response(subscriptions.follows(request.user))


class Follow(PersonalView):
    """Set one target's desired state."""

    serializer_class = FollowRequest

    @extend_schema(responses={200: FollowResult, 404: ErrorSerializer, 409: ErrorSerializer})
    def put(self, request, kind, target_id):
        """Apply a revision-checked subscription change."""
        return Response(subscriptions.mutate(request.user, self.validated(request), (kind, target_id)))


class Settings(PersonalView):
    """Read and synchronize notification preferences."""

    serializer_class = PreferenceRequest

    @extend_schema(responses=Preferences)
    def get(self, request):
        """Return defaults for fields never set."""
        return Response(subscriptions.settings_data(subscriptions.preferences(request.user)))

    @extend_schema(responses={200: PreferenceResult, 409: ErrorSerializer})
    def patch(self, request):
        """Compare and set a single field."""
        return Response(subscriptions.mutate(request.user, self.validated(request)))


class ReadRequest(serializers.Serializer):
    """Accept precisely one read membership or watermark."""

    ids = serializers.ListField(child=serializers.UUIDField(), required=False)
    read_through_seq = serializers.IntegerField(required=False, min_value=0, max_value=2**63 - 1)

    def validate(self, attrs):
        if len(attrs) != 1:
            raise serializers.ValidationError("Supply either ids or read_through_seq")
        return attrs


class ReadResult(serializers.Serializer):
    """Authoritative unread state after a read."""

    marked_ids = serializers.ListField(child=serializers.UUIDField())
    unread_count = serializers.IntegerField()
    read_through_seq = serializers.IntegerField()


class Notice(serializers.Serializer):
    """Fields shared by visible notifications."""

    id = serializers.UUIDField()
    user_seq = serializers.IntegerField()
    type = serializers.CharField()
    event_id = serializers.IntegerField(allow_null=True)
    event_slug = serializers.CharField(allow_null=True)
    title = serializers.CharField()
    body = serializers.CharField()
    read_at = serializers.DateTimeField(allow_null=True)


class InboxRow(Notice):
    """Sortable server notification."""

    data = serializers.JSONField()
    created_at = serializers.DateTimeField()
    display_at = serializers.DateTimeField()


class InboxPage(serializers.Serializer):
    """Snapshot with a signed keyset cursor."""

    results = InboxRow(many=True)
    next = serializers.CharField(allow_null=True)
    unread_count = serializers.IntegerField()
    head_seq = serializers.IntegerField()
    read_through_seq = serializers.IntegerField()


class Destination(Notice):
    """Canonical tap target."""

    path = serializers.CharField(allow_null=True)


class Redacted(serializers.Serializer):
    """Withdrawn destination with no event metadata."""

    id = serializers.UUIDField()
    path = serializers.CharField(allow_null=True)


@method_decorator(transaction.non_atomic_requests, name="dispatch")
class Inbox(PersonalView):
    """Fetch a consistent snapshot outside any ambient request transaction."""

    serializer_class = InboxPage

    @extend_schema(
        operation_id="v1_me_notifications_list", parameters=[OpenApiParameter("cursor", str)], responses=InboxPage
    )
    def get(self, request):
        """Read up to twenty visible items before the supplied cursor."""
        return Response(inbox.page(request.family, request.query_params.get("cursor")))


class Resolve(PersonalView):
    """Resolve a push tap against current visibility."""

    serializer_class = Destination

    @extend_schema(
        responses={
            200: PolymorphicProxySerializer(
                component_name="TapDestination", serializers=[Destination, Redacted], resource_type_field_name=None
            ),
            404: ErrorSerializer,
        }
    )
    def get(self, request, notification_id):
        """Return canonical metadata or only the withdrawn identifier and null path."""
        return Response(inbox.lookup(request.user, notification_id))


class Read(PersonalView):
    """Acknowledge individual IDs or the displayed inbox head."""

    serializer_class = ReadRequest

    @extend_schema(responses=ReadResult)
    def post(self, request):
        """Apply a monotonic read operation."""
        return Response(inbox.mark_read(request.user, self.validated(request)))
