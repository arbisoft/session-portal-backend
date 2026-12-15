import base64
import hashlib
import hmac
import json
import re
import secrets
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from events.thumbnails import WIDTHS, variant_name
from events.visibility import client_for
from users.errors import MobileError
from users.tokens import as_time, reviewer_deadline


def encode(value):
    """Encode grant components without query-unsafe padding."""
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def sign(key, message):
    """Authenticate the key identifier together with the grant payload."""
    return encode(hmac.new(key.encode(), message.encode(), hashlib.sha256).digest())


def issue(request, asset, purpose, selector, *, license_row=None):
    """Bind a short-lived URL to the current user, content versions and object selector."""
    now = timezone.now()
    family = getattr(request, "family", None)
    if not family and purpose not in ("thumb", "caption"):
        raise MobileError("token_invalid")
    end = now + timedelta(seconds=86400 if purpose == "thumb" else min(21600, asset.duration + 7200))
    if license_row:
        end = min(now + timedelta(days=1), license_row.offline_valid_until)
    if family and family.expires_hard_at:
        end = min(end, family.expires_hard_at, reviewer_deadline(request.user, request=request))
    if not family and request.auth:
        end = min(end, as_time(request.auth["exp"]))
    event = asset.event
    grant = {
        "uid": request.user.pk,
        "client": client_for(request),
        "session": str(family.pk) if family and purpose != "thumb" else None,
        "event": event.pk,
        "asset": asset.pk,
        "association": str(asset.association_id),
        "visibility": event.visibility_version,
        "media": asset.media_version,
        "purpose": purpose,
        "selector": selector,
        "exp": int(end.timestamp()),
    }
    if license_row:
        grant.update(license=str(license_row.pk), rendition=license_row.rendition_id, nonce=secrets.token_hex(12))
    token = sign_grant(grant)
    base = "/api/v1/" if purpose == "download" else f"/api/v1/events/videoasset/{event.slug}/"
    param = "dt" if license_row else "st"
    path = f"{base}{selector}?{param}={token}"
    return path, as_time(grant["exp"])


def sign_grant(grant: dict) -> str:
    """Always mint with the primary key while allowing both keys during rotation."""
    keys = settings.MEDIA_GRANT_KEYS
    if not 1 <= len(keys) <= 2:
        raise MobileError("maintenance", 503, retry_after=60)
    kid = next(iter(keys))
    message = kid + "." + encode(json.dumps(grant, separators=(",", ":")).encode())
    return message + "." + sign(keys[kid], message)


@lru_cache(maxsize=512)
def check_signature(key, message, signature):
    """Cache only successful signatures. Changes to key material invalidate a hit."""
    if not hmac.compare_digest(sign(key, message), signature):
        raise ValueError


def verify(token, purpose, selector):
    """Authenticate a grant and reject use for another media object."""
    try:
        kid, payload, signature = token.split(".")
        key = settings.MEDIA_GRANT_KEYS[kid]
        if len(token) > 4096:
            raise ValueError
        check_signature(key, kid + "." + payload, signature)
        grant = json.loads(base64.urlsafe_b64decode(payload + "==="))
        if (
            grant["purpose"] != purpose
            or grant["selector"] != selector
            or grant["client"] not in ("web", "mobile")
        ):
            raise ValueError
        if timezone.now().timestamp() >= grant["exp"]:
            raise MobileError(
                "download_token_expired" if purpose.startswith("download") else "stream_token_expired"
            )
        return grant
    except (ValueError, KeyError, TypeError) as exc:
        raise MobileError("token_invalid") from exc


def validate_key(name: str) -> None:
    """Reject unsafe names on both object stores and local filesystems."""
    if (
        not name
        or not re.fullmatch(r"[\w .-]+(?:/[\w .-]+)*", name)
        or any(part in (".", "..") for part in name.split("/"))
    ):
        raise MobileError("not_found", 404)


def safe_name(storage, name):
    """Reject traversal and symbolic links before passing a storage key to nginx."""
    validate_key(name)
    root = Path(storage.location).resolve()
    target = root / name
    if target.resolve() != target or not target.is_relative_to(root):
        raise MobileError("not_found", 404)
    return quote(name)


def caption_url(request, asset):
    """Expose WebVTT cues through the configured phase of the media rollout."""
    if not asset.captions_file or not asset.captions_file.name.lower().endswith(".vtt"):
        return None
    if settings.PROTECTED_MEDIA or settings.REVIEW_ENVIRONMENT:
        path, _ = issue(request, asset, "caption", "captions/en.vtt")
    else:
        path = asset.captions_file.url
    return settings.PUBLIC_API_ORIGIN + path


def thumbnail_paths(request, asset):
    """Keep card paths root-relative for older web builds."""
    if not asset or not asset.thumbnail:
        return {}
    if settings.PROTECTED_MEDIA or settings.REVIEW_ENVIRONMENT:
        primary = variant_name(asset, 640, "webp")
        key = f"thumb-ready:{primary}"
        if not cache.get(key):
            if not asset.thumbnail.storage.exists(primary):
                return {}
            cache.set(key, True, 86400)
        return {f"w{width}": issue(request, asset, "thumb", f"thumbnail/{width}.webp")[0] for width in WIDTHS}
    return {"w640": asset.thumbnail.url}
