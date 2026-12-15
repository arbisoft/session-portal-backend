from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    PolymorphicProxySerializer,
    extend_schema,
    extend_schema_view,
    inline_serializer,
)
from rest_framework import serializers, status
from rest_framework.generics import CreateAPIView, ListAPIView, ListCreateAPIView, RetrieveAPIView
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from django.db import transaction
from django.utils.cache import patch_vary_headers

from events.models import Event, Playlist, Tag, VideoAsset, ViewReceipt
from events.services.eligibility import increment_view_count
from events.v1.filters import EventFilter, PlaylistFilter, TagFilter
from events.v1.pagination import CustomPageNumberPagination
from events.v1.playback import MediaView
from events.v1.serializers import (
    EventCreateSerializer,
    EventSerializer,
    PlaylistListSerializer,
    TagListSerializer,
    UploadChunkHeadersSerializer,
    UploadSessionCreateSerializer,
    UploadSessionSerializer,
    VideoAssetCreateSerializer,
    VideoAssetSerializer,
)
from events.v1.uploads import (
    CHUNK_CONTENT_TYPE,
    ChunkRequest,
    UploadAPIError,
    append_chunk,
    cancel_session,
    create_session,
    get_session,
    retry_finalization,
    unfinished_sessions,
)
from events.v1.utils import get_similar_events
from events.visibility import cards, client_for, resolve_asset, resolve_event_by_slug, taxonomy, visible_events_for
from users.errors import MobileError
from users.identity import advisory_lock
from users.permissions import IsStaffPermission
from users.tokens import MobileJWTAuthentication


def media_type(request) -> str:
    """Lower-cased request content type without parameters such as ``charset``"""
    return request.content_type.split(";")[0].strip().lower()


def session_response(session, http_status=status.HTTP_200_OK) -> Response:
    """Session representation with the confirmed offset also exposed as a header"""
    data = UploadSessionSerializer(session).data
    response = Response(data, status=http_status)
    response["Upload-Offset"] = str(data["offset"])
    response["Cache-Control"] = "no-store"
    return response


class SharedRead(APIView):
    """Allow authenticated catalog reads from web or mobile."""
    authentication_classes = [MobileJWTAuthentication]
    http_method_names = ["get"]

    def finalize_response(self, *args, **kwargs):
        """Keep catalog variants distinct for clients negotiating the JSON response."""
        response = super().finalize_response(*args, **kwargs)
        patch_vary_headers(response, ["Accept"])
        return response


class EventsListView(SharedRead, ListAPIView):
    """View for listing the events"""

    def get_queryset(self):
        client = client_for(self.request)
        visible = visible_events_for(self.request.user, client=client, request=self.request)
        return cards(visible, client).order_by("-event_time", "-pk")

    serializer_class = EventSerializer
    pagination_class = CustomPageNumberPagination
    filterset_class = EventFilter


class VideoAssetDetailView(SharedRead, RetrieveAPIView):
    """View for listing the VideoAsset"""

    serializer_class = VideoAssetSerializer

    def get_object(self):
        event = resolve_event_by_slug(
            self.kwargs["event_slug"],
            self.request.user,
            client=client_for(self.request),
            processing=True,
            request=self.request,
        )
        asset = event.playable_video()
        if asset:
            asset.event = event
            return asset
        pending = VideoAsset.objects.filter(event=event).exclude(status="FAILED").order_by("pk").first()
        if not pending:
            raise MobileError("not_found", 404)
        return VideoAsset(event=event, title=pending.title, status="PROCESSING")


@extend_schema(
    responses={
        (200, "video/*"): OpenApiTypes.BINARY,
        (206, "video/*"): OpenApiTypes.BINARY,
        404: OpenApiResponse(description="The event has no playable video."),
        416: OpenApiResponse(
            description="The requested range is outside the file; Content-Range: bytes */<size>."
        ),
    },
    description="Streams the event video to an authenticated caller. Supports HTTP Range requests for seeking.",
)
class VideoAssetStreamView(MediaView):
    """Deliver web bearer or signed stream requests."""


