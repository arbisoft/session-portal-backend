import logging
import os
import re
import tempfile
from datetime import timedelta
from functools import partial
from urllib.parse import urlparse

import requests
from celery import shared_task
from PIL.Image import DecompressionBombError

from django.conf import settings
from django.core.files import File
from django.db import DatabaseError, transaction
from django.utils import timezone

from events import renditions, thumbnails
from events.media import TranscodeError, ingest_source
from events.models import (
    DownloadAttempt,
    ProgressMutationReceipt,
    TransferClaim,
    VideoAsset,
    WatchProgress,
    WatchProgressSession,
)
from events.services.eligibility import (
    change_asset,
    clean_retired,
    finish_media_work,
    recover_media_requests,
    start_conversion,
    start_media_work,
)
from events.services.hls import build_package
from events.services.hls_lifecycle import prune_retired
from events.services.validation import reconcile
from events.v1.uploads import cleanup_sessions, conversion_claim, finalize_session, release_idle_connection
from users.models import DeviceSession
from users.sessions import revoke_user_sessions

logger = logging.getLogger("asp_api")


def queue_normalisation(pk: int) -> None:
    """Dispatch only after the uploaded or imported file is visible to the media worker."""
    transaction.on_commit(partial(normalise_upload.apply_async, args=[pk], queue="media"))


def _get_file_id(url):
    """Extract file ID from various Google Drive link formats."""
    if 'drive.google.com/file/d/' in url:
        return url.split('/file/d/')[1].split('/')[0]
    if 'drive.google.com/open?id=' in url:
        return urlparse(url).query.split('=')[1]
    return None


def _download_google_drive_file(file_id):
    """Download a file from Google Drive using a session with confirmation handling."""
    session = requests.Session()
    url = "https://drive.google.com/uc"
    params = {'id': file_id, 'export': 'download'}

    response = session.get(url, params=params, stream=True, timeout=30)
    response.raise_for_status()

    token = next((value for key, value in response.cookies.items() if key.startswith('download_warning')), None)
    if token:
        params['confirm'] = token
        response = session.get(url, params=params, stream=True, timeout=30)
        response.raise_for_status()

    if 'text/html' in response.headers.get('content-type', ''):
        response = session.get(
            f"https://drive.usercontent.google.com/download?id={file_id}&confirm=t",
            stream=True,
            timeout=30
        )
        response.raise_for_status()

        if 'text/html' in response.headers.get('content-type', ''):
            raise ValueError("Unable to download file - received HTML instead of video file")

    return response


def _save_video_file(video_asset, response, filename):
    """Save the downloaded video file to VideoAsset."""
    with tempfile.NamedTemporaryFile(suffix=os.path.splitext(filename)[1]) as temp_file:
        total_size = sum(temp_file.write(chunk) for chunk in response.iter_content(chunk_size=8192))
        if total_size < 100:
            raise ValueError("Downloaded file is too small")
        temp_file.seek(0)
        video_asset.video_file.save(filename, File(temp_file), save=False)
    current = change_asset(
        video_asset.pk,
        expected={"status": "PROCESSING", "media_version": video_asset.media_version},
        video_file=video_asset.video_file.name,
    )
    if not current:
        video_asset.video_file.delete(save=False)
        raise ValueError("Stale import")
    queue_normalisation(current.pk)


@shared_task
def download_google_drive_video(video_asset_id, drive_link):
    """Download video from Google Drive and attach it to VideoAsset."""
    try:
        logger.info("Drive download started asset=%s", video_asset_id)
        video_asset = VideoAsset.objects.get(id=video_asset_id)

        file_id = _get_file_id(drive_link)
        if not file_id:
            raise ValueError(f"Invalid Google Drive link: {drive_link}")

        response = _download_google_drive_file(file_id)

        content_disposition = response.headers.get('content-disposition', '')
        filename = re.search('filename="(.+)"', content_disposition)
        filename = filename.group(1) if filename else f'video_{video_asset_id}.mp4'

        _save_video_file(video_asset, response, filename)

        logger.info("Drive download saved asset=%s", video_asset_id)
        return True

    except VideoAsset.DoesNotExist:
        return False
    except (requests.exceptions.RequestException, ValueError):
        logger.error("Drive import failed asset=%s", video_asset_id)
    change_asset(
        video_asset_id,
        expected={"status": "PROCESSING", "media_version": video_asset.media_version},
        status=VideoAsset.VideoStatus.FAILED,
    )
    return False


@shared_task(autoretry_for=(OSError,), retry_backoff=True, retry_backoff_max=900, max_retries=5)
def finalize_upload_session(session_id):
    """
    Verify and register a fully uploaded file. Idempotent, so redelivery and the stale-finalization sweep are safe.

    Storage errors are retried with backoff. Anything else leaves the session FINALIZING for the sweep to re-queue
    until it times out.
    """
    session = finalize_session(session_id)
    return session.status if session else None


@shared_task
def cleanup_upload_sessions():
    """ Expire abandoned upload sessions and remove what they leave behind. Schedule it, e.g. hourly """
    return cleanup_sessions()


@shared_task
def normalise_asset(pk):
    """Recheck historical eligibility after waiting on the media queue."""
    asset = VideoAsset.objects.filter(pk=pk, status="READY", playable_on_mobile=False, duration__gt=0).first()
    if asset and asset.video_file:
        try:
            ingest_source(asset, asset.video_file.path, backfill=True)
        except TranscodeError:
            logger.warning("Backfill certification failed or superseded asset=%s", pk)


