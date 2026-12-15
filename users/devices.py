import logging
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from users.errors import MobileError
from users.identity import advisory_lock
from users.models import (
    DeviceRegistrationReceipt,
    DeviceRevokeReceipt,
    DeviceSession,
    NotificationPreference,
    PushTokenTombstone,
    UserDevice,
)
from users.push.quiet import reschedule
from users.sessions import advance_ownership, clear_token, close_family, digest, fingerprint, lock_counters
from users.tokens import family_error

logger = logging.getLogger("asp_api")


def active_families(now):
    """Only the currently bound, unexpired family can receive alerts or be managed."""
    return DeviceSession.objects.filter(
        Q(expires_hard_at=None) | Q(expires_hard_at__gt=now),
        device__active_session_id=F("pk"),
        revoked_at=None,
        expired_at=None,
        refresh_expires_at__gt=now,
        user__is_active=True,
    )


def devices_for(caller):
    """Present installation metadata without credentials or delivery addresses."""
    rows = (
        active_families(timezone.now())
        .filter(user_id=caller.user_id)
        .select_related("device")
        .only(
            "id",
            "device_id",
            "created",
            "last_seen_at",
            "device__platform",
            "device__model",
            "device__app_version",
            "device__os_version",
            "device__last_seen_at",
        )
    )
    return [
        {
            "device_id": row.device_id,
            "session_id": row.pk,
            "current": row.pk == caller.pk,
            "platform": row.device.platform,
            "model": row.device.model,
            "app_version": row.device.app_version,
            "os_version": row.device.os_version,
            "last_seen_at": max(row.last_seen_at or row.created, row.device.last_seen_at),
            "session_started_at": row.created,
        }
        for row in rows.order_by("-created", "pk")
    ]


def snapshot(device):
    """Expose only metadata needed to rebase an ordinary registration."""
    return {
        "device_id": str(device.pk),
        "session_id": str(device.active_session_id),
        "token_generation": device.token_generation,
        "registration_revision": device.registration_revision,
        "push_provider": device.push_provider,
        "has_push_token": bool(device.push_token),
        "notifications_enabled": device.notifications_enabled,
        "timezone": device.timezone,
        "local_unread": device.local_unread,
        "apns_environment": device.apns_environment,
    }


def locked_devices(ids, caller):
    """Lock installations then their active families, and authenticate again after waiting."""
    devices = {dev.pk: dev for dev in UserDevice.objects.select_for_update().filter(pk__in=ids).order_by("pk")}
    active = {dev.active_session_id for dev in devices.values()} - {None}
    for family in (
        DeviceSession.objects.select_for_update(of=("self",))
        .select_related("user", "user__profile")
        .filter(pk__in=active)
        .order_by("pk")
    ):
        family.device = devices[family.device_id]
        family.device.active_session = family
    device = devices.get(caller.device_id)
    if not device or device.active_session_id != caller.pk or device.active_session.user_id != caller.user_id:
        raise MobileError("token_invalid")
    error = family_error(device.active_session, timezone.now())
    if error:
        raise MobileError(error)
    return devices


def replay(receipt, request_hash):
    """A reused operation ID cannot change its immutable request."""
    if receipt.request_hash != request_hash:
        raise MobileError("idempotency_conflict", 409)
    return receipt.response_json


def check_versions(device, data):
    """Only ordinary intents can automatically rebase a stale snapshot."""
    if (
        data["expected_token_generation"] != device.token_generation
        or data.get("expected_registration_revision", device.registration_revision) != device.registration_revision
    ):
        if data.get("recovery_id"):
            raise MobileError("token_ownership_conflict", 409)
        raise MobileError("revision_conflict", 409, **snapshot(device))


def consume_recovery(device, counter, marker, data, now):
    """Compare and consume the two independently versioned sides of a confirmation."""
    family = device.active_session
    rec = family.push_recovery
    expected = {
        "recovery_id": str(data["recovery_id"]),
        "operation_id": str(data["operation_id"]),
        "token_hash": counter.pk,
        "eviction_seq": device.push_eviction_seq,
        "expected_token_generation": device.token_generation,
        "expected_registration_revision": device.registration_revision,
    }
    if (
        not rec
        or any(rec[key] != value for key, value in expected.items())
        or now > datetime.fromisoformat(rec["expires_at"])
        or (marker and rec["eviction_seq"] < marker.eviction_seq)
    ):
        raise MobileError("token_ownership_conflict", 409)
    advance_ownership(counter, now, rec["token_assignment_seq"])
    if not DeviceSession.objects.filter(pk=family.pk, push_recovery__recovery_id=rec["recovery_id"]).update(
        push_recovery=None
    ):
        raise MobileError("token_ownership_conflict", 409)
    if marker:
        marker.delete()


def displace(prior, caller, token_hash, now):
    """Fence old intents independently of future sign-ins on the displaced installation."""
    previous = prior.active_session
    if previous.user_id != caller.user_id:
        transaction.on_commit(
            lambda: logger.info("Cross-user push migration previous=%s current=%s", previous.pk, caller.pk)
        )
    prior.push_eviction_seq += 1
    PushTokenTombstone.objects.update_or_create(
        push_token_hash=token_hash,
        prior_device_id=prior.pk,
        defaults={
            "prior_user_id": previous.user_id,
            "prior_token_generation": prior.token_generation,
            "eviction_seq": prior.push_eviction_seq,
            "migrated_at": now,
        },
    )
    prior.push_token = None
    prior.token_generation += 1
    prior.registration_revision += 1
    prior.save(update_fields=["push_token", "token_generation", "registration_revision", "push_eviction_seq"])


