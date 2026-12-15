"""Resolve live offline rights for grant-protected media."""

from datetime import datetime

from django.utils import timezone

from events.grants import safe_name
from events.models import DownloadLicense, MediaRendition, VideoAsset
from events.visibility import playable_asset_for, scoped_events
from users.errors import MobileError
from users.tokens import family_error


def available(row: MediaRendition) -> bool:
    """Never advertise an incomplete, missing or differently sized file."""
    field = row.source_file
    if not field or row.size_bytes <= 0 or len(row.sha256) != 64:
        return False
    try:
        safe_name(field.storage, field.name)
        return field.size == row.size_bytes
    except (MobileError, OSError):
        return False


def caption_field(asset: VideoAsset):
    """Only the normalized WebVTT track can be licensed."""
    field = asset.captions_file
    if field and field.name.lower().endswith(".vtt"):
        safe_name(field.storage, field.name)
        if field.storage.exists(field.name):
            return field
    return None


def variants(asset: VideoAsset):
    """Filter against the same certified version on options and issue."""
    return asset.renditions.filter(kind="mp4", media_version=asset.media_version, status="READY").order_by(
        "height", "pk"
    )


def denial(row: DownloadLicense, now: datetime) -> str | None:
    """Compare live state independently of the scheduler and of the last validated visibility version."""
    if row.deleted_at:
        return "deleted"
    if row.revoked_at:
        return row.revoke_reason or "session_revoked"
    if not row.session.user.is_active:
        return "account_inactive"
    if row.session.user_id != row.user_id or family_error(row.session, now):
        return "session_revoked"
    return media_denial(row)


def media_denial(row: DownloadLicense) -> str | None:
    """Distinguish an unavailable association from an immutable media replacement."""
    asset = row.video_asset
    if not asset:
        return "deleted"
    if asset.event_id != row.event_id or asset.association_id != row.association_id:
        return "detached"
    if asset.media_version != row.media_version:
        return "media_changed"
    if not scoped_events(row.session.user, client="mobile").filter(pk=row.event_id).exists():
        return "unpublished"
    selected = playable_asset_for(row.session.user, asset.event, client="mobile")
    return rendition_denial(row, selected)


def rendition_denial(row: DownloadLicense, selected: VideoAsset | None) -> str | None:
    """Check the stored association against the currently downloadable MP4."""
    if not selected or selected.pk != row.video_asset_id:
        return "not_supported"
    rendition = row.rendition
    if not rendition or not variants(selected).filter(pk=rendition.pk).exists() or not available(rendition):
        return "deleted"
    return None


def require_live(row: DownloadLicense | None, *, replay=False) -> None:
    """Expired rights require validation. URL renewal never extends a licence."""
    now = timezone.now()
    reason = denial(row, now) if row else "unknown"
    if reason or row.offline_valid_until <= now:
        raise MobileError("media_changed" if reason == "media_changed" and not replay else "license_revoked", 410)
