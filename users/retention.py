"""Retention limits for offline retries, installation fences and publication history."""

from datetime import timedelta

from django.apps import apps
from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from events.models import DownloadLicense, ViewReceipt
from users import identity
from users.models import (
    DeviceRegistrationReceipt,
    DeviceRevokeReceipt,
    DeviceSession,
    FollowFloor,
    FollowState,
    MutationReceipt,
    Notification,
    PushDelivery,
    ReattestProofUse,
    UserDevice,
)
from users.sessions import clear_token, close_family


def prune_receipts(now):
    """Protect a full month of retries and every still-verifiable proof."""
    ReattestProofUse.objects.filter(retain_until__lt=now).delete()
    cutoff = now - timedelta(days=31)
    for model in (DeviceRegistrationReceipt, ViewReceipt, MutationReceipt, DeviceRevokeReceipt):
        model.objects.filter(created_at__lt=cutoff).delete()
    # The download and progress tables arrive in independent additive migrations.
    rules = {
        "ProgressMutationReceipt": ("prune-progress-receipts", {"created_at__lt": cutoff}),
        "TransferClaim": ("prune-transfer-claims", {"updated_at__lt": cutoff}),
        "DownloadAttempt": ("prune-download-attempts", {"expires_at__lt": now - timedelta(days=1)}),
    }
    for model in apps.get_app_config("events").get_models():
        if model.__name__ in rules:
            task, filters = rules[model.__name__]
            if task not in settings.CELERY_BEAT_SCHEDULE:
                model.objects.filter(**filters).delete()


def compact_follows(cutoff):
    """Keep a revision floor even after deleting the visible unfollow tombstone."""
    stale = FollowState.objects.filter(following=False, updated_at__lt=cutoff)
    for user_id in stale.values_list("user_id", flat=True).distinct().iterator():
        with transaction.atomic():
            identity.advisory_lock("follow", user_id)
            rows = list(stale.select_for_update().filter(user_id=user_id))
            FollowFloor.objects.bulk_create(
                [
                    FollowFloor(
                        user_id=user_id, target_type=row.target_type, target_id=row.target_id, revision=row.revision
                    )
                    for row in rows
                ],
                update_conflicts=True,
                unique_fields=["user", "target_type", "target_id"],
                update_fields=["revision"],
            )
            stale.filter(pk__in=[row.pk for row in rows]).delete()


def prune_devices(cutoff):
    """Keep installation bindings, counters and eviction markers after device retirement."""
    stale = UserDevice.objects.filter(last_seen_at__lt=cutoff).filter(
        Q(active_session__isnull=False) | Q(push_token__isnull=False)
    )
    for pk in stale.values_list("pk", flat=True).iterator():
        with transaction.atomic():
            device = stale.select_for_update(skip_locked=True).filter(pk=pk).first()
            if not device:
                continue
            family = (
                DeviceSession.objects.select_for_update().filter(pk=device.active_session_id, device=device).first()
            )
            now = timezone.now()
            if family and not family.expired_at and not family.revoked_at:
                if family.last_seen_at and family.last_seen_at >= cutoff:
                    continue
                family.device = device
                close_family(family, now, "expired" if family.refresh_expires_at <= now else "inactive_device")
            elif device.push_token:
                clear_token(device, now)


def prune_engagement(now):
    """Apply independent delivery, inbox and tombstone windows without deleting dispatch decisions."""
    PushDelivery.objects.filter(created_at__lt=now - timedelta(days=30)).delete()
    Notification.objects.filter(created_at__lt=now - timedelta(days=180)).delete()
    compact_follows(now - timedelta(days=90))
    prune_devices(now - timedelta(days=90))


def reconcile_licences(full=False):
    """Revoke drifted rights without treating ordinary family expiry as a confirmed denial."""
    live = DownloadLicense.objects.filter(revoked_at=None, deleted_at=None)
    if not full:
        live = live.exclude(validated_visibility_version=F("video_asset__event__visibility_version"))
    valid = (
        Q(
            user__is_active=True,
            session__revoked_at=None,
            session__user_id=F("user_id"),
            video_asset__event_id=F("event_id"),
            video_asset__event__status="PUBLISHED",
            video_asset__association_id=F("association_id"),
            video_asset__media_version=F("media_version"),
            video_asset__playable_on_mobile=True,
            video_asset__status="READY",
            rendition__video_asset_id=F("video_asset_id"),
            rendition__media_version=F("media_version"),
            rendition__status="READY",
        )
        & ~Q(video_asset__video_file="")
        & Q(video_asset__video_file__isnull=False)
    )
    scope = Q(session__kind="reviewer", video_asset__event__review_only=True) | Q(
        session__kind="google", video_asset__event__review_only=False
    )
    invalid = live.exclude(valid & scope)
    return DownloadLicense.objects.filter(pk__in=invalid.values("pk"), revoked_at=None, deleted_at=None).update(
        revoked_at=timezone.now(), revoke_reason="reconciliation", revision=F("revision") + 1
    )
