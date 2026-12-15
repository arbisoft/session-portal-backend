"""Inspect stored bytes, normalize outside row locks, then recheck before publishing."""

import logging
import os
import struct
import subprocess
import tempfile
from pathlib import Path

import ffmpeg
from celery import shared_task

from django.conf import settings
from django.core.files import File
from django.db import DatabaseError, connection, transaction

from events.models import MediaAudit, VideoAsset
from events.services.eligibility import change_asset
from events.v1.transcoding import (
    WEB_AUDIO_CODEC,
    WEB_PIXEL_FORMAT,
    WEB_VIDEO_CODEC,
    ConversionPlan,
    TranscodeError,
    make_web_playable,
    plan_conversion,
)

logger = logging.getLogger("asp_api")


def fast_start(path):
    """Walk top-level MP4 boxes without reading a multi-gigabyte mdat."""
    length = path.stat().st_size
    with path.open("rb") as stream:
        seen = False
        while stream.tell() + 8 <= length:
            start = stream.tell()
            size, kind = struct.unpack(">I4s", stream.read(8))
            if size == 1:
                size = int.from_bytes(stream.read(8), "big")
            elif size == 0:
                size = length - start
            if start + size < stream.tell() or start + size > length:
                return False
            if kind == b"moov":
                seen = True
            if kind == b"mdat":
                return seen
            stream.seek(start + size)
    return False


def readable(path):
    """Decode all frames, failing on the first media error."""
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=settings.VIDEO_TRANSCODE_TIMEOUT_SECONDS,
        check=False,
    )
    return result.returncode == 0


def stream_seconds(stream: dict) -> float:
    """Matroska often exposes duration only as an HH:MM:SS.fraction tag."""
    try:
        return float(stream["duration"])
    except (KeyError, TypeError, ValueError):
        try:
            hours, minutes, seconds = stream.get("tags", {})["DURATION"].split(":")
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        except (KeyError, ValueError):
            return 0.0


def inspect_media(path, *, decode=False):
    """Check codecs and MP4 layout, optionally decoding the entire source for an audit."""
    metadata = ffmpeg.probe(str(path))
    plan = plan_conversion(metadata)
    video = next(s for s in metadata["streams"] if s["index"] == plan.video_index)
    audio = next((s for s in metadata["streams"] if s["index"] == plan.audio_index), {})
    info = metadata["format"]
    seconds = max(stream_seconds(video), stream_seconds(audio)) or float(info["duration"])
    details = {
        "codec": video.get("codec_name"),
        "height": video.get("height"),
        "video_index": plan.video_index,
        "audio_index": plan.audio_index,
        "pix_fmt": video.get("pix_fmt"),
        "audio": audio.get("codec_name"),
        "fast_start": fast_start(path),
        "duration": int(seconds),
        "duration_seconds": seconds,
    }
    if decode:
        details["readable"] = readable(path)
    details["compatible"] = bool(
        path.suffix.lower() == ".mp4"
        and "mp4" in info["format_name"].split(",")
        and info.get("tags", {}).get("major_brand") != "qt  "
        and plan.copy_video
        and (plan.audio_index is None or plan.copy_audio)
        and details["fast_start"]
        and details["duration"] > 0
    )
    return details


PROBE_ERRORS = (
    ffmpeg.Error,
    TranscodeError,
    OSError,
    KeyError,
    ValueError,
    subprocess.TimeoutExpired,
    struct.error,
)


def inspect_or_fail(path, **kwargs):
    """Represent unreadable or malformed files as failed inspections."""
    try:
        return inspect_media(path, **kwargs)
    except PROBE_ERRORS as exc:
        return {"compatible": False, "error": type(exc).__name__}


def certified(details, duration):
    """Apply the same full-read and duration requirements to audit and ingestion."""
    return details["compatible"] and details["readable"] and details["duration"] == duration


def inspect_conversion(path: Path, source_seconds: float) -> dict:
    """Allow frame and audio padding drift before rounding the output to stored whole seconds."""
    details = inspect_or_fail(path, decode=True)
    tolerance = max(0.25, 0.0005 * source_seconds)
    if not details["compatible"] or abs(details["duration_seconds"] - source_seconds) > tolerance:
        raise TranscodeError("Video conversion failed certification")
    return details


def audit(asset, *, dry_run=False):
    """Record the inspection only if the source is still current."""
    details = (
        inspect_or_fail(Path(asset.video_file.path), decode=True) if asset.video_file else {"compatible": False}
    )
    passed = certified(details, asset.duration)
    if not dry_run:
        with transaction.atomic():
            current = change_asset(
                asset.pk,
                expected={
                    "status": "READY",
                    "media_version": asset.media_version,
                    "video_file": asset.video_file.name,
                    "duration": asset.duration,
                },
                playable_on_mobile=passed,
            )
            if current:
                MediaAudit.objects.create(asset=current, passed=passed, details=details)
    return passed, details