@shared_task(
    acks_late=True,
    reject_on_worker_lost=True,
    autoretry_for=(DatabaseError, OSError),
    retry_backoff=30,
    retry_backoff_max=300,
    max_retries=3,
)
def normalise_upload(pk: int) -> None:
    """Convert a committed upload outside row locks and ignore live or settled deliveries."""
    asset = start_conversion(pk)
    if not asset:
        return
    with conversion_claim(asset.video_file.path) as claimed:
        if not claimed:
            return
        release_idle_connection()
        try:
            ingest_source(asset, asset.video_file.path)
        except TranscodeError:
            logger.warning("Upload normalization failed or superseded asset=%s", pk)


@shared_task
def fail_stale_uploads() -> int:
    """Settle interrupted conversions and exhausted retries after the conversion timeout plus an hour of grace."""
    cutoff = timezone.now() - timedelta(seconds=settings.VIDEO_TRANSCODE_TIMEOUT_SECONDS, hours=1)
    stale = VideoAsset.objects.filter(status="PROCESSING", conversion_started_at__lte=cutoff).only(
        "pk", "video_file", "media_version", "conversion_started_at"
    )
    failed = 0
    for asset in stale.iterator():
        expected = {
            "status": "PROCESSING", "media_version": asset.media_version,
            "conversion_started_at": asset.conversion_started_at,
        }
        try:
            path = asset.video_file.path if asset.video_file else None
            with conversion_claim(path, allow_unreadable=True) as claimed:
                if claimed and change_asset(asset.pk, expected=expected, status="FAILED"):
                    logger.warning("Stale upload failed asset=%s", asset.pk)
                    failed += 1
        except OSError:
            logger.exception("Could not check upload claim asset=%s", asset.pk)
    return failed


MEDIA_TASK = {
    "acks_late": True, "reject_on_worker_lost": True,
    "autoretry_for": (DatabaseError,), "retry_backoff": 30, "retry_backoff_max": 300, "max_retries": 3,
}


def run_media_work(asset: VideoAsset, kind: str, requested: str | None) -> None:
    """Fence delayed deliveries and serialize attempts without a transaction around conversion."""
    due = getattr(asset, f"{kind}_requested_at")
    if not due or due > timezone.now() or (requested and due.isoformat() != requested):
        return
    field = asset.video_file if kind == "rendition" else asset.thumbnail
    with conversion_claim(field.path, allow_unreadable=True) as claimed:
        if not claimed or not start_media_work(asset, kind):
            return
        try:
            if kind == "rendition":
                success = renditions.generate(asset)
            else:
                thumbnails.generate(asset)
                success = True
        except (OSError, ValueError, TranscodeError, DecompressionBombError):
            logger.exception("Media processing failed kind=%s asset=%s", kind, asset.pk)
            success = False
        finish_media_work(asset, kind, success)


@shared_task(**MEDIA_TASK)
def generate_renditions(video_asset_id: int, media_version: int, requested: str | None = None) -> None:
    """Ignore delayed messages for superseded or uncertified sources."""
    asset = VideoAsset.objects.filter(
        pk=video_asset_id, media_version=media_version, status="READY", playable_on_mobile=True,
    ).first()
    if asset and asset.video_file:
        run_media_work(asset, "rendition", requested)


@shared_task(**MEDIA_TASK)
def generate_thumbnails(video_asset_id: int, requested: str | None = None) -> None:
    """Generate all poster variants for the currently stored source."""
    asset = VideoAsset.objects.filter(pk=video_asset_id).first()
    if asset and asset.thumbnail:
        run_media_work(asset, "thumbnail", requested)


@shared_task
def recover_media_work() -> None:
    """Recover missed dispatches, interrupted conversions and failed file cleanup."""
    for kind in ("rendition", "thumbnail"):
        recover_media_requests(kind)
    clean_retired()


@shared_task
def reconcile_licences(full: bool = False) -> int:
    """Revoke inactive accounts even after bulk changes that bypass Django's save hooks."""
    inactive = DeviceSession.objects.filter(user__is_active=False, revoked_at=None)
    for user_id in inactive.values_list("user_id", flat=True).distinct().iterator():
        revoke_user_sessions(user_id)
    return reconcile(full)


@shared_task
def prune_download_attempts() -> None:
    """Retain admissions for one full day beyond the signed expiry."""
    DownloadAttempt.objects.filter(expires_at__lt=timezone.now() - timedelta(days=1)).delete()


@shared_task
def prune_transfer_claims() -> None:
    """Outlive the native deletion outbox and preserve idempotency while a licence is retained."""
    TransferClaim.objects.filter(updated_at__lt=timezone.now() - timedelta(days=31)).delete()


@shared_task
def prune_progress_receipts():
    """Keep operation replies beyond the 30-day client outbox and history for one year."""
    now = timezone.now()
    ProgressMutationReceipt.objects.filter(created_at__lt=now - timedelta(days=31)).delete()
    cutoff = now - timedelta(days=365)
    WatchProgressSession.objects.filter(updated_at__lt=cutoff).delete()
    WatchProgress.objects.filter(server_received_at__lt=cutoff).delete()


@shared_task(acks_late=True, reject_on_worker_lost=True)
def generate_hls(video_asset_id, media_version):
    """Package a previously admitted version on the media queue."""
    build_package(video_asset_id, media_version)


@shared_task
def prune_hls() -> None:
    """Remove retired packages after all outstanding tree grants have expired."""
    prune_retired()
