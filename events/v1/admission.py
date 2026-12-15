"""Authorize signed offline objects without accepting untracked cellular reservations."""

import re

from rest_framework.request import Request

from events.grants import verify
from events.models import DownloadLicense
from events.services.downloads import require_live
from events.visibility import authorize_grant
from users.errors import MobileError

SINGLE_RANGE = re.compile(r"bytes=(?:[0-9]{1,19}-[0-9]{0,19}|-[0-9]{1,19})")


def authenticate_download(request: Request, view) -> tuple:
    """Authenticate the signed selector, then check the exact live entitlement and all current epochs."""
    params = request.query_params
    if (
        "Authorization" in request.headers
        or view.purpose not in ("download", "caption")
        or len(params.getlist("dt")) != 1
        or set(params) != {"dt"}
    ):
        raise MobileError("token_invalid")
    purpose = "download" if view.purpose == "download" else "download_caption"
    grant = verify(params["dt"], purpose, view.selector(**view.kwargs))
    row = (
        DownloadLicense.objects.select_related(
            "session__device",
            "session__user",
            "video_asset__event",
            "rendition__video_asset",
        )
        .filter(
            pk=grant["license"],
            user_id=grant["uid"],
            session_id=grant["session"],
        )
        .first()
    )
    require_live(row)
    if row.rendition_id != grant["rendition"]:
        raise MobileError("media_changed", 410)
    try:
        user, request.granted_asset = authorize_grant(
            grant, view.kwargs.get("event_slug", row.video_asset.event.slug)
        )
    except MobileError as exc:
        code = "media_changed" if exc.get_codes() == "media_changed" else "license_revoked"
        raise MobileError(code, 410) from exc
    header = request.headers.get("Range")
    if header is not None and not SINGLE_RANGE.fullmatch(header):
        raise MobileError("invalid", 400)
    request.download = row
    return user, grant