def thumbnail(asset, path, duration):
    """Preserve a supplied poster or capture a frame one fifth into the video."""
    if asset.thumbnail:
        return asset.thumbnail.name
    try:
        with tempfile.TemporaryDirectory() as folder:
            target = os.path.join(folder, "poster.jpg")
            ffmpeg.input(str(path), ss=duration * 0.2).output(target, vframes=1).overwrite_output().run(quiet=True)
            with open(target, "rb") as poster:
                asset.thumbnail.save("poster.jpg", File(poster), save=False)
                return asset.thumbnail.name
    except (ffmpeg.Error, OSError):
        logger.warning("Thumbnail generation failed asset=%s", asset.pk)
        return ""


def discard(asset, path):
    """Remove an unused file while retaining the original conversion outcome."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.exception("convert_videoassets_discard_failed asset=%s", asset.pk)


def discard_unpublished(asset: VideoAsset, source: Path, output: Path, original_poster: str | None) -> None:
    """Remove only files created by this attempt, preserving the source for redelivery."""
    if asset.thumbnail and not original_poster:
        discard(asset, Path(asset.thumbnail.path))
    if output != source:
        discard(asset, output)


def reconcile_conversion(pk: int, original: str, output: str, poster: str | None) -> None:
    """Check file ownership after an uncertain commit, even if another attempt has since finished."""
    attempt = VideoAsset(pk=pk, video_file=output, thumbnail=poster)
    if output != original:
        if not VideoAsset.objects.filter(video_file=output).exists():
            discard(attempt, Path(attempt.video_file.path))
        elif not VideoAsset.objects.filter(video_file=original).exists():
            source = Path(attempt.video_file.storage.path(original))
            transaction.on_commit(lambda: discard(attempt, source))
    if poster and not VideoAsset.objects.filter(thumbnail=poster).exists():
        discard(attempt, Path(attempt.thumbnail.path))


retry_cleanup = shared_task(autoretry_for=(DatabaseError,), retry_backoff=30, retry_backoff_max=300, max_retries=12)(
    reconcile_conversion
)


def recover_conversion(asset: VideoAsset, output: str, original_poster: str | None) -> None:
    """Reconnect before checking publication. Retain the attempt's names if the outage continues."""
    if not connection.in_atomic_block:
        connection.close()
    args = (asset.pk, asset.video_file.name, output, None if original_poster else asset.thumbnail.name)
    try:
        reconcile_conversion(*args)
    except DatabaseError:
        retry_cleanup.apply_async(args=args, countdown=30)


def ready_fields(asset, path, details, duration, *, backfill=False):
    """Prepare metadata outside the settlement transaction."""
    if not certified(details, duration):
        raise TranscodeError("Video certification failed")
    changes = {
        "duration": duration,
        "file_size": path.stat().st_size,
        "status": "READY",
        "playable_on_mobile": True,
    }
    if not backfill:
        changes["thumbnail"] = thumbnail(asset, path, duration)
    return changes


def plan_from_details(details: dict) -> ConversionPlan | None:
    """Reuse the stream selection from the initial probe so transcoding skips a second ffprobe."""
    if "video_index" not in details:
        return None
    return ConversionPlan(
        video_index=details["video_index"],
        copy_video=details.get("codec") == WEB_VIDEO_CODEC and details.get("pix_fmt") == WEB_PIXEL_FORMAT,
        audio_index=details.get("audio_index"),
        copy_audio=details.get("audio_index") is not None and details.get("audio") == WEB_AUDIO_CODEC,
    )


def ingest_source(asset, path, *, backfill=False):
    """Convert if needed, then settle only the exact source and state inspected."""
    source = Path(path)
    storage = asset.video_file.storage
    original = asset.video_file.name
    original_poster = asset.thumbnail.name
    expected = {"video_file": original, "media_version": asset.media_version, "status": asset.status}
    if backfill:
        expected.update(duration=asset.duration, playable_on_mobile=asset.playable_on_mobile)
    output = source
    name = original
    details = inspect_or_fail(source, decode=True)
    duration = details.get("duration")
    try:
        if not details.get("readable"):
            raise TranscodeError("Source is unreadable")
        if backfill and asset.duration and asset.duration != duration:
            raise TranscodeError("Source duration changed")
        if not details["compatible"]:
            name = storage.get_available_name(str(Path(original).with_suffix(".mp4")))
            output = Path(storage.path(name))
            make_web_playable(source, output, plan=plan_from_details(details))
            if not VideoAsset.objects.filter(pk=asset.pk, **expected).exists():
                raise TranscodeError("Asset changed during conversion")
            details = inspect_conversion(output, details["duration_seconds"])
            duration = details["duration"]
        changes = ready_fields(asset, output, details, duration, backfill=backfill)
        if name != original:
            changes["video_file"] = name
        updated = change_asset(asset.pk, expected=expected, **changes)
        if not updated:
            raise TranscodeError("Asset changed during conversion")
        if output != source and not VideoAsset.objects.filter(video_file=original).exists():
            transaction.on_commit(lambda: discard(asset, source))
    except DatabaseError:
        recover_conversion(asset, name, original_poster)
        raise
    except (TranscodeError, OSError) as error:
        discard_unpublished(asset, source, output, original_poster)
        if isinstance(error, TranscodeError) and not backfill:
            change_asset(asset.pk, expected=expected, status="FAILED")
        raise
    return updated
