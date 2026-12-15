import secrets
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from users.errors import MobileError
from users.identity import verify_google_proof
from users.models import DeviceSession, GoogleIdentity, PushTokenTombstone, ReattestProofUse, UserDevice
from users.sessions import close_family, digest, fingerprint, load_snapshot, lock_ownership, save_snapshot, secret_hash
from users.tokens import as_time, device_id, family_error, mint_pair
from users.v1.serializers import ReattestSerializer


def locked_family(payload, secret=None):
    """Lock the installation before checking ownership of the target family."""
    try:
        device = UserDevice.objects.select_for_update().get(pk=payload["did"])
        if secret is not None and not secrets.compare_digest(secret, device.installation_secret_hash):
            raise MobileError("installation_mismatch", 409)
        family = (
            DeviceSession.objects.select_for_update(of=("self",))
            .select_related("user", "user__profile")
            .get(pk=payload["fam"], user_id=payload["uid"], device=device)
        )
    except (DeviceSession.DoesNotExist, UserDevice.DoesNotExist) as exc:
        raise MobileError("token_invalid") from exc
    family.device = device
    return family


def attest(family, data, now):  # pylint: disable=too-many-locals
    """Record an accepted proof once without rotating the refresh token."""
    serializer = ReattestSerializer(data=data)
    if not serializer.is_valid() and "id_token" in serializer.errors:
        raise MobileError("google_token_invalid", 400)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    raw = data["id_token"]
    proof = verify_google_proof(raw, now)
    if not GoogleIdentity.objects.filter(user_id=family.user_id, iss=proof["iss"], sub=proof["sub"]).exists():
        raise MobileError("wrong_subject", 403)
    device = family.device
    recovery = data.get("push_recovery")
    request_hash = fingerprint(session_id=family.pk, device_id=device.pk, push_recovery=recovery)
    proof_digest = digest(raw)
    used = ReattestProofUse.objects.filter(pk=proof_digest).first()
    if used:
        if used.session_id == family.pk and used.request_hash == request_hash:
            return
        raise MobileError("idempotency_conflict", 409)
    issued = as_time(proof["iat"])
    if recovery:
        token_hash = recovery["token_hash"]
        ownership = lock_ownership(token_hash, now)
        marker = (
            PushTokenTombstone.objects.select_for_update()
            .filter(push_token_hash=token_hash, prior_device_id=device.pk)
            .first()
        )
        if issued <= family.last_attested_at or (marker and issued <= marker.migrated_at):
            raise MobileError("token_ownership_conflict", 409)
        family.push_recovery = {
            "recovery_id": str(recovery["recovery_id"]),
            "operation_id": str(recovery["operation_id"]),
            "token_hash": token_hash,
            "proof_digest": proof_digest,
            "token_assignment_seq": ownership.assignment_seq,
            "eviction_seq": device.push_eviction_seq,
            "expected_token_generation": device.token_generation,
            "expected_registration_revision": device.registration_revision,
            "expires_at": (min(now, issued) + timedelta(minutes=15)).isoformat(),
        }
    family.last_attested_at = max(issued, family.last_attested_at)
    try:
        ReattestProofUse.objects.create(
            proof_digest=proof_digest,
            session=family,
            request_hash=request_hash,
            recovery_id=recovery["recovery_id"] if recovery else None,
            retain_until=as_time(proof["exp"]) + timedelta(seconds=30),
            created_at=now,
        )
    except IntegrityError as exc:
        raise MobileError("idempotency_conflict", 409) from exc
    family.save(update_fields=["last_attested_at", "push_recovery"])


def rotate(family, now):
    """Replace the current JTI and store one recoverable response for its predecessor."""
    family.previous_jti = family.current_jti
    family.previous_grace_until = now + timedelta(seconds=60)
    pair = mint_pair(family, now)
    family.save(
        update_fields=["previous_jti", "previous_grace_until", "current_jti", "refresh_expires_at", "last_seen_at"]
    )
    # A waiter must see the pair immediately on acquiring the lock. A rolled-back JTI is unreachable.
    save_snapshot(f"pair:{family.pk}:{family.current_jti}", pair, 61)
    return pair


@transaction.atomic
def use_refresh(payload, data, header, *, reattest=False):  # pylint: disable=too-many-return-statements
    """Return denials that must commit. Raise errors that must roll back."""
    family = locked_family(payload, secret_hash(data.get("installation_secret")))
    if device_id(header) != family.device_id:
        raise MobileError("token_invalid")
    now = timezone.now()
    error = family_error(family, now)
    if error:
        if error in ("account_inactive", "session_expired_hard"):
            close_family(family, now, error)
        elif family.refresh_expires_at <= now:
            close_family(family, now, "expired")
        return MobileError(error)
    grace = (
        payload["jti"] == family.previous_jti
        and family.previous_grace_until
        and now <= family.previous_grace_until
    )
    if payload["exp"] <= now.timestamp() and not grace and not reattest:
        return MobileError("token_invalid")
    if payload["jti"] != family.current_jti and not grace:
        close_family(family, now, "reuse")
        return MobileError("token_reused")
    if reattest:
        if payload["exp"] <= now.timestamp() and not grace:
            raise MobileError("token_invalid")
        return attest(family, data, now)
    if grace:
        return load_snapshot(f"pair:{family.pk}:{family.current_jti}", 61) or MobileError("token_invalid")
    if family.kind == "google" and now - family.last_attested_at > settings.REATTEST_INTERVAL:
        return MobileError("reattest_required")
    return rotate(family, now)


@transaction.atomic
def logout(*, payload=None, session_id=None, revoke_credential=None):
    """Revoke only the family identified by the refresh or offline credential."""
    if payload:
        family = locked_family(payload)
    else:
        did = DeviceSession.objects.filter(pk=session_id).values_list("device_id", flat=True).first()
        family = None
        if did:
            device = UserDevice.objects.select_for_update().filter(pk=did).first()
            family = (
                DeviceSession.objects.select_for_update(of=("self",))
                .select_related("user", "user__profile")
                .filter(pk=session_id, device=device)
                .first()
            )
            if family:
                family.device = device
        expected = family.revoke_credential_hash if family else "0" * 64
        if not secrets.compare_digest(digest(revoke_credential), expected) or not family:
            raise MobileError("token_invalid")
    close_family(family, timezone.now(), "logout")
