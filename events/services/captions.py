"""Convert bounded SubRip attachments without overwriting previously signed objects."""

from io import BytesIO
from uuid import uuid4

import webvtt

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile

from events.grants import safe_name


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
