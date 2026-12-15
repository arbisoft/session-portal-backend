"""Session-scoped transfer reservations and live offline entitlements."""

import hashlib
import logging
from datetime import datetime, timedelta
from uuid import UUID

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.db import transaction
from django.utils import timezone

from events.grants import safe_name, validate_key
from events.models import DownloadLicense, Event, MediaRendition, TransferClaim, VideoAsset
from events.visibility import (
    can_access_catalog,
    playable_asset_for,
    playable_assets,
    resolve_mobile_event,
    scoped_events,
)
from users.config import app_config, version_tuple
from users.errors import MobileError
from users.identity import advisory_lock
from users.models import DeviceSession, UserDevice, default_policy
from users.tokens import family_error, reviewer_deadline

logger = logging.getLogger("asp_api")


def enabled(family: DeviceSession, version: str | None) -> bool:
    """Use the installation's authenticated platform for download availability."""
    config = app_config(family.device.platform)
    minimum = config["flag_min_versions"].get("downloads")
    return config["flags"]["downloads"] and (
        not minimum or version_tuple(version or family.device.app_version or "0.0.0") >= version_tuple(minimum)
    )


def deadline(family: DeviceSession, now: datetime, *, request=None) -> datetime:
    """The shorter of the configured term and the remaining attestation window wins."""
    policy = {**default_policy(), **app_config(family.device.platform)["download_policy"]}
    until = min(
        now + timedelta(days=policy["license_ttl_days"]),
        family.last_attested_at + timedelta(days=policy["offline_grace_days"]),
    )
    if family.expires_hard_at:
        until = min(until, family.expires_hard_at, reviewer_deadline(family.user, request=request))
    return until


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
        if isinstance(field.storage, FileSystemStorage):
            safe_name(field.storage, field.name)
        else:
            validate_key(field.name)
        if field.storage.exists(field.name):
            return field
    return None


def variants(asset: VideoAsset):
    """Filter against the same certified version on options and issue."""
    return asset.renditions.filter(kind="mp4", media_version=asset.media_version, status="READY").order_by(
        "height", "pk"
    )


def options(request, slug: str) -> dict:
    """Distinguish an unplayable source from a source still waiting for encodes."""
    event = resolve_mobile_event(request, slug)
    asset = event.playable_video()
    result = {
        "downloadable": False,
        "streamable": bool(asset),
        "reason": None,
        "renditions": [],
        "offline_valid_until_preview": deadline(request.family, timezone.now(), request=request),
    }
    if not enabled(request.family, request.headers.get("X-App-Version")):
        result["reason"] = "disabled"
    elif not asset:
        pending = VideoAsset.objects.filter(event=event, status="PROCESSING").exists()
        result["reason"] = "processing" if pending else "not_supported"
    else:
        caption = caption_field(asset)
        size = caption.size if caption else 0
        renditions = list(variants(asset))
        for row in renditions:
            row.video_asset = asset
        result["renditions"] = [
            {
                "id": row.pk,
                "label": row.label,
                "height": row.height,
                "size_bytes": row.size_bytes,
                "caption_bytes": size,
            }
            for row in renditions
            if available(row)
        ]
        result["downloadable"] = bool(result["renditions"])
        if not result["downloadable"]:
            result["reason"] = "variants_pending"
    return result


def lock_family(session: DeviceSession) -> DeviceSession:
    """Match login's reviewer, installation, family order before claims or licences."""
    if session.kind == "reviewer":
        advisory_lock("reviewer", session.user_id)
    device = UserDevice.objects.select_for_update().get(pk=session.device_id)
    family = (
        DeviceSession.objects.select_for_update(of=("self",))
        .select_related("user", "user__profile")
        .get(pk=session.pk)
    )
    family.device = device
    error = family_error(family, timezone.now())
    if error or family.user_id != session.user_id:
        raise MobileError(error or "token_invalid")
    return family


def lock_claim(family: DeviceSession, transfer_id: UUID, state: str) -> TransferClaim:
    """INSERT ON CONFLICT DO NOTHING, then wait for the winner's committed state."""
    key = {"session": family, "transfer_id": transfer_id}
    TransferClaim.objects.bulk_create([TransferClaim(**key, state=state)], ignore_conflicts=True)
    return TransferClaim.objects.select_for_update().get(**key)


def locked_licenses(family: DeviceSession):
    """Scope the lookup before locking so a foreign licence is indistinguishable from a missing one."""
    return (
        DownloadLicense.objects.select_for_update(of=("self",))
        .filter(session=family, user_id=family.user_id)
        .order_by("pk")
    )


def denial(row: DownloadLicense, now: datetime, *, events=None, files=None) -> str | None:
    """Compare live state independently of the scheduler and of the last validated visibility version."""
    if row.deleted_at:
        return "deleted"
    if row.revoked_at:
        return row.revoke_reason or "session_revoked"
    if events is not None:
        # The validation page has already locked and authenticated this family.
        return media_denial(row, events=events, files=files)
    if not row.session.user.is_active:
        return "account_inactive"
    if row.session.user_id != row.user_id or family_error(row.session, now):
        return "session_revoked"
    return media_denial(row)


