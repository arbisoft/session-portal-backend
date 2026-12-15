"""Convert SubRip attachments and sign immutable offline WebVTT descriptors."""

import hashlib
from io import BytesIO
from uuid import uuid4

import webvtt
from rest_framework.request import Request

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile

from events.grants import issue, safe_name
from events.models import DownloadLicense
from events.services.downloads import caption_field
from users.errors import MobileError


def download_captions(request: Request, row: DownloadLicense) -> list[dict]:
    """Share content checksums across renewals, never signed URLs or authorization decisions."""
    if request.family.pk != row.session_id or request.user.pk != row.user_id:
        raise MobileError("license_revoked", 410)
    asset = row.video_asset
    field = caption_field(asset)
    if not field:
        return []
    key = f"caption-sha256:{asset.pk}:{asset.media_version}"
    checksum = cache.get(key)
    if not checksum:
        with field.storage.open(field.name, "rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        cache.set(key, checksum, 86400)
    cue, _ = issue(request, asset, "download_caption", "captions/en.vtt", license_row=row)
    return [{
        "lang": "en",
        "label": "English",
        "size_bytes": field.size,
        "sha256": checksum,
        "url": settings.PUBLIC_API_ORIGIN + cue,
    }]


def srt_to_vtt(source):
    """Reject partial parses instead of silently dropping malformed cues."""
    data = source.read(settings.CAPTIONS_MAX_FILE_BYTES + 1)
    if len(data) > settings.CAPTIONS_MAX_FILE_BYTES:
        raise ValidationError("Caption file exceeds the configured limit.")
    try:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252")
        track = webvtt.from_buffer(BytesIO(text.encode("utf-8")), format="srt")
        if not track.captions or track.parse_issues:
            raise ValueError
        return track.content.encode("utf-8")
    except (ValueError, webvtt.WebVTTError) as exc:
        raise ValidationError("Invalid SubRip captions.") from exc


def parse_attachment(field) -> bytes:
    """Read the same safe, bounded source for preview and conversion."""
    safe_name(field.storage, field.name)
    with field.storage.open(field.name, "rb") as source:
        return srt_to_vtt(source)


def converted_name(asset_id, field):
    """Keep the original and give replacement objects a fresh immutable path."""
    storage = field.storage
    if not getattr(field, "_committed", True):
        field.save(f"{asset_id}/original.srt", field.file, save=False)
    payload = parse_attachment(field)
    name = f"{asset_id}/en.vtt"
    if storage.exists(name):
        name = f"{asset_id}/{uuid4().hex}/en.vtt"
    return storage.save(name, ContentFile(payload))
