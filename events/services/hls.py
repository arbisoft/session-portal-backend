"""Reserve bounded work and atomically publish versioned CMAF packages."""

import logging
import os
import shutil
import subprocess
import tempfile
from functools import partial
from pathlib import Path

import ffmpeg
import webvtt

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from events.grants import issue, safe_name
from events.models import HlsPackage, MediaRendition
from events.services.hls_lifecycle import asset_root, fail_jobs, recover_stale_jobs, retire, retry_package
from events.v1.transcoding import plan_conversion
from events.visibility import playable_assets
from users.config import version_tuple
from users.errors import MobileError
from users.identity import advisory_lock
from users.models import MobileAppConfig
from users.tokens import family_error

logger = logging.getLogger("asp_api")
Status = MediaRendition.Status
LADDER = {360: 800, 540: 1200, 720: 2500, 1080: 4500}
MASTER = "hls/master.m3u8"


def enabled(device=None, version=None):
    """Use live release policy, including for receivers without app headers."""
    flags = MobileAppConfig.objects.filter(flags__hls=True)
    if not device:
        return flags.exists()
    config = flags.filter(platform=device.platform).first()
    if not config:
        return False
    if version is None:
        return True
    try:
        minimum = max((1, 1, 0), version_tuple(config.flag_min_versions.get("hls", "1.1.0")))
        return version_tuple(version) >= minimum
    except MobileError:
        return False


def available_space():
    """Use the filesystem containing the actual media mount."""
    usage = shutil.disk_usage(settings.MEDIA_ROOT)
    return usage.free * 10 >= usage.total * 3


def current_assets():
    """Only certified recordings in this deployment can enter the encoder."""
    return playable_assets("mobile").filter(
        event__status="PUBLISHED", event__review_only=settings.REVIEW_ENVIRONMENT
    )


def dispatch(asset_id, version):
    """A broker outage must not break MP4 playback or strand a reserved slot."""
    from events.tasks import generate_hls  # pylint: disable=import-outside-toplevel,cyclic-import

    try:
        generate_hls.apply_async(args=[asset_id, version], queue="media")
    except Exception:  # pylint: disable=broad-exception-caught
        fail_jobs(HlsPackage.objects.filter(asset_id=asset_id, media_version=version, status=Status.PENDING))
        logger.exception("HLS dispatch failed asset=%s", asset_id)


@transaction.atomic
def enqueue(asset_id, version):
    """Serialize admission across web processes and publication workers."""
    current = current_assets().select_for_update(of=("self",)).filter(pk=asset_id, media_version=version)
    if not enabled() or not current.exists():
        return
    Path(settings.MEDIA_ROOT).mkdir(parents=True, exist_ok=True)
    if not available_space():
        return
    advisory_lock("hls", "queue")
    active = HlsPackage.objects.filter(status__in=[Status.PENDING, Status.PROCESSING])
    recover_stale_jobs()
    if active.count() >= 20:
        return
    package, created = HlsPackage.objects.select_for_update().get_or_create(
        asset_id=asset_id, media_version=version, defaults={"status": Status.PENDING}
    )
    if not created and not retry_package(package):
        return
    transaction.on_commit(partial(dispatch, asset_id, version), robust=True)


def published(event_id):
    """Schedule a newly eligible event after attachment and certification commit."""
    asset = current_assets().filter(event_id=event_id).first()
    if asset:
        enqueue(asset.pk, asset.media_version)


def variant_args(plan, height, bitrate):
    """Align closed GOP boundaries across all resolutions within a single ffmpeg pass."""
    args = ["-map", f"0:{plan.video_index}"]
    if plan.audio_index is not None:
        args += ["-map", f"0:{plan.audio_index}", "-c:a", "aac", "-b:a", "128k", "-ac", "2"]
    return args + [
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        "-vf",
        f"scale=-2:{height}",
        "-b:v",
        f"{bitrate}k",
        "-maxrate",
        f"{bitrate}k",
        "-bufsize",
        f"{2 * bitrate}k",
        "-force_key_frames",
        "expr:gte(t,n_forced*6)",
        "-sc_threshold",
        "0",
        "-flags",
        "+cgop",
        "-f",
        "hls",
        "-hls_time",
        "6",
        "-hls_segment_type",
        "fmp4",
        "-hls_playlist_type",
        "vod",
        "-hls_flags",
        "independent_segments",
        "-hls_fmp4_init_filename",
        "init.mp4",
        "-hls_segment_filename",
        f"{height}/%d.m4s",
        f"{height}/index.m3u8",
    ]