def assign(device, prior, data, counters, now):
    """Migrate one token, advancing each affected counter exactly once."""
    token = data["push_token"]
    key = digest(token)
    family = device.active_session
    markers = {
        row.prior_device_id: row
        for row in PushTokenTombstone.objects.select_for_update()
        .filter(push_token_hash=key, prior_device_id__in=[device.pk, prior.pk if prior else device.pk])
        .order_by("prior_device_id")
    }
    marker = markers.get(device.pk)
    if marker and not data.get("recovery_id"):
        raise MobileError("token_ownership_conflict", 409)
    if (
        prior
        and prior.active_session.user_id != family.user_id
        and not family_error(prior.active_session, now)
        and max(family.created, family.last_attested_at) < now - timedelta(minutes=15)
    ):
        raise MobileError("token_ownership_conflict", 409)
    if data.get("recovery_id"):
        consume_recovery(device, counters[key], marker, data, now)
    elif device.push_token != token:
        advance_ownership(counters[key], now)
    if prior:
        displace(prior, family, key, now)
    if device.push_token != token:
        if device.push_token:
            advance_ownership(counters[digest(device.push_token)], now)
        device.token_generation += 1
        device.push_token = token
        device.push_quarantined = False


def save_registration(device, prior, data):
    """Record the complete intent and its replay response in one transaction."""
    family = device.active_session
    lookup = {"user_id": family.user_id, "device": device, "operation_id": data["operation_id"]}
    request_hash = fingerprint(**data)
    receipt = DeviceRegistrationReceipt.objects.filter(**lookup).first()
    if receipt:
        return replay(receipt, request_hash)
    check_versions(device, data)
    if device.push_token and not data["push_provider"]:
        raise MobileError("invalid", 400)
    now = timezone.now()
    if data.get("push_token"):
        counters = lock_counters([device], now, data["push_token"])
        assign(device, prior, data, counters, now)
    changed_zone = device.timezone != data["timezone"]
    if device.apns_environment != (data["apns_environment"] or ""):
        device.push_quarantined = False
    for field in (
        "push_provider",
        "apns_environment",
        "notifications_enabled",
        "os_version",
        "app_version",
        "locale",
        "timezone",
        "local_unread",
    ):
        setattr(device, field, "" if data[field] is None else data[field])
    device.registration_revision += 1
    device.save()
    family.preview_kid = data.get("preview_kid") or ""
    family.preview_pubkey = data.get("preview_pubkey")
    family.last_seen_at = now
    family.save(update_fields=["preview_kid", "preview_pubkey", "last_seen_at"])
    if changed_zone:
        advisory_lock("prefs", family.user_id)
        prefs = NotificationPreference.objects.filter(user_id=family.user_id).first() or NotificationPreference()
        reschedule(prefs, now, session=family)
    result = snapshot(device)
    DeviceRegistrationReceipt.objects.create(**lookup, request_hash=request_hash, response_json=result)
    return result


def register(caller, data):
    """Restart ownership discovery if the previous owner cleared or rotated while we waited."""
    if data["session_id"] != caller.pk:
        raise MobileError("token_invalid")
    token = data.get("push_token")
    while True:
        with transaction.atomic():
            owners = UserDevice.objects.none()
            if token:
                advisory_lock("push", digest(token))
                owners = UserDevice.objects.filter(push_token=token).exclude(pk=caller.device_id)
            prior = owners.values_list("pk", flat=True).first()
            devices = locked_devices({caller.device_id, prior} - {None}, caller)
            if prior == owners.values_list("pk", flat=True).first():
                return save_registration(devices[caller.device_id], devices.get(prior), data)


@transaction.atomic
def withdraw(caller, data):
    """Guard withdrawal against a stale generation or a replaced sign-in."""
    device = locked_devices([caller.device_id], caller)[caller.device_id]
    check_versions(device, data)
    if device.push_token:
        clear_token(device, timezone.now())


@transaction.atomic
def revoke(caller, operation_id, expected, device_id=None):
    """Never expand a confirmed set, even if a new family now occupies the installation."""
    ids = sorted({str(value) for value in expected})
    key = {"user_id": caller.user_id, "operation_id": operation_id}
    advisory_lock("device-revoke", f"{caller.user_id}/{operation_id}")
    request_hash = fingerprint(route=device_id or "others", expected_session_ids=ids)
    receipt = DeviceRevokeReceipt.objects.filter(**key).first()
    if receipt:
        return replay(receipt, request_hash)
    targets = DeviceSession.objects.filter(pk__in=ids, user_id=caller.user_id).exclude(pk=caller.pk)
    if device_id:
        targets = targets.filter(device_id=device_id)
    devices = locked_devices({caller.device_id, *targets.values_list("device_id", flat=True)}, caller)
    now = timezone.now()
    selected = [
        d
        for d in devices.values()
        if d.active_session_id != caller.pk
        and str(d.active_session_id) in ids
        and d.active_session.user_id == caller.user_id
        and not family_error(d.active_session, now)
    ]
    lock_counters(selected, now)
    revoked = sorted(str(d.active_session_id) for d in selected)
    for device in selected:
        close_family(device.active_session, now, "remote_logout")
    response = {"revoked": revoked, "skipped": sorted(set(ids) - set(revoked))}
    DeviceRevokeReceipt.objects.create(
        **key, expected_session_ids=ids, request_hash=request_hash, response_json=response
    )
    return response
