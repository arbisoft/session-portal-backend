import logging
import mimetypes

from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from django.conf import settings
from django.http import HttpResponse
from django.utils.cache import patch_vary_headers

from events.grants import caption_url, issue, safe_name, verify
from events.services.hls import source_for
from events.services.progress import resume
from events.thumbnails import variant_name
from events.v1.admission import admit, authenticate_download
from events.v1.download_serializers import DownloadErrorSerializer
from events.v1.streaming import IgnoreClientContentNegotiation, stream_file_field, video_playback_type
from events.visibility import authorize_grant, resolve_asset
from users.errors import MobileError
from users.throttles import PlaybackThrottle
from users.tokens import MobileJWTAuthentication, WebJWTAuthentication, as_time

logger = logging.getLogger("asp_api")

ADMISSION_PARAMETERS = [
    OpenApiParameter("attempt", OpenApiTypes.UUID, description="Single-use cellular GET ID. Requires offset."),
    OpenApiParameter("offset", OpenApiTypes.INT64, description="Decimal staged bytes. Requires attempt."),
    OpenApiParameter(
        "Range", str, OpenApiParameter.HEADER, description="Single bytes range, open-ended on resume."
    ),
    OpenApiParameter(
        "If-Match", str, OpenApiParameter.HEADER, description="Strong serving ETag required on resume."
    ),
]
MEDIA_ERRORS = {
    400: DownloadErrorSerializer,
    401: DownloadErrorSerializer,
    409: None,
    410: DownloadErrorSerializer,
    412: None,
    416: None,
}


class PlaybackSerializer(serializers.Serializer):
    """Describe an authorized playback source and optional cues."""

    event_id = serializers.IntegerField()
    video_id = serializers.IntegerField()
    media_version = serializers.IntegerField()
    duration_s = serializers.IntegerField()
    view_count = serializers.IntegerField()
    stream = serializers.DictField()
    captions = serializers.ListField()
    hls = serializers.DictField(allow_null=True)
    resume_position_s = serializers.IntegerField(required=False)
    revision = serializers.IntegerField(required=False)
    origin_platform = serializers.CharField(required=False)
    server_received_at = serializers.DateTimeField(required=False)


class PlaybackView(APIView):
    """Issue a short-lived source URL for a playable event."""

    authentication_classes = [MobileJWTAuthentication]
    throttle_classes = [PlaybackThrottle]
    http_method_names = ["get"]
    mobile_api = True

    @extend_schema(responses=PlaybackSerializer)
    def get(self, request, event_slug):
        """Issue an MP4 stream and any currently available WebVTT captions."""
        asset = resolve_asset(request, event_slug)
        if getattr(request, "family", None):
            path, expires = issue(request, asset, "stream", "stream/")
        else:
            path = f"/api/v1/events/videoasset/{asset.event.slug}/stream/"
            expires = as_time(request.auth["exp"]) if request.auth else None
        caption = caption_url(request, asset)
        return Response(
            {
                "event_id": asset.event_id,
                "video_id": asset.pk,
                "media_version": asset.media_version,
                "duration_s": asset.duration,
                "view_count": asset.view_count,
                "hls": source_for(request, asset),
                **resume(request, asset),
                "stream": {
                    "type": "mp4",
                    "content_type": video_playback_type(asset.video_file.name),
                    "url": settings.PUBLIC_API_ORIGIN + path,
                    "expires_at": expires,
                },
                "captions": [{"lang": "en", "label": "English", "url": caption}] if caption else [],
            },
            headers={"Cache-Control": "private, no-store"},
        )


class MediaAuthentication(WebJWTAuthentication):
    """Select exactly one web credential or signed object grant."""

    def authenticate(self, request):
        if request.method == "OPTIONS":
            return None
        view = request.parser_context["view"]
        if "dt" in request.query_params or view.purpose == "download":
            return authenticate_download(request, view)
        if "st" not in request.query_params and view.purpose == "stream":
            return super().authenticate(request)
        if (
            "Authorization" in request.headers
            or set(request.query_params) != {"st"}
            or len(request.query_params.getlist("st")) != 1
        ):
            raise MobileError("token_invalid")
        selector = view.selector(**view.kwargs)
        grant = verify(request.query_params["st"], view.purpose, selector)
        user, request.granted_asset = authorize_grant(grant, view.kwargs["event_slug"])
        return user, grant