def check_variant(folder, duration):
    """Admit only contiguous, nonempty segments referenced by a finished VOD playlist."""
    lines = (folder / "index.m3u8").read_text(encoding="utf-8").splitlines()
    segments = [line for line in lines if line and not line.startswith("#")]
    seconds = sum(float(line.split(":")[1].split(",")[0]) for line in lines if line.startswith("#EXTINF:"))
    if (
        not segments
        or lines[-1] != "#EXT-X-ENDLIST"
        or '#EXT-X-MAP:URI="init.mp4"' not in lines
        or segments != [f"{index}.m4s" for index in range(len(segments))]
        or abs(seconds - duration) > max(0.5, duration * 0.0005)
    ):
        raise ValueError("Incomplete HLS package")
    if not all((folder / name).stat().st_size for name in ["init.mp4", *segments]):
        raise ValueError("Empty HLS object")
    return len(segments)


def subtitles(field, folder, duration):
    """Include empty intervals and repeat cues spanning a six-second boundary."""
    safe_name(field.storage, field.name)
    track = webvtt.read(field.path, strict=True)
    webvtt.segment(track, folder, seconds=6, mpegts=0, duration=duration)
    playlist = folder / "prog_index.m3u8"
    count = 0
    for source in folder.glob("fileSequence*.webvtt"):
        source.rename(source.with_suffix(".vtt"))
        count += 1
    data = playlist.read_text(encoding="utf-8").replace(".webvtt", ".vtt")
    playlist.write_text(data, encoding="utf-8")
    return count


def link_variants(source, folder):
    """Share only inventory-listed, immutable video objects. Never edit the previous tree."""
    root = folder.parent / str(source.media_version)
    heights = [height for height in LADDER if str(height) in source.inventory]
    if not heights or root.is_symlink():
        raise ValueError("Invalid HLS source")
    for height in heights:
        variant = root / str(height)
        target = folder / str(height)
        target.mkdir()
        count = source.inventory[str(height)]
        for name in ["index.m3u8", "init.mp4", *(f"{index}.m4s" for index in range(count))]:
            path = variant / name
            if path.resolve() != path or not path.is_file():
                raise ValueError("Unsafe HLS object")
            os.link(path, target / name)
    return heights


def encode_variants(field, folder, heights, plan):
    """Encode only when there is no certified ladder for this source."""
    command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", field.path]
    for height in heights:
        (folder / str(height)).mkdir()
        command.extend(variant_args(plan, height, LADDER[height]))
    subprocess.run(
        command, cwd=folder, check=True, capture_output=True, timeout=settings.VIDEO_TRANSCODE_TIMEOUT_SECONDS
    )