def media_denial(row: DownloadLicense, *, events=None, files=None) -> str | None:
    """Distinguish an unavailable association from an immutable media replacement."""
    asset = row.video_asset
    if not asset:
        return "deleted"
    if asset.event_id != row.event_id or asset.association_id != row.association_id:
        return "detached"
    if asset.media_version != row.media_version:
        return "media_changed"
    if events is not None:
        if row.event_id not in events:
            return "unpublished"
        selected = events[row.event_id].playable_video()
    else:
        event = asset.event
        if (
            not event
            or not can_access_catalog(row.session.user, client="mobile")
            or event.status != Event.EventStatus.PUBLISHED
            or event.review_only != settings.REVIEW_ENVIRONMENT
        ):
            return "unpublished"
        selected = playable_assets("mobile").filter(event_id=row.event_id).first()
    return rendition_denial(row, selected, files)


def rendition_denial(row: DownloadLicense, selected: VideoAsset | None, files=None) -> str | None:
    """Check the stored association against the currently downloadable MP4."""
    if not selected or selected.pk != row.video_asset_id:
        return "not_supported"
    rendition = row.rendition
    if (
        not rendition or rendition.video_asset_id != selected.pk or rendition.media_version != selected.media_version
        or rendition.kind != "mp4" or rendition.status != "READY"
    ):
        return "deleted"
    if files is None:
        return None if available(rendition) else "deleted"
    if rendition.pk not in files:
        rendition.video_asset = selected
        files[rendition.pk] = available(rendition)
    return None if files[rendition.pk] else "deleted"


def require_live(row: DownloadLicense | None, *, replay=False) -> None:
    """Expired rights require validation. URL renewal never extends a licence."""
    now = timezone.now()
    reason = denial(row, now) if row else "unknown"
    if reason or row.offline_valid_until <= now:
        raise MobileError("media_changed" if reason == "media_changed" and not replay else "license_revoked", 410)


def create_license(family: DeviceSession, data: dict, version: str | None) -> DownloadLicense:
    """Lock the event before choosing the downloadable source, serializing against eligibility writes."""
    event = scoped_events(family.user, client="mobile").select_for_update().filter(pk=data["event_id"]).first()
    asset = playable_asset_for(family.user, event, client="mobile") if event else None
    rendition = variants(asset).filter(pk=data["rendition_id"]).first() if asset else None
    if rendition:
        rendition.video_asset = asset
    if not rendition or not available(rendition):
        raise MobileError("not_found", 404)
    if not enabled(family, version):
        raise MobileError("disabled", 403)
    now = timezone.now()
    until = deadline(family, now)
    if until <= now:
        raise MobileError("reattest_required", 401)
    asset.event = event
    return DownloadLicense.objects.create(
        user=family.user,
        session=family,
        event_id=event.pk,
        video_asset=asset,
        rendition=rendition,
        transfer_id=data["transfer_id"],
        association_id=asset.association_id,
        media_version=asset.media_version,
        offline_valid_until=until,
        validated_visibility_version=event.visibility_version,
        snapshot_modified=max(event.modified, asset.modified),
    )


def reserve(session: DeviceSession, data: dict, version: str | None) -> tuple[DownloadLicense, bool]:
    """Run inside the response transaction so even grant failures roll back a new reservation."""
    family = lock_family(session)
    claim = lock_claim(family, data["transfer_id"], TransferClaim.State.ISSUING)
    if claim.state == "cancelled":
        raise MobileError("transfer_cancelled", 410)
    fingerprint = hashlib.sha256(f"{data['event_id']}:{data['rendition_id']}".encode()).hexdigest()
    if claim.request_hash and fingerprint != claim.request_hash:
        raise MobileError("idempotency_conflict", 409)
    row = (
        locked_licenses(family)
        .select_related("video_asset__event", "rendition__video_asset")
        .filter(transfer_id=claim.transfer_id)
        .first()
    )
    created = row is None and claim.state == "issuing"
    if created:
        row = create_license(family, data, version)
    else:
        row.session = family
        require_live(row, replay=True)
        if (row.event_id, row.rendition_id) != (data["event_id"], data["rendition_id"]):
            raise MobileError("idempotency_conflict", 409)
    claim.request_hash, claim.license, claim.state = fingerprint, row, "issued"
    claim.save()
    return row, created


def retire(row: DownloadLicense | None) -> None:
    """Acknowledge repeated or foreign removals without revealing the owner."""
    if row and not row.deleted_at:
        row.deleted_at = timezone.now()
        row.revision += 1
        DownloadLicense.objects.filter(pk=row.pk).update(deleted_at=row.deleted_at, revision=row.revision)
        transaction.on_commit(lambda: logger.info("Download deleted license=%s user=%s", row.pk, row.user_id))


@transaction.atomic
def remove(session: DeviceSession, *, license_id=None, transfer_id=None) -> None:
    """A native abort wins even when no licence has been issued yet."""
    family = lock_family(session)
    rows = locked_licenses(family)
    if transfer_id:
        claim = lock_claim(family, transfer_id, "cancelled")
        claim.state = "cancelled"
        claim.save(update_fields=["state", "updated_at"])
        retire(rows.filter(transfer_id=transfer_id).first())
    else:
        retire(rows.filter(pk=license_id).first())
