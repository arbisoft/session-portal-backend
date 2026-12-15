"""Fence retries and retire immutable HLS trees without interrupting existing grants."""

import logging
import shutil
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet
from django.utils import timezone

from events.models import HlsPackage, MediaRendition
from events.visibility import playable_assets

logger = logging.getLogger("asp_api")
Status = MediaRendition.Status
MAX_FAILURES = 5
GRANT_GRACE = timedelta(hours=7)


def asset_root(asset_id: int) -> Path:
    """Never traverse a symlink on the way to a package or worker directory."""
    root = Path(settings.MEDIA_ROOT) / "hls" / str(asset_id)
    if root.resolve() != root:
        raise ValueError("Unsafe HLS root")
    return root


def retire(packages: QuerySet) -> None:
    """Preserve the storage key across asset deletion and start the grace period exactly once."""
    now = timezone.now()
    packages.filter(retired_at=None).update(
        status=Status.RETIRED, retired_at=now, retired_asset_id=F("asset_id"), updated_at=now
    )


@transaction.atomic
def fail_jobs(jobs: QuerySet) -> None:
    """Charge only the matching lease and alert once on the final failed attempt."""
    for job in jobs.select_for_update().order_by("pk"):
        job.status = Status.FAILED
        job.attempts += 1
        job.last_failed_at = timezone.now()
        job.save()
        if job.attempts == MAX_FAILURES:
            logger.error("HLS retries exhausted asset=%s version=%s", job.asset_id, job.media_version)


def recover_stale_jobs() -> None:
    """A queued job may wait for all twenty slots, a running one only for its own timeout."""
    now = timezone.now()
    lease = timedelta(seconds=settings.VIDEO_TRANSCODE_TIMEOUT_SECONDS + 3600)
    fail_jobs(HlsPackage.objects.filter(
        Q(status=Status.PROCESSING, updated_at__lt=now - lease)
        | Q(status=Status.PENDING, updated_at__lt=now - 20 * lease)
    ))


def retry_package(job: HlsPackage) -> bool:
    """Called with the job locked and the current asset eligible for playback."""
    if job.retired_at:
        job.retired_at = job.retired_asset_id = None
        if job.inventory:
            job.status = Status.READY
            job.save()
            return False
    elif job.status != Status.FAILED:
        return False
    if job.attempts >= MAX_FAILURES:
        return False
    if job.last_failed_at and timezone.now() < job.last_failed_at + timedelta(minutes=2 ** (job.attempts - 1)):
        return False
    job.status = Status.PENDING
    job.save()
    return True


def prune_package(pk: int) -> None:
    """Claim a still-retired tree by renaming it before releasing its unique version key."""
    with transaction.atomic():
        job = HlsPackage.objects.select_for_update(skip_locked=True).filter(
            pk=pk, status=Status.RETIRED, retired_at__lt=timezone.now() - GRANT_GRACE
        ).first()
        if not job:
            return
        if job.reuse_for_version and playable_assets("mobile").filter(
            pk=job.asset_id, media_version=job.reuse_for_version,
            event__status="PUBLISHED", event__review_only=settings.REVIEW_ENVIRONMENT,
        ).exists():
            return
        root = asset_root(job.retired_asset_id)
        target = root / str(job.media_version)
        if target.is_symlink():
            raise ValueError("Unsafe HLS tree")
        trash = root / f"tmp-retired-{uuid4().hex}"
        if target.exists():
            target.rename(trash)
        job.delete()
    if trash.exists():
        shutil.rmtree(trash)


def prune_workdirs() -> None:
    """Sweep abandoned TemporaryDirectory trees, skipping every asset with a live encoder."""
    cutoff = (timezone.now() - timedelta(seconds=settings.VIDEO_TRANSCODE_TIMEOUT_SECONDS + 3600)).timestamp()
    for path in (Path(settings.MEDIA_ROOT) / "hls").glob("*/tmp*"):
        asset_id = path.parent.name
        if not asset_id.isdecimal() or path.is_symlink() or not path.is_dir():
            continue
        try:
            if path.parent != asset_root(int(asset_id)) or path.stat().st_mtime >= cutoff:
                continue
            if not HlsPackage.objects.filter(asset_id=asset_id, status=Status.PROCESSING).exists():
                shutil.rmtree(path)
        except (ValueError, OSError):
            logger.exception("HLS temporary cleanup failed asset=%s", asset_id)


def prune_retired() -> None:
    """Retry filesystem failures on the next beat without delaying unrelated packages."""
    current = playable_assets("mobile").filter(
        pk=OuterRef("asset_id"), media_version=OuterRef("media_version"),
        event__status="PUBLISHED", event__review_only=settings.REVIEW_ENVIRONMENT,
    )
    retire(HlsPackage.objects.filter(~Exists(current), asset__isnull=False))
    recover_stale_jobs()
    expired = HlsPackage.objects.filter(status=Status.RETIRED, retired_at__lt=timezone.now() - GRANT_GRACE)
    for pk in expired.values_list("pk", flat=True).iterator():
        try:
            prune_package(pk)
        except (ValueError, OSError):
            logger.exception("HLS retirement failed package=%s", pk)
    prune_workdirs()