def package_files(asset, folder, source):
    """Probe the selected streams, reuse or encode the ladder and construct a fresh master."""
    field = asset.video_file
    safe_name(field.storage, field.name)
    metadata = ffmpeg.probe(field.path)
    plan = plan_conversion(metadata)
    video = next(item for item in metadata["streams"] if item["index"] == plan.video_index)
    duration = float(video.get("duration") or metadata["format"]["duration"])
    heights = [height for height in LADDER if height <= video["height"]]
    if int(duration) > asset.duration:
        raise ValueError("Source duration changed")
    if not heights:
        return {}
    if source:
        heights = link_variants(source, folder)
    else:
        encode_variants(field, folder, heights, plan)
    inventory = {}
    master = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS"]
    group = ""
    if asset.captions_file and asset.captions_file.name.lower().endswith(".vtt"):
        inventory["en"] = subtitles(asset.captions_file, folder / "sub", duration)
        master.append(
            '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="cc",NAME="English",LANGUAGE="en",'
            'DEFAULT=NO,AUTOSELECT=YES,URI="sub/prog_index.m3u8"'
        )
        group = ',SUBTITLES="cc"'
    for height in heights:
        inventory[str(height)] = check_variant(folder / str(height), duration)
        width = round(video["width"] * height / video["height"] / 2) * 2
        bandwidth = (LADDER[height] + (128 if plan.audio_index is not None else 0)) * 1000
        master.extend(
            [f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},RESOLUTION={width}x{height}{group}", f"{height}/index.m3u8"]
        )
    (folder / "master.m3u8").write_text("\n".join(master) + "\n", encoding="utf-8")
    return inventory


@transaction.atomic
def settle(job, folder, inventory):
    """Compare the worker lease and certified version before making the tree visible."""
    current = (
        current_assets()
        .select_for_update(of=("self",))
        .filter(pk=job.asset_id, media_version=job.media_version)
        .first()
    )
    locked = (
        HlsPackage.objects.select_for_update()
        .filter(pk=job.pk, status=Status.PROCESSING, updated_at=job.updated_at)
        .first()
    )
    if not locked:
        return
    if not current:
        retire(HlsPackage.objects.filter(pk=locked.pk))
        return
    retire(HlsPackage.objects.filter(asset_id=job.asset_id, media_version__lt=job.media_version))
    locked.status = Status.RETIRED
    if inventory:
        target = folder.parent / str(job.media_version)
        if target.exists():
            # A crash between rename and DB commit leaves an unadvertised complete tree.
            target.rename(folder / "orphan")
            shutil.rmtree(folder / "orphan")
        os.replace(folder, target)
        HlsPackage.objects.filter(asset=current, reuse_for_version=job.media_version).update(reuse_for_version=None)
        locked.inventory = inventory
        locked.status = Status.READY
    locked.save()


def build_package(video_asset_id, media_version):
    """Claim once, then do all expensive I/O outside database locks."""
    with transaction.atomic():
        job = (
            HlsPackage.objects.select_for_update()
            .filter(asset_id=video_asset_id, media_version=media_version, status=Status.PENDING)
            .first()
        )
        if not job:
            return
        job.status = Status.PROCESSING
        job.save()
    lease = HlsPackage.objects.filter(pk=job.pk, status=Status.PROCESSING, updated_at=job.updated_at)
    try:
        source = HlsPackage.objects.filter(asset_id=video_asset_id, reuse_for_version=media_version).first()
        asset = current_assets().filter(pk=video_asset_id, media_version=media_version).first()
        if not asset:
            retire(lease)
            return
        if not enabled() or not available_space():
            fail_jobs(lease)
            return
        root = asset_root(asset.pk)
        root.mkdir(parents=True, exist_ok=True)
        if not connection.in_atomic_block:
            connection.close()
        with tempfile.TemporaryDirectory(dir=root) as work:
            folder = Path(work)
            inventory = package_files(asset, folder, source)
            settle(job, folder, inventory)
    except Exception:
        fail_jobs(lease)
        raise


def source_for(request, asset):
    """Offer progressive playback while the first viewer's package is being built."""
    family = getattr(request, "family", None)
    if not family or family_error(family, timezone.now(), request=request):
        return None
    device = family.device
    version = request.headers.get("X-App-Version", device.app_version)
    if not asset.playable_on_mobile or not enabled(device, version):
        return None
    ready = HlsPackage.objects.filter(asset=asset, media_version=asset.media_version, status=Status.READY)
    if not ready.exists():
        transaction.on_commit(partial(enqueue, asset.pk, asset.media_version), robust=True)
        return None
    path, expires = issue(request, asset, "hls", MASTER)
    return {"type": "hls", "url": settings.PUBLIC_API_ORIGIN + path, "expires_at": expires}
