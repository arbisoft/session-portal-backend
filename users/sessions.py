import base64
import hashlib
import json
import logging
import re
import secrets
from datetime import timedelta

from cryptography.fernet import Fernet, InvalidToken

from django.conf import settings
from django.contrib.auth.models import update_last_login
from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from events.services.licenses import revoke_licenses
from users.errors import MobileError
from users.identity import advisory_lock, resolve_google
from users.models import DeviceSession, PushTokenOwnership, UserDevice
from users.push.revoke import enqueue_revoke
from users.tokens import as_time, family_error, mint_pair, reviewer_deadline
from users.v1.serializers import CurrentUserSerializer

logger = logging.getLogger("asp_api")


def digest(value):
    """Hash an opaque credential before storage or lookup."""
    return hashlib.sha256(value.encode()).hexdigest()


def fingerprint(**fields):
    """Canonicalize request fields for replay comparisons."""
    return digest(json.dumps(fields, sort_keys=True, separators=(",", ":"), default=str))


def secret_hash(value):
    """Require canonical base64url encoding of exactly 32 bytes."""
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{43}=?", value):
        raise MobileError("installation_mismatch", 409)
    raw = base64.urlsafe_b64decode(value[:43] + "=")
    if base64.urlsafe_b64encode(raw).decode()[:43] != value[:43]:
        raise MobileError("installation_mismatch", 409)
    return hashlib.sha256(raw).hexdigest()


def replay_cipher():
    """Refuse credential issuance when the encryption key is unavailable."""
    try:
        return Fernet(settings.MOBILE_REPLAY_KEY)
    except (ValueError, TypeError) as exc:
        raise MobileError("maintenance", 503, retry_after=60) from exc


def save_snapshot(key, data, ttl):
    """Encrypt the replay payload together with its intended cache key."""
    encrypted = replay_cipher().encrypt(json.dumps([key, data]).encode())
    cache.set(key, encrypted, ttl)


def load_snapshot(key, ttl):
    """Return only a fresh response bound to this exact request key."""
    blob = cache.get(key)
    if not blob:
        return None
    try:
        label, data = json.loads(replay_cipher().decrypt(blob, ttl=ttl))
        return data if key == label else None
    except InvalidToken:
        return None


def lock_ownership(token_hash, now):
    """Acquire the durable assignment counter for a push token."""
    return PushTokenOwnership.objects.select_for_update().get_or_create(
        push_token_hash=token_hash, defaults={"updated_at": now}
    )[0]


def lock_counters(devices, now, supplied=None):
    """Acquire all old and new token counters in hash order after locking families."""
    hashes = {digest(device.push_token) for device in devices if device.push_token}
    if supplied:
        hashes.add(digest(supplied))
    return {key: lock_ownership(key, now) for key in sorted(hashes)}


def advance_ownership(counter, now, expected=None):
    """Consume exactly one transition, optionally fenced by a re-attestation snapshot."""
    rows = PushTokenOwnership.objects.filter(pk=counter.pk)
    if expected is not None:
        rows = rows.filter(assignment_seq=expected)
    if not rows.update(assignment_seq=F("assignment_seq") + 1, updated_at=now):
        raise MobileError("token_ownership_conflict", 409)
    counter.assignment_seq += 1


def clear_token(device, now):
    """Withdraw a registration without ending the active sign-in."""
    if device.push_token:
        advance_ownership(lock_ownership(digest(device.push_token), now), now)
    device.push_token = None
    device.token_generation += 1
    device.registration_revision += 1
    device.save(update_fields=["push_token", "token_generation", "registration_revision"])


def reset_registration(device, now, *, replacement=False):
    """Clear registration state and fence stale writes from the previous session."""
    if device.push_token:
        advance_ownership(lock_ownership(digest(device.push_token), now), now)
    if device.push_token or not replacement:
        device.token_generation += 1
    device.registration_revision += 1
    device.push_token = None
    device.push_provider = device.apns_environment = ""
    device.local_unread = 0
    device.notifications_enabled = False
    device.push_quarantined = False
    device.active_session = None
    device.save()


def close_family(family, now, reason, *, replacement=False):
    """End a family without disturbing a newer registration on the same device."""
    if family.revoked_at or (family.expired_at and reason in ("expired", "replaced")):
        return
    if reason == "expired":
        family.expired_at = now
    else:
        enqueue_revoke(family)
        family.revoked_at = now
        family.revoke_reason = reason
        revoke_licenses(now, reason, session=family)
    family.preview_pubkey = None
    if reason != "reuse":
        family.push_recovery = None
    family.save(update_fields=["expired_at", "revoked_at", "revoke_reason", "preview_pubkey", "push_recovery"])
    if not replacement and family.device.active_session_id == family.id:
        reset_registration(family.device, now)
    logger.info("Session closed device=%s family=%s reason=%s", family.device_id, family.pk, reason)