class ViewOperationSerializer(serializers.Serializer):
    """Bind a retryable view increment to one event."""
    event_id = serializers.IntegerField(min_value=1)
    operation_id = serializers.UUIDField()


@extend_schema(
    request=ViewOperationSerializer,
    responses={
        200: inline_serializer("VideoAssetViewCount", {"view_count": serializers.IntegerField()}),
        404: OpenApiResponse(description="Event not found."),
    },
)
class VideoAssetIncrementViewCountView(APIView):
    """Increment view count for a VideoAsset by 1"""

    authentication_classes = [MobileJWTAuthentication]
    http_method_names = ["post"]

    @transaction.atomic
    def post(self, request, event_slug):
        """Record a single increment per event and mobile operation."""
        asset = resolve_asset(request, event_slug)
        operation = None
        if request.data or client_for(request) == "mobile":
            serializer = ViewOperationSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            operation = serializer.validated_data["operation_id"]
            if asset.event_id != serializer.validated_data["event_id"]:
                raise MobileError("idempotency_conflict", 409)
            advisory_lock("view", operation)
            receipt = ViewReceipt.objects.filter(user=request.user, operation_id=operation).first()
            if receipt:
                if receipt.event_id != asset.event_id:
                    raise MobileError("idempotency_conflict", 409)
                return Response({"view_count": receipt.view_count})
        count = increment_view_count(asset)
        if count is None:
            raise MobileError("not_found", 404)
        if operation:
            ViewReceipt.objects.create(
                user=request.user, operation_id=operation, event_id=asset.event_id, view_count=count
            )
        return Response({"view_count": count})


class TagListView(SharedRead, ListCreateAPIView):
    """View for listing and creating tags"""

    def get_queryset(self):
        return taxonomy(Tag, self.request)

    http_method_names = ["get", "post"]
    serializer_class = TagListSerializer
    pagination_class = None
    filterset_class = TagFilter

    def get_permissions(self):
        """Listing tags is open to any authenticated user, creating one is staff only"""
        if self.request.method == "POST":
            if client_for(self.request) == "mobile":
                raise MobileError("not_found", 404)
            return [IsAuthenticated(), IsStaffPermission()]
        return super().get_permissions()


class PlaylistListView(SharedRead, ListAPIView):
    """View for listing all playlists"""

    def get_queryset(self):
        return taxonomy(Playlist, self.request)

    serializer_class = PlaylistListSerializer
    pagination_class = None
    filterset_class = PlaylistFilter


class EventRecommendationsView(SharedRead, ListAPIView):
    """Rank only playable events visible to this caller."""
    queryset = Event.objects.none()
    pagination_class = CustomPageNumberPagination
    serializer_class = EventSerializer

    def get_queryset(self):
        client = client_for(self.request)
        event = resolve_event_by_slug(
            self.kwargs["event_slug"], self.request.user, client=client, request=self.request
        )
        candidates = cards(visible_events_for(self.request.user, client=client, request=self.request), client)
        return get_similar_events(event, candidates)

    @extend_schema(responses=EventSerializer(many=True))
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class VideoAssetCreateView(CreateAPIView):
    """
    View for uploading a new video asset (staff only).

    A multipart body uploads the whole file in one request. A JSON body starts a resumable upload session instead, whose
    chunks are then sent to ``videoassets/<session id>/``. GET lists the caller's unfinished resumable sessions.
    """

    permission_classes = [IsAuthenticated, IsStaffPermission]
    queryset = VideoAsset.objects.none()
    serializer_class = VideoAssetCreateSerializer
    parser_classes = [MultiPartParser, JSONParser]
    pagination_class = None
    throttle_scopes = {"GET": "upload_status", "POST": "upload_create"}

    @property
    def throttle_scope(self):
        """Scope read by ``ScopedRateThrottle`` for the current HTTP method"""
        return self.throttle_scopes.get(self.request.method)

    def get_throttles(self):
        """Only listing and the JSON branch that opens a resumable session are throttled"""
        if self.request.method == "GET" or media_type(self.request) == "application/json":
            return [ScopedRateThrottle()]
        return super().get_throttles()

    @extend_schema(responses={200: UploadSessionSerializer(many=True)})
    def get(self, request, *args, **kwargs):
        """The caller's unfinished resumable uploads (``UPLOADING``, not expired), newest first"""
        return Response(UploadSessionSerializer(unfinished_sessions(request.user), many=True).data)

    @extend_schema(
        request={
            "multipart/form-data": VideoAssetCreateSerializer,
            "application/json": UploadSessionCreateSerializer,
        },
        responses={
            200: UploadSessionSerializer,
            201: PolymorphicProxySerializer(
                component_name="VideoAssetCreateResult",
                serializers=[VideoAssetCreateSerializer, UploadSessionSerializer],
                resource_type_field_name=None,
            ),
        },
    )
    def post(self, request, *args, **kwargs):
        """Multipart uploads the file at once, JSON starts a resumable session or replays the one for the same key"""
        if media_type(request) != "application/json":
            return super().post(request, *args, **kwargs)
        serializer = UploadSessionCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        session, created = create_session(request.user, serializer.validated_data)
        return session_response(session, status.HTTP_201_CREATED if created else status.HTTP_200_OK)


