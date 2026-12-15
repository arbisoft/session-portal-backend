from datetime import datetime

from django.db.models import F
from django.utils import timezone

from events.models import DownloadLicense
from users.errors import MobileError
from users.identity import advisory_lock
from users.models import DeviceSession, UserDevice
from users.tokens import family_error, reviewer_deadline

REVIEW_LIMIT = 20


def enforce_review_limit(license_row):
    """Run before issuing or reviving a licence, in the same transaction as its write."""
    advisory_lock("reviewer", license_row.user_id)
    device = UserDevice.objects.select_for_update().get(pk=license_row.session.device_id)
    family = DeviceSession.objects.select_for_update().get(pk=license_row.session_id)
    family.device = device
    now = timezone.now()
    if family_error(family, now) or family.user_id != license_row.user_id:
        raise MobileError("reviewer_only", 403)
    license_row.offline_valid_until = min(
        license_row.offline_valid_until, family.expires_hard_at, reviewer_deadline(family.user)
    )
    if license_row.deleted_at or license_row.revoked_at or license_row.offline_valid_until <= now:
        return
    if live_review_licenses(family, now).exclude(pk=license_row.pk).count() >= REVIEW_LIMIT:
        raise MobileError("reviewer_cap_reached", 403)


def live_review_licenses(family: DeviceSession, now: datetime):
    """Count only active installations while holding the account-wide reviewer lock."""
    return DownloadLicense.objects.filter(
        user_id=family.user_id,
        revoked_at=None,
        deleted_at=None,
        offline_valid_until__gt=now,
        session__user_id=family.user_id,
        session__kind="reviewer",
        session__revoked_at=None,
        session__expired_at=None,
        session__refresh_expires_at__gt=now,
        session__expires_hard_at__gt=now,
        session__device__active_session_id=F("session_id"),
    )


def revoke_licenses(now, reason, **scope):
    """Invalidate each matching live licence exactly once."""
    DownloadLicense.objects.filter(revoked_at=None, deleted_at=None, **scope).update(
        revoked_at=now, revoke_reason=reason, revision=F("revision") + 1
    )