def lock_for_login(metadata, secret, reviewer):
    """Lock affected installations and their families in deterministic order."""
    did = metadata["device_id"]
    ids = {did}
    if reviewer:
        advisory_lock("reviewer", reviewer.pk)
        ids.update(
            DeviceSession.objects.filter(user=reviewer, expired_at=None, revoked_at=None).values_list(
                "device_id", flat=True
            )
        )
    devices = {}
    for key in sorted(ids):
        if key == did:
            device, _ = UserDevice.objects.select_for_update().get_or_create(
                device_id=key, defaults={"installation_secret_hash": secret, "platform": metadata["platform"]}
            )
            if not secrets.compare_digest(device.installation_secret_hash, secret):
                raise MobileError("installation_mismatch", 409)
            devices[key] = device
        else:
            devices[key] = UserDevice.objects.select_for_update().get(pk=key)
    rows = list(
        DeviceSession.objects.select_for_update(of=("self",))
        .select_related("user", "user__profile")
        .filter(device_id__in=ids)
        .order_by("id")
    )
    for row in rows:
        row.device = devices[row.device_id]
    return devices[did], rows


def replay_login(device, rows, key, request_hash, now):
    """Return the original response only while the same family is active."""
    snapshot = load_snapshot(key, 120)
    if snapshot:
        if snapshot["hash"] != request_hash:
            raise MobileError("idempotency_conflict", 409)
        response = snapshot["response"]
        family = next((row for row in rows if str(row.id) == response["session_id"]), None)
        if family and not family_error(family, now):
            return response
    raise MobileError("login_superseded", 409, last_login_seq=device.last_login_seq)


@transaction.atomic
def login(data, *, claims=None, reviewer=None):  # pylint: disable=too-many-locals
    """Accept a new ordered login or replay the last committed attempt."""
    metadata = data["device"]
    secret = secret_hash(data.get("installation_secret"))
    replay_cipher()  # Validate configuration before committing a new family.
    device, rows = lock_for_login(metadata, secret, reviewer)
    now = timezone.now()
    seq, attempt = data["login_seq"], data["login_attempt_id"]
    subject = reviewer.pk if reviewer else [claims["iss"], claims["sub"]]
    request_hash = fingerprint(subject=subject, login_seq=seq, device=metadata)
    key = f"login:{device.pk}:{attempt}"
    if attempt == device.last_login_attempt_id:
        return replay_login(device, rows, key, request_hash, now)
    if seq <= device.last_login_seq:
        raise MobileError("login_superseded", 409, last_login_seq=device.last_login_seq)
    user = reviewer or resolve_google(claims)
    for row in rows:
        if row.device_id == device.pk:
            lapsed = row.refresh_expires_at <= now or (row.expires_hard_at and row.expires_hard_at <= now)
            close_family(row, now, "expired" if lapsed else "replaced", replacement=True)
    reset_registration(device, now, replacement=True)
    hard = None
    if reviewer:
        reviewer.refresh_from_db()
        end = reviewer_deadline(reviewer)
        if not end or end <= now:
            raise MobileError("reviewer_only", 403)
        hard = min(end, now + timedelta(days=14))
        live = [r for r in rows if r.user_id == user.pk and not family_error(r, now)]
        if len(live) >= 5:
            close_family(min(live, key=lambda r: (r.created, r.pk)), now, "reviewer_cap")
    capability = secrets.token_urlsafe(32)
    family = DeviceSession(
        device=device,
        user=user,
        kind="reviewer" if reviewer else "google",
        expires_hard_at=hard,
        last_attested_at=now if reviewer else as_time(claims["iat"]),
        revoke_credential_hash=digest(capability),
    )
    pair = mint_pair(family, now)
    family.save(force_insert=True)
    update_last_login(None, user)
    for field, value in metadata.items():
        setattr(device, field, value)
    device.active_session = family
    device.last_login_seq, device.last_login_attempt_id = seq, attempt
    device.save()
    profile = dict(
        CurrentUserSerializer(user).data, role="reviewer" if reviewer else "staff" if user.is_staff else "user"
    )
    response = {
        **pair,
        "user": profile,
        "session_id": str(family.id),
        "revoke_credential": capability,
        "device": {
            "device_id": str(device.pk),
            "token_generation": device.token_generation,
            "registration_revision": device.registration_revision,
        },
    }
    transaction.on_commit(lambda: save_snapshot(key, {"response": response, "hash": request_hash}, 120))
    logger.info("Session opened device=%s family=%s user=%s", device.pk, family.pk, user.pk)
    return response


def handle_deactivation(instance, raw, **kwargs):
    """Release the auth row before taking installation locks in the normal login order."""
    if not raw and not instance.is_active:
        transaction.on_commit(lambda: revoke_user_sessions(instance.pk))


@transaction.atomic
def revoke_user_sessions(user_id):
    """Invalidate credentials and offline rights across all installations of an inactive account."""
    sessions = DeviceSession.objects.filter(user_id=user_id, revoked_at=None)
    devices = UserDevice.objects.select_for_update().filter(pk__in=sessions.values("device_id")).order_by("pk")
    locked = {device.pk: device for device in devices}
    now = timezone.now()
    families = list(sessions.select_for_update().filter(device_id__in=locked).order_by("pk"))
    lock_counters(locked.values(), now)
    for family in families:
        family.device = locked[family.device_id]
        close_family(family, now, "account_inactive")
    revoke_licenses(now, "account_inactive", user_id=user_id)
