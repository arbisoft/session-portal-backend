"""Publish immutable progressive downloads. Only the claim and settlement hold database locks."""

import hashlib
import logging
import shutil
import subprocess
import uuid
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from events.media import PROBE_ERRORS, certified, inspect_conversion, inspect_or_fail, readable
from events.models import MediaRendition, VideoAsset
from events.v1.transcoding import TranscodeError
from events.v1.uploads import release_idle_connection

logger = logging.getLogger("asp_api")
TARGETS = {540: 1200, 720: 2500}


def digest(path: Path) -> str:
    """Hash large assets without buffering them in memory."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def encode_variant(source: Path, output: Path, info: dict, row: MediaRendition) -> None:
    """Use the same real video and optional audio streams selected by certification."""
    rate = row.bitrate_kbps
    command = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-i",
        str(source),
        "-map",
        f"0:{info['video_index']}",
    ]
    if info["audio_index"] is not None:
        command.extend(["-map", f"0:{info['audio_index']}", "-c:a", "aac", "-b:a", "96k"])
    command.extend(
        [
            "-vf",
            f"scale=-2:{row.height}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-maxrate",
            f"{rate}k",
            "-bufsize",
            f"{2 * rate}k",
            "-movflags",
            "+faststart",
            str(output),
        ]
    )
    subprocess.run(
        command, check=True, timeout=settings.VIDEO_TRANSCODE_TIMEOUT_SECONDS, stderr=subprocess.DEVNULL
    )
    details = inspect_conversion(output, info["duration_seconds"])
    if not details["readable"] or details["height"] != row.height:
        raise TranscodeError("Invalid rendition")


def current(asset: VideoAsset):
    """Fence both the source and its association epoch."""
    return VideoAsset.objects.filter(
        pk=asset.pk,
        status="READY",
        playable_on_mobile=True,
        media_version=asset.media_version,
        video_file=asset.video_file.name,
        association_id=asset.association_id,
        duration=asset.duration,
    )


@transaction.atomic
def claim_variant(asset: VideoAsset, label: str, height: int, rate: int) -> MediaRendition | None:
    """A source flock excludes concurrent encoders. Redelivery can reclaim interrupted processing."""
    if not current(asset).select_for_update().first():
        return None
    row, _ = MediaRendition.objects.select_for_update().get_or_create(
        video_asset=asset,
        media_version=asset.media_version,
        kind="mp4",
        label=label,
        defaults={"height": height, "bitrate_kbps": rate},
    )
    if row.status in ("READY", "RETIRED"):
        return None
    if label != "original" and not row.file:
        row.file = f"{uuid.uuid4().hex}.mp4"
    row.status = "PROCESSING"
    row.save(update_fields=["status", "modified", "file"])
    return row


def build_variant(row: MediaRendition, info: dict) -> bool:
    """Hash only complete outputs, disposing of superseded encodes."""
    source = Path(row.video_asset.video_file.path)
    name = row.file.name or ""
    output = Path(row.file.storage.path(name)) if name else source
    owned = MediaRendition.objects.filter(pk=row.pk, status="PROCESSING", modified=row.modified)
    release_idle_connection()
    try:
        if name:
            # A lost worker may have left partial output under its still-unpublished claim.
            output.unlink(missing_ok=True)
            encode_variant(source, output, info, row)
        checksum = digest(output)
        size = output.stat().st_size
    except (TranscodeError, OSError, subprocess.SubprocessError):
        logger.exception("Rendition failed rendition=%s", row.pk)
        owned.update(status="FAILED", modified=timezone.now())
        if name:
            output.unlink(missing_ok=True)
        return False
    with transaction.atomic():
        if current(row.video_asset).select_for_update().first() and owned.update(
            file=name,
            size_bytes=size,
            sha256=checksum,
            status="READY",
            modified=timezone.now(),
        ):
            return True
        owned.update(status="FAILED", modified=timezone.now())
    if name:
        output.unlink(missing_ok=True)
    return False


def targets(source: Path, info: dict) -> list[tuple]:
    """Derive the exact ladder from the source height without decoding frames."""
    height = info["height"]
    labels = []
    if height <= 1080:
        labels.append(("original", height, round(source.stat().st_size * 8 / info["duration_seconds"] / 1000)))
    labels.extend((f"{h}p", h, rate) for h, rate in TARGETS.items() if h <= height)
    return labels


def generate(asset: VideoAsset) -> bool:
    """Skip the full decode for a completed ladder, including a repeated manual backfill."""
    source = Path(asset.video_file.path)
    rows = asset.renditions.filter(media_version=asset.media_version, kind="mp4")
    ready = set(rows.filter(status="READY").values_list("label", flat=True))
    probe = None
    if ready:
        probe = inspect_or_fail(source)
        if probe.get("error") or not probe.get("height"):
            probe = None
        elif all(label in ready for label, *_ in targets(source, probe)):
            return True
    root = Path(MediaRendition.file.field.storage.location)
    root.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(root)
    if usage.free < 0.3 * usage.total:
        logger.error("Rendition storage below 30 percent free asset=%s", asset.pk)
        return False
    release_idle_connection()
    if probe is None:
        info = inspect_or_fail(source, decode=True)
    else:
        try:
            matches = probe["compatible"] and probe["duration"] == asset.duration
            info = {**probe, "readable": matches and readable(source)}
        except PROBE_ERRORS:
            info = {"compatible": False}
    if not certified(info, asset.duration) or not info.get("height"):
        rows.filter(status="PROCESSING").update(status="FAILED", modified=timezone.now())
        logger.error("Uncertified rendition source asset=%s", asset.pk)
        return False
    complete = True
    for target in targets(source, info):
        if target[0] in ready:
            continue
        row = claim_variant(asset, *target)
        if not row or not build_variant(row, info):
            complete = False
    return complete
