"""Recheck offline rights one row at a time, retaining terminal decisions."""

from datetime import datetime
from uuid import UUID

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from events.models import DownloadLicense
from events.services.downloads import deadline, denial, lock_family, locked_licenses
from users.errors import MobileError
from users.models import DeviceSession


def revoke(row: DownloadLicense, reason: str, now: datetime) -> None:
    """The caller owns the row lock. A terminal transition advances revision once."""
    if not row.revoked_at and not row.deleted_at:
        row.revoked_at, row.revoke_reason = now, reason
        row.revision += 1
        DownloadLicense.objects.filter(pk=row.pk).update(
            revoked_at=now, revoke_reason=reason, revision=row.revision
        )


def result(row: DownloadLicense, status: str, reason: str | None = None) -> dict:
    """All known responses carry the current stored deadline and revision."""
    return {
        "license_id": row.pk,
        "status": status,
        "offline_valid_until": row.offline_valid_until,
        "revision": row.revision,
        "reason": reason,
    }


def extend(row: DownloadLicense, item: dict, now: datetime) -> dict:
    """One revision covers simultaneous changes to metadata and expiry."""
    until = deadline(row.session, now)
    expired = row.offline_valid_until <= now
    if until <= now:
        return result(row, "expired", "reattest_required")
    asset = row.video_asset
    modified = max(asset.event.modified, asset.modified)
    refresh = item["modified"] != modified
    old = row.offline_valid_until
    row.offline_valid_until = until
    if old != until or row.snapshot_modified != modified:
        row.revision += 1
    row.snapshot_modified = modified
    row.validated_visibility_version = asset.event.visibility_version
    row.last_validated_at = now
    try:
        row.save(
            update_fields=[
                "offline_valid_until",
                "last_validated_at",
                "snapshot_modified",
                "validated_visibility_version",
                "revision",
            ]
        )
    except MobileError as exc:
        if exc.get_codes() != "reviewer_cap_reached" or not expired:
            raise
        row.refresh_from_db()
        return result(row, "expired", "reviewer_cap_reached")
    if refresh:
        return {**result(row, "updated"), "event": asset.event}
    return result(row, "renewed" if expired else "valid")


@transaction.atomic
def validate_one(session: DeviceSession, item: dict) -> dict:
    """Serialize review capacity, then lock just this licence for its decision."""
    family = lock_family(session)
    row = locked_licenses(family).filter(pk=item["license_id"], event_id=item["event_id"]).first()
    if not row:
        return {
            "license_id": item["license_id"],
            "revision": 0,
            "status": "revoked",
            "reason": "unknown",
            "offline_valid_until": None,
        }
    row.session = family
    now = timezone.now()
    reason = denial(row, now)
    if not reason and row.media_version != item["media_version"]:
        reason = "media_changed"
    if reason:
        revoke(row, reason, now)
        if reason == "media_changed":
            return result(row, "media_changed")
        if reason == "not_supported":
            reason = "unpublished"
        if reason not in {"deleted", "unpublished", "detached", "account_inactive"}:
            reason = "session_revoked"
        return result(row, "revoked", reason)
    return extend(row, item, now)


@transaction.atomic
def reconcile_one(pk: UUID) -> bool:
    """Never extend an entitlement or advance its validation watermark during a sweep."""
    row = (
        DownloadLicense.objects.select_for_update(skip_locked=True)
        .filter(
            pk=pk,
            revoked_at=None,
            deleted_at=None,
        )
        .first()
    )
    if not row:
        return False
    now = timezone.now()
    reason = denial(row, now)
    if reason:
        revoke(row, reason, now)
    return bool(reason)


def reconcile(full: bool) -> int:
    """Stream candidates in stable order, including associations whose parent has disappeared."""
    rows = DownloadLicense.objects.filter(revoked_at=None, deleted_at=None)
    if not full:
        rows = rows.filter(
            Q(video_asset__event__isnull=True)
            | ~Q(validated_visibility_version=F("video_asset__event__visibility_version"))
            | ~Q(media_version=F("video_asset__media_version"))
            | ~Q(association_id=F("video_asset__association_id"))
            | Q(user__is_active=False)
            | Q(session__revoked_at__isnull=False)
            | Q(session__expired_at__isnull=False)
        )
    return sum(reconcile_one(pk) for pk in rows.order_by("pk").values_list("pk", flat=True).iterator())
