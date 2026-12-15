from celery import shared_task

from django.core.cache import cache
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone

from users.models import DeviceSession, ReattestProofUse, UserDevice
from users.sessions import close_family


@shared_task
def beat_heartbeat():
    cache.set("beat:heartbeat", timezone.now().isoformat(), 180)


@shared_task
def expire_stale_sessions():
    stale = DeviceSession.objects.filter(expired_at=None, revoked_at=None, refresh_expires_at__lte=timezone.now())
    for pk, did in stale.values_list("pk", "device_id").iterator():
        with transaction.atomic():
            device = UserDevice.objects.select_for_update().get(pk=did)
            family = stale.select_for_update().filter(pk=pk).first()
            if family:
                family.device = device
                close_family(family, timezone.now(), "expired")


@shared_task
def prune_credentials():
    call_command("flushexpiredtokens")
    ReattestProofUse.objects.filter(retain_until__lt=timezone.now()).delete()
