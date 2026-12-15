from celery import shared_task

from django.core.cache import cache
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone

from users import retention
from users.models import DeviceSession, UserDevice
from users.push.delivery import send_due
from users.push.publication import fan_out, repair_publications
from users.sessions import close_family
from users.tokens import family_error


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
            family = stale.select_for_update().filter(pk=pk).first()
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


@shared_task
def reconcile_licences(full=False):
    """Check changed catalog epochs frequently and all outstanding rights daily."""
    return retention.reconcile_licences(full)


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
