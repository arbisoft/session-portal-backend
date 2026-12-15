import logging
from datetime import timedelta

from celery import shared_task

from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone

from users import retention
from users.directory import Uncertain, age_seconds, synchronize
from users.models import DeviceSession, DirectoryRun, UserDevice
from users.push.delivery import send_due
from users.push.publication import fan_out, repair_publications
from users.sessions import close_family
from users.tokens import family_error

logger = logging.getLogger("asp_api")


@shared_task
def beat_heartbeat():
    """Keep the scheduler probe alive for three missed intervals."""
    cache.set("beat:heartbeat", timezone.now().isoformat(), 180)


@shared_task
def expire_stale_sessions():
    """Recheck each deadline under lock before clearing the active registration."""
    stale = DeviceSession.objects.filter(expired_at=None, revoked_at=None, refresh_expires_at__lte=timezone.now())
    for pk, did in stale.values_list("pk", "device_id").iterator():
        with transaction.atomic():
            device = UserDevice.objects.select_for_update().get(pk=did)
            family = stale.select_for_update(of=("self",)).select_related("user", "user__profile").filter(pk=pk).first()
            if family:
                family.device = device
                now = timezone.now()
                denial = family_error(family, now)
                reason = denial if denial in ("session_expired_hard", "account_inactive") else "expired"
                close_family(family, now, reason)


@shared_task
def prune_credentials():
    """Retire expired token records and receipts older than the offline retry window."""
    call_command("flushexpiredtokens")
    retention.prune_receipts(timezone.now())


@shared_task
def prune_engagement():
    """Keep bounded personal and transport history."""
    retention.prune_engagement(timezone.now())


@shared_task(bind=True, max_retries=5, default_retry_delay=900)
def sync_directory(self):
    """Retry a complete fresh snapshot, never resume at an uncertain page."""
    try:
        return synchronize()
    except Uncertain as exc:
        raise self.retry(exc=exc) from exc


@shared_task
def monitor_directory():
    """Alert independently of the nightly task, including before its first success."""
    if settings.REVIEW_ENVIRONMENT or not settings.DIRECTORY_ENABLED:
        return
    abandoned = DirectoryRun.objects.filter(
        customer=settings.DIRECTORY_CUSTOMER, status="running", started_at__lt=timezone.now() - timedelta(hours=1)
    )
    if abandoned.update(status="quarantined", reason="timeout", finished_at=timezone.now()):
        logger.error("Directory worker timed out")
        sync_directory.delay()
    age = age_seconds()
    if age is None or age > 86400:
        logger.error("Directory snapshot stale age_seconds=%s", age)


@shared_task(ignore_result=True)
def publish_notifications():
    """Advance publication and delivery cursors independently of provider latency."""
    fan_out()


@shared_task(ignore_result=True)
def repair_candidates():
    """Recover missing recent publication work."""
    repair_publications()


@shared_task(ignore_result=True)
def deliver_notifications():
    """Send due work, including abandoned claims."""
    send_due()
