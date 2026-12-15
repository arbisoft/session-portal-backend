"""Authorize signed offline objects and spend at most one cellular reservation per GET."""

import re
from uuid import UUID

from rest_framework.request import Request

from django.db import connection, transaction

from events.grants import verify
from events.models import DownloadLicense, EventSlugAlias
from events.services.downloads import require_live
from users.errors import MobileError
from users.tokens import as_time

SINGLE_RANGE = re.compile(r"bytes=(?:[0-9]{1,19}-[0-9]{0,19}|-[0-9]{1,19})")
STRONG_ETAG = re.compile(r'"[!#-~]+"')


def authenticate_download(request: Request, view) -> tuple:
    """Authenticate the signed selector, then check the exact live entitlement and all current epochs."""
    params = request.query_params
    if (
        "Authorization" in request.headers
        or view.purpose not in ("download", "caption")
        or len(params.getlist("dt")) != 1
        or set(params) - {"dt", "attempt", "offset"}
    ):
        raise MobileError("token_invalid")
    purpose = "download" if view.purpose == "download" else "download_caption"
    grant = verify(params["dt"], purpose, view.selector(**view.kwargs))
    row = (
        DownloadLicense.objects.select_related(
            "session__device",
            "session__user",
            "session__user__profile",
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
    asset = row.video_asset
    event = asset.event
    expected = (
        "mobile",
        grant["rendition"],
        grant["event"],
        grant["visibility"],
        grant["asset"],
        grant["association"],
        grant["media"],
    )
    actual = (
        grant["client"],
        row.rendition_id,
        event.pk,
        event.visibility_version,
        asset.pk,
        str(asset.association_id),
        asset.media_version,
    )
    if actual != expected:
        raise MobileError("download_token_expired", 401)
    if slug := view.kwargs.get("event_slug"):
        claim = EventSlugAlias.objects.filter(pk=slug).values_list("kind", "event_id").first()
        if not claim or claim[0] not in ("alias", "canonical") or claim[1] != event.pk:
            raise MobileError("download_token_expired", 401)
    request.granted_asset = asset
    request.download = row
    return row.session.user, grant


def attempt_id(request: Request) -> UUID | None:
    """Reject ambiguous headers and never let If-Range broaden a reserved continuation."""
    params = request.query_params
    header = request.headers.get("Range")
    if header is not None and not SINGLE_RANGE.fullmatch(header):
        raise MobileError("invalid", 400)
    if "attempt" not in params and "offset" not in params:
        return None
    if (
        request.method != "GET"
        or "If-Range" in request.headers
        or len(params.getlist("attempt")) != 1
        or len(params.getlist("offset")) != 1
        or not re.fullmatch(r"0|[1-9][0-9]{0,18}", params["offset"])
    ):
        raise MobileError("invalid", 400)
    try:
        key = UUID(params["attempt"])
    except ValueError as exc:
        raise MobileError("invalid", 400) from exc
    offset = params["offset"]
    if str(key) != params["attempt"].lower():
        raise MobileError("invalid", 400)
    if offset != "0" and (
        header != f"bytes={offset}-" or not STRONG_ETAG.fullmatch(request.headers.get("If-Match", ""))
    ):
        raise MobileError("invalid", 400)
    if offset == "0" and header and not header.startswith("bytes=0-"):
        raise MobileError("invalid", 400)
    return key


def admit(request: Request) -> bool:
    """Commit the admission before opening the response or handing control to nginx."""
    key = attempt_id(request)
    if not key:
        return True
    with transaction.atomic(durable=True), connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO download_attempt (attempt_id, expires_at) VALUES (%s, %s) "
            "ON CONFLICT (attempt_id) DO NOTHING RETURNING attempt_id",
            [key, as_time(request.auth["exp"])],
        )
        return cursor.fetchone() is not None
