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