@extend_schema_view(post=extend_schema(responses={201: EventSerializer}))
class EventCreateView(CreateAPIView):
    """View for creating an event with metadata (staff only)"""

    permission_classes = [IsAuthenticated, IsStaffPermission]
    serializer_class = EventCreateSerializer
    parser_classes = [MultiPartParser, JSONParser]


class UploadSessionView(APIView):
    """Base for the staff-only resumable upload endpoints, throttled per HTTP method"""

    permission_classes = [IsAuthenticated, IsStaffPermission]
    throttle_scopes = {}

    @property
    def throttle_scope(self):
        """Scope read by ``ScopedRateThrottle`` for the current HTTP method"""
        return self.throttle_scopes.get(self.request.method)

    def get_throttles(self):
        return [ScopedRateThrottle()] if self.throttle_scope else []


class UploadSessionDetailView(UploadSessionView):
    """Query, append to, or cancel one upload session"""

    throttle_scopes = {"GET": "upload_status", "PATCH": "upload_chunk", "DELETE": "upload_status"}

    @extend_schema(responses={200: UploadSessionSerializer})
    def get(self, request, session_id):
        """Authoritative upload status, including the offset to resume from"""
        return session_response(get_session(session_id, request.user))

    @extend_schema(
        request={CHUNK_CONTENT_TYPE: OpenApiTypes.BINARY},
        parameters=[
            OpenApiParameter("Upload-Offset", int, OpenApiParameter.HEADER, required=True),
            OpenApiParameter(
                "Upload-Checksum", str, OpenApiParameter.HEADER, description="sha256 <base64 digest>"
            ),
        ],
        responses={200: UploadSessionSerializer},
    )
    def patch(self, request, session_id):
        """Append one chunk at the committed offset. The body is streamed to disk, never buffered in memory"""
        if media_type(request) != CHUNK_CONTENT_TYPE:
            raise UploadAPIError(
                "unsupported_media_type",
                f"Content-Type must be {CHUNK_CONTENT_TYPE}.",
                status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            )
        headers = UploadChunkHeadersSerializer.from_request(request)
        headers.is_valid(raise_exception=True)
        chunk = ChunkRequest(
            offset=headers.validated_data["offset"],
            length=headers.validated_data["content_length"],
            stream=request.stream,
            checksum_sha256=headers.validated_data["checksum"],
        )
        return session_response(append_chunk(session_id, request.user, chunk))

    @extend_schema(responses={204: None})
    def delete(self, request, session_id):
        """Cancel the upload and discard its partial file"""
        cancel_session(session_id, request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class UploadSessionFinalizeView(UploadSessionView):
    """Re-queue finalization of a fully uploaded file"""

    throttle_scopes = {"POST": "upload_status"}

    @extend_schema(request=None, responses={202: UploadSessionSerializer})
    def post(self, request, session_id):
        """Idempotent: queues finalization again while it is pending, and reports a finished upload as is"""
        session = retry_finalization(session_id, request.user)
        return session_response(session, status.HTTP_202_ACCEPTED)
