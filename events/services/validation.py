"""Validate a bounded page of offline rights and retain terminal decisions."""

from datetime import datetime
from uuid import UUID

from django.db import transaction
from django.db.models import F, Prefetch, Q
from django.utils import timezone

from events.models import DownloadLicense
from events.services.downloads import deadline, denial, lock_family, locked_licenses
from events.services.licenses import REVIEW_LIMIT, live_review_licenses
from events.visibility import playable_assets, scoped_events
from users.errors import MobileError
from users.models import DeviceSession


def revoke(row: DownloadLicense, reason: str, now: datetime) -> None:
    """The caller owns the row lock. A terminal transition advances revision once."""
    if not row.revoked_at and not row.deleted_at:
        row.revoked_at, row.revoke_reason = now, reason
        row.revision += 1


def result(row: DownloadLicense, status: str, reason: str | None = None) -> dict:
    """All known responses carry the current stored deadline and revision."""
    return {
        "license_id": row.pk,
        "status": status,
        "offline_valid_until": row.offline_valid_until,
        "revision": row.revision,
        "reason": reason,
    }


def extend(row: DownloadLicense, item: dict, now: datetime, until: datetime) -> dict:
    """One revision covers simultaneous changes to metadata and expiry."""
    expired = row.offline_valid_until <= now
    asset = row.video_asset
    modified = max(asset.event.modified, asset.modified)
    if row.offline_valid_until != until or row.snapshot_modified != modified:
        row.revision += 1
    row.offline_valid_until = until
    row.snapshot_modified = modified
    row.validated_visibility_version = asset.event.visibility_version
    row.last_validated_at = now
    if item["modified"] != modified:
        return {**result(row, "updated"), "event": asset.event}
    return result(row, "renewed" if expired else "valid")


def denied_result(row: DownloadLicense, reason: str) -> dict:
    """Keep the internal audit reason separate from public client actions."""
    if reason == "media_changed":
        return result(row, "media_changed")
    if reason == "not_supported":
        reason = "unpublished"
    if reason not in {"deleted", "unpublished", "detached", "account_inactive"}:
        reason = "session_revoked"
    return result(row, "revoked", reason)


class ValidationPage:
    """Share visibility, disk checks and reviewer capacity under a single family lock."""

    def __init__(self, family: DeviceSession, rows: list[DownloadLicense]):
        self.now = timezone.now()
        self.until = deadline(family, self.now)
        if self.until <= self.now:
            raise MobileError("reattest_required", 401)
        scoped = scoped_events(family.user, client="mobile").filter(pk__in={row.event_id for row in rows})
        self.events = {
            event.pk: event
            for event in scoped.prefetch_related(Prefetch("videos", queryset=playable_assets("mobile")))
        }
        self.files = {}
        self.changed = {}
        self.slots = None
        if family.kind == "reviewer":
            self.slots = REVIEW_LIMIT - live_review_licenses(family, self.now).count()

    def decide(self, row: DownloadLicense | None, item: dict) -> dict:
        """Apply mutations in licence order, never trusting client media versions."""
        if not row or row.event_id != item["event_id"]:
            return {
                "license_id": item["license_id"], "revision": 0, "status": "revoked",
                "reason": "unknown", "offline_valid_until": None,
            }
        reason = denial(row, self.now, events=self.events, files=self.files)
        if reason:
            if not row.revoked_at and not row.deleted_at:
                if self.slots is not None and row.offline_valid_until > self.now:
                    self.slots += 1
                revoke(row, reason, self.now)
                self.changed[row.pk] = row
            return denied_result(row, reason)
        if self.slots is not None and row.offline_valid_until <= self.now:
            if self.slots <= 0:
                return result(row, "expired", "reviewer_cap_reached")
            self.slots -= 1
        row.video_asset.event = self.events[row.event_id]
        self.changed[row.pk] = row
        return extend(row, item, self.now, self.until)

    def save(self) -> None:
        """Persist the page only after accounting for reviewer slots under the issuance lock."""
        DownloadLicense.objects.bulk_update(
            self.changed.values(),
            ["offline_valid_until", "last_validated_at", "snapshot_modified", "validated_visibility_version",
             "revision", "revoked_at", "revoke_reason"],
        )


@transaction.atomic
def validate_page(session: DeviceSession, items: list[dict]) -> list[dict]:
    """Lock only owned licences in stable order, restoring the caller's order on return."""
    if not items:
        return []
    family = lock_family(session)
    rows = (
        locked_licenses(family)
        .filter(pk__in=[item["license_id"] for item in items])
        .select_related("video_asset__event", "rendition")
    )
    by_id = {}
    for row in rows:
        row.session = family
        row.user = family.user
        by_id[row.pk] = row
    page = ValidationPage(family, list(by_id.values()))
    results = [None] * len(items)
    for index, item in sorted(enumerate(items), key=lambda pair: pair[1]["license_id"]):
        results[index] = page.decide(by_id.get(item["license_id"]), item)
    page.save()
    return results


@transaction.atomic
def reconcile_one(pk: UUID) -> bool:
    """Never extend an entitlement or advance its validation watermark during a sweep."""
    row = (
        DownloadLicense.objects.select_for_update(of=("self",), skip_locked=True)
        .select_related(
            "session__device", "session__user", "session__user__profile", "video_asset__event", "rendition__video_asset"
        )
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
        DownloadLicense.objects.filter(pk=row.pk).update(revoked_at=now, revoke_reason=reason, revision=row.revision)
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