class MediaView(APIView):
    """Serve web streams or grant-authorized objects through either delivery path."""

    authentication_classes = [MediaAuthentication]
    content_negotiation_class = IgnoreClientContentNegotiation
    http_method_names = ["get", "head", "options"]
    mobile_api = True
    purpose = "stream"
    directory = "videos"

    def get_permissions(self):
        return [] if self.request.method == "OPTIONS" else super().get_permissions()

    def selector(self, **kwargs):
        """Return the exact object path authenticated by the grant."""
        return "stream/"

    def options(self, request, *args, **kwargs):
        return HttpResponse(
            status=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "Range, If-Range",
                "Access-Control-Max-Age": "86400",
            },
        )

    def file(self, asset, **kwargs):
        """Resolve a validated selector to its storage field."""
        return asset.video_file

    def get(self, request, event_slug=None, **kwargs):
        """Deliver a validated storage object using the trusted proxy marker when present."""
        grant = getattr(request, "granted_asset", None)
        asset = grant or resolve_asset(request, event_slug)
        download = getattr(request, "download", None)
        field = download.rendition.source_file if self.purpose == "download" else self.file(asset, **kwargs)
        directory = (
            "videos" if self.purpose == "download" and download.rendition.label == "original" else self.directory
        )
        return self.deliver(request, field, grant, directory)

    def deliver(self, request, field, grant, directory):
        """Admit licensed transfers before sending bytes or handing off to nginx."""
        download = getattr(request, "download", None)
        name = safe_name(field.storage, field.name)
        if download and not admit(request):
            return HttpResponse(status=409)
        if settings.MEDIA_SERVE_MODE == "xaccel" and request.headers.get("X-Accel-Capable") == "1":
            root = "media_cors" if grant else "media"
            response = HttpResponse(content_type=mimetypes.guess_type(name)[0] or "application/octet-stream")
            response["X-Accel-Redirect"] = f"/_protected/{root}/{directory}/{name}"
        else:
            response = stream_file_field(request, field)
        if self.purpose == "caption" and response.status_code in (200, 206):
            response["Content-Type"] = "text/vtt"
        if download and response.status_code in (200, 206):
            response["Content-Disposition"] = "attachment"
            if self.purpose == "download":
                response["Content-Type"] = "video/mp4"
            if request.method == "GET":
                logger.info(
                    "Download admitted license=%s user=%s purpose=%s status=%s",
                    download.pk, request.user.pk, request.auth["purpose"], response.status_code,
                )
        return response

    def finalize_response(self, *args, **kwargs):
        response = super().finalize_response(*args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        if getattr(self.request, "granted_asset", None):
            response["Access-Control-Allow-Origin"] = "*"
            response["Access-Control-Expose-Headers"] = "Content-Length, Content-Range, Accept-Ranges"
        response["X-Content-Type-Options"] = "nosniff"
        return response


@extend_schema(
    auth=[{"downloadGrant": []}],
    parameters=ADMISSION_PARAMETERS,
    responses={(200, "video/mp4"): OpenApiTypes.BINARY, (206, "video/mp4"): OpenApiTypes.BINARY, **MEDIA_ERRORS},
)
class DownloadFileView(MediaView):
    """Stream an authorized MP4. A spent attempt returns empty 409, a changed validator returns 412."""

    purpose = "download"
    directory = "renditions"

    def selector(self, **kwargs):
        return f"me/downloads/{kwargs['license_id']}/file/"


@extend_schema(
    auth=[{"mediaGrant": []}, {"downloadGrant": []}],
    parameters=ADMISSION_PARAMETERS,
    responses={(200, "text/vtt"): OpenApiTypes.BINARY, (206, "text/vtt"): OpenApiTypes.BINARY, **MEDIA_ERRORS},
)
class CaptionView(MediaView):
    """Serve English WebVTT only after checking the signed language."""

    purpose = "caption"
    directory = "captions"

    def selector(self, **kwargs):
        lang = kwargs["lang"]
        return f"captions/{lang}.vtt"

    def file(self, asset, **kwargs):
        lang = kwargs["lang"]
        if lang != "en" or not asset.captions_file or not asset.captions_file.name.lower().endswith(".vtt"):
            raise MobileError("not_found", 404)
        return asset.captions_file


@extend_schema(
    auth=[{"mediaGrant": []}],
    description=(
        "Request the signed poster URL unchanged. The image GET or HEAD negotiates WebP (default) or JPEG "
        "using Accept, independently of the catalog request. Send Accept: image/jpeg for JPEG."
    ),
    parameters=[
        OpenApiParameter("Accept", str, OpenApiParameter.HEADER, description="image/webp or image/jpeg"),
        OpenApiParameter("width", str, OpenApiParameter.PATH, enum=["320", "640", "1280"]),
        OpenApiParameter("ext", str, OpenApiParameter.PATH, enum=["webp", "jpg"]),
    ],
    responses={(200, "image/webp"): OpenApiTypes.BINARY, (200, "image/jpeg"): OpenApiTypes.BINARY, 406: None},
)
class ThumbnailView(MediaView):
    """Negotiate the representation only after authenticating the signed poster size."""

    purpose = "thumb"
    directory = "thumbnails"

    def selector(self, **kwargs):
        width, ext = kwargs["width"], kwargs["ext"]
        return f"thumbnail/{width}.{ext}"

    def file(self, asset, **kwargs):
        if not asset.thumbnail:
            raise MobileError("not_found", 404)
        field = asset.thumbnail
        formats = {"image/webp": "webp", "image/jpeg": "jpg"}
        preferred = self.request.get_preferred_type(formats)
        if not preferred:
            raise MobileError("not_acceptable", 406)
        name = variant_name(asset, int(kwargs["width"]), formats[preferred])
        if not field.storage.exists(name):
            raise MobileError("not_found", 404)
        return field.field.attr_class(asset, field.field, name)

    def finalize_response(self, *args, **kwargs):
        response = super().finalize_response(*args, **kwargs)
        patch_vary_headers(response, ["Accept"])
        return response
