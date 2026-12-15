"""Convert bounded SubRip attachments without overwriting previously signed objects."""

from hashlib import file_digest
from io import BytesIO
from uuid import uuid4

import webvtt

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile

from events.grants import issue, safe_name
from events.services.downloads import caption_field, require_live
from users.errors import MobileError


def srt_to_vtt(source):
    """Reject partial parses instead of silently dropping malformed cues."""
    data = source.read(settings.CAPTIONS_MAX_FILE_BYTES + 1)
    if len(data) > settings.CAPTIONS_MAX_FILE_BYTES:
        raise ValidationError("Caption file exceeds the configured limit.")
    try:
        track = webvtt.from_buffer(BytesIO(data), format="srt")
        if not track.captions or track.parse_issues:
            raise ValueError
        return track.content.encode("utf-8")
    except (ValueError, webvtt.WebVTTError) as exc:
        raise ValidationError("Invalid SubRip captions.") from exc


def converted_name(asset_id, field):
    """Keep the original and give replacement objects a fresh immutable path."""
    storage = field.storage
    if not getattr(field, "_committed", True):
        field.save(f"{asset_id}/original.srt", field.file, save=False)
    safe_name(storage, field.name)
    with storage.open(field.name, "rb") as source:
        payload = srt_to_vtt(source)
    name = f"{asset_id}/en.vtt"
    if storage.exists(name):
        name = f"{asset_id}/{uuid4().hex}/en.vtt"
    return storage.save(name, ContentFile(payload))


def download_captions(request, license_row):
    """Build licence issue and renewal metadata for the exact converted track."""
    family = getattr(request, "family", None)
    if not family or family.pk != license_row.session_id or request.user.pk != license_row.user_id:
        raise MobileError("license_revoked", 410)
    require_live(license_row)
    asset = license_row.video_asset
    field = caption_field(asset)
    if not field:
        return []
    path, _ = issue(request, asset, "download_caption", "captions/en.vtt", license_row=license_row)
    with field.storage.open(field.name, "rb") as cues:
        digest = file_digest(cues, "sha256").hexdigest()
    return [
        {
            "lang": "en",
            "label": "English",
            "size_bytes": field.size,
            "sha256": digest,
            "url": settings.PUBLIC_API_ORIGIN + path,
        }
    ]
