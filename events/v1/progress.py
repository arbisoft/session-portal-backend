"""PO-6 routes for web and mobile."""

from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from events.services.progress import enabled, in_progress, record, snapshot
from events.v1.pagination import CustomPageNumberPagination
from events.v1.serializers import EventSerializer
from users.errors import MobileError
from users.tokens import MobileJWTAuthentication


class Mutation(serializers.Serializer):
    """Bound numeric inputs to their database domains."""

    asset_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    media_version = serializers.IntegerField(min_value=1, max_value=2**31 - 1)
    position_s = serializers.IntegerField(min_value=0, max_value=2**31 - 1)
    duration_s = serializers.IntegerField(min_value=1, max_value=2**31 - 1)
    play_session_id = serializers.UUIDField()
    sequence = serializers.IntegerField(min_value=0, max_value=2**63 - 1)
    mutation_id = serializers.UUIDField()
    base_revision = serializers.IntegerField(min_value=0, max_value=2**31 - 1)
    origin_platform = serializers.ChoiceField(choices=["ios", "android", "web"])
    completed = serializers.BooleanField()
    restart = serializers.BooleanField()


class OutboxMutation(Mutation):
    """Batch items carry the event ID in the payload."""

    event_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)


class SavedPosition(serializers.Serializer):
    """Server-authoritative snapshot shared by writes and reads."""

    event_id = serializers.IntegerField()
    asset_id = serializers.IntegerField()
    media_version = serializers.IntegerField()
    position_s = serializers.IntegerField()
    duration_s = serializers.IntegerField()
    revision = serializers.IntegerField()
    completed = serializers.BooleanField()
    origin_platform = serializers.CharField(allow_null=True)
    server_received_at = serializers.DateTimeField(allow_null=True)
    mutation_id = serializers.UUIDField(required=False)


class ProgressConflict(serializers.Serializer):
    """A revision conflict includes the authoritative snapshot, including an empty revision zero."""

    code = serializers.CharField()
    detail = serializers.CharField()
    canonical = SavedPosition(required=False)


class ContinueItem(SavedPosition):
    """Include the same visible event card as the catalog."""

    event = EventSerializer()


class ProgressPage(serializers.Serializer):
    """Use catalog pagination for continue watching."""

    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = ContinueItem(many=True)


class BatchReply(serializers.Serializer):
    """Each item is a saved position or an operation-specific error, plus its status."""

    results = serializers.ListField(child=serializers.DictField())


class Batch(serializers.Serializer):
    """Validate the envelope independently of each item."""

    items = serializers.ListField(child=serializers.JSONField(), max_length=100)


def write(request, item):
    """Validate each immutable operation before taking row locks."""
    serializer = OutboxMutation(data=item)
    family = getattr(request, "family", None)
    platform = family.device.platform if family else "web"
    if (
        not serializer.is_valid()
        or set(item) != set(serializer.fields)
        or serializer.validated_data["origin_platform"] != platform
    ):
        raise MobileError("invalid", 400)
    return record(request, serializer.validated_data)


class ProgressView(APIView):
    """Check policy before parsing request bodies or looking up viewing history."""

    authentication_classes = [MobileJWTAuthentication]
    mobile_api = True

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not enabled(request):
            raise MobileError("disabled", 403)

    def finalize_response(self, *args, **kwargs):
        response = super().finalize_response(*args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response


class ProgressUpdate(ProgressView):
    """Compare and swap a single position."""

    http_method_names = ["put"]

    @extend_schema(request=Mutation, responses={200: SavedPosition, 409: ProgressConflict})
    def put(self, request, event_id):
        """Use the route as the authoritative event identifier."""
        if not isinstance(request.data, dict) or "event_id" in request.data:
            raise MobileError("invalid", 400)
        return Response(write(request, {**request.data, "event_id": event_id}))


class ProgressBatch(ProgressView):
    """Settle ordered outbox entries independently."""

    http_method_names = ["post"]

    @extend_schema(request=Batch, responses=BatchReply)
    def post(self, request):
        """Return per-item status and the same body as the single-operation endpoint."""
        batch = Batch(data=request.data)
        batch.is_valid(raise_exception=True)
        results = []
        for item in batch.validated_data["items"]:
            try:
                results.append({"status": 200, **write(request, item)})
            except MobileError as exc:
                results.append(
                    {
                        "status": exc.status_code,
                        "detail": str(exc.detail),
                        "code": exc.get_codes(),
                        **exc.extra,
                        "mutation_id": item.get("mutation_id") if isinstance(item, dict) else None,
                    }
                )
        return Response({"results": results})


class ProgressList(ProgressView):
    """Return unfinished current recordings only."""

    http_method_names = ["get"]

    @extend_schema(
        parameters=[OpenApiParameter("status", str, enum=["in_progress"]), OpenApiParameter("page", int)],
        responses=ProgressPage,
    )
    def get(self, request):
        """Reuse the catalog card representation and pagination contract."""
        if request.query_params.get("status", "in_progress") != "in_progress":
            raise MobileError("invalid", 400)
        pagination = CustomPageNumberPagination()
        page = pagination.paginate_queryset(in_progress(request), request)
        results = [
            {**snapshot(row), "event": EventSerializer(row.event, context={"request": request}).data}
            for row in page
        ]
        return pagination.get_paginated_response(results)
