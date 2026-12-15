"""Mobile library endpoints. Each transfer is scoped to the authenticated installation family."""

import logging
from pathlib import Path
from uuid import UUID

from drf_spectacular.contrib.rest_framework_simplejwt import SimpleJWTScheme
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from events.grants import issue
from events.models import DownloadLicense, Event
from events.renditions import digest
from events.services.downloads import (
    caption_field,
    lock_family,
    locked_licenses,
    options,
    remove,
    require_live,
    reserve,
)
from events.services.validation import validate_one
from events.v1.download_serializers import (
    DownloadErrorSerializer,
    DownloadURLsSerializer,
    IssueRequestSerializer,
    LicenseSerializer,
    OfflineEventSerializer,
    OptionsSerializer,
    ValidationRequestSerializer,
    ValidationResponseSerializer,
)
from events.visibility import cards
from users.errors import MobileError
from users.tokens import MobileJWTAuthentication

logger = logging.getLogger("asp_api")


def snapshot(event: Event) -> dict:
    """Read the same source and taxonomy as a mobile card, without grant URLs or email."""
    current = cards(Event.objects, "mobile").get(pk=event.pk)
    current.modified = max(current.modified, current.playable_video().modified)
    return OfflineEventSerializer(current).data


def download_urls(request: Request, row: DownloadLicense) -> dict:
    """Renewing URLs never modifies the underlying licence."""
    asset = row.video_asset
    path, expiry = issue(request, asset, "download", f"me/downloads/{row.pk}/file/", license_row=row)
    captions = []
    field = caption_field(asset)
    if field:
        cue, _ = issue(request, asset, "download_caption", "captions/en.vtt", license_row=row)
        captions.append(
            {
                "lang": "en",
                "label": "English",
                "size_bytes": field.size,
                "sha256": digest(Path(field.path)),
                "url": settings.PUBLIC_API_ORIGIN + cue,
            }
        )
    return {"url": settings.PUBLIC_API_ORIGIN + path, "url_expires_at": expiry, "captions": captions}


class DownloadAuthentication(MobileJWTAuthentication):
    """Web tokens may stream but cannot obtain offline rights."""

    def authenticate(self, request):
        identity = super().authenticate(request)
        if identity and not getattr(request, "family", None):
            raise MobileError("token_invalid")
        return identity


class DownloadScheme(SimpleJWTScheme):
    """Document mobile-only access with a required installation header."""

    target_class = DownloadAuthentication
    name = "mobileDownload"

    def get_security_definition(self, auto_schema):
        return {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}


class IssueThrottle(UserRateThrottle):
    """Bound new issues and lost-response replays per user."""

    scope = "licence"


class DownloadThrottle(UserRateThrottle):
    """Bound authenticated library requests separately from new licences."""

    scope = "downloads"


@extend_schema(parameters=[OpenApiParameter("X-Device-Id", UUID, OpenApiParameter.HEADER, required=True)])
class LibraryView(APIView):
    """Never cache signed responses or library decisions."""

    authentication_classes = [DownloadAuthentication]
    throttle_classes = [DownloadThrottle]
    mobile_api = True

    def finalize_response(self, *args, **kwargs):
        response = super().finalize_response(*args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response


class DownloadOptionsView(LibraryView):
    """Preview the exact sizes and deadline before reserving space."""

    http_method_names = ["get"]

    @extend_schema(responses={200: OptionsSerializer, 404: DownloadErrorSerializer, 409: DownloadErrorSerializer})
    def get(self, request: Request, event_slug: str) -> Response:
        """Return only certified variants available for this family."""
        return Response(options(request, event_slug))


class IssueView(LibraryView):
    """Attach an immutable licence to a native reservation."""

    http_method_names = ["post"]
    throttle_classes = [IssueThrottle]

    @extend_schema(
        request=IssueRequestSerializer,
        responses={
            200: LicenseSerializer,
            201: LicenseSerializer,
            400: DownloadErrorSerializer,
            401: DownloadErrorSerializer,
            403: DownloadErrorSerializer,
            404: DownloadErrorSerializer,
            409: DownloadErrorSerializer,
            410: DownloadErrorSerializer,
            429: DownloadErrorSerializer,
        },
    )
    @transaction.atomic
    def post(self, request: Request) -> Response:
        """Replay returns the same live licence and fresh URLs. Aborted transfers remain cancelled."""
        serializer = IssueRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        row, created = reserve(request.family, serializer.validated_data, request.headers.get("X-App-Version"))
        data = {
            "license_id": row.pk,
            "video_id": row.video_asset_id,
            "rendition_id": row.rendition_id,
            "server_time": timezone.now(),
            "revision": row.revision,
            "offline_valid_until": row.offline_valid_until,
            "size_bytes": row.rendition.size_bytes,
            "sha256": row.rendition.sha256,
            "media_version": row.media_version,
            "event": snapshot(row.video_asset.event),
            **download_urls(request, row),
        }
        transaction.on_commit(
            lambda: logger.info("Download issued license=%s user=%s new=%s", row.pk, row.user_id, created)
        )
        return Response(data, status=201 if created else 200)


class RenewView(LibraryView):
    """Replace expired download grants without reissuing the licence."""

    http_method_names = ["post"]

    @extend_schema(request=None, responses={200: DownloadURLsSerializer, 410: DownloadErrorSerializer})
    @transaction.atomic
    def post(self, request: Request, license_id: UUID) -> Response:
        """Require current rights before signing fresh URLs."""
        row = locked_licenses(lock_family(request.family)).filter(pk=license_id).first()
        require_live(row)
        data = download_urls(request, row)
        transaction.on_commit(lambda: logger.info("Download URL renewed license=%s user=%s", row.pk, row.user_id))
        return Response(data)


class DeleteView(LibraryView):
    """Retire the device copy immediately and idempotently."""

    http_method_names = ["delete"]

    @extend_schema(responses={204: None})
    def delete(self, request: Request, license_id: UUID) -> Response:
        """A stale file or caption token fails on its next request."""
        remove(request.family, license_id=license_id)
        return Response(status=204)


class AbortView(LibraryView):
    """Persist cancellation even if the original issue request is still in flight."""

    http_method_names = ["delete"]

    @extend_schema(responses={204: None})
    def delete(self, request: Request, transfer_id: UUID) -> Response:
        """A delayed issue cannot undo an acknowledged cancellation."""
        remove(request.family, transfer_id=transfer_id)
        return Response(status=204)


class ValidateView(LibraryView):
    """Validate each item under its own lock and restore input order in the response."""

    http_method_names = ["post"]

    @extend_schema(
        request=ValidationRequestSerializer,
        responses={200: ValidationResponseSerializer, 400: DownloadErrorSerializer, 401: DownloadErrorSerializer},
    )
    def post(self, request: Request) -> Response:
        """Refresh rights without requiring another media transfer."""
        serializer = ValidationRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        items = serializer.validated_data["licenses"]
        results = [None] * len(items)
        for index, item in sorted(enumerate(items), key=lambda pair: pair[1]["license_id"]):
            with transaction.atomic():
                result = validate_one(request.family, item)
                if "event" in result:
                    result["event"] = snapshot(result["event"])
                results[index] = result
        return Response({"server_time": timezone.now(), "results": results})
