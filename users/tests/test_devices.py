# pylint: disable=redefined-outer-name,unused-import
import pytest

from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from users.errors import MobileError
from users.models import DeviceSession, PushTokenOwnership, PushTokenTombstone, ReattestProofUse
from users.sessions import advance_ownership, digest, lock_ownership
from users.tests.engagement import DEVICES, mobile, uid
from users.tests.test_mobile import REFRESH, credentials, post, race

pytestmark = pytest.mark.django_db(transaction=True)


def ownership():
    """Compare every counter, marker and proof including timestamps."""
    return [
        list(model.objects.order_by("pk").values())
        for model in (PushTokenOwnership, PushTokenTombstone, ReattestProofUse)
    ]


def test_registration_versions_and_replay(mobile):
    """Retry after a lost response and reject out-of-order permission changes."""
    phone = mobile()
    initial = phone.intent()
    saved = phone.put(initial)
    assert saved.status_code == 200 and saved.data["has_push_token"]
    stale = phone.put(dict(initial, operation_id=uid(), notifications_enabled=False))
    assert stale.data["code"] == "revision_conflict" and stale.data["token_generation"] == 1
    settings = phone.intent(timezone="Asia/Karachi", notifications_enabled=False)
    del settings["push_token"]
    current = phone.put(settings)
    assert current.data["registration_revision"] == saved.data["registration_revision"] + 1
    assert phone.put(initial).data == saved.data
    assert phone.put(dict(initial, local_unread=4)).data["code"] == "idempotency_conflict"
    assert phone.device.timezone == "Asia/Karachi"
    assert PushTokenOwnership.objects.get().assignment_seq == 1
    url = phone.url + "push/"
    assert phone.client.delete(url, {"expected_token_generation": 0}, format="json").status_code == 409
    assert phone.client.delete(url, {"expected_token_generation": 1}, format="json").status_code == 204
    assert PushTokenOwnership.objects.get().assignment_seq == 2
    assert not phone.device.push_token and phone.family.revoked_at is None


@pytest.mark.parametrize("intervening", ["third", "return", "rebind"])
def test_proof_replay_cannot_refresh_assignment(mobile, intervening):
    """A replay after displacement or a round trip cannot capture the later assignment."""
    first, second, third = mobile(), mobile("two"), mobile("three")
    assert first.put().status_code == second.put().status_code == 200
    assert first.put().data["code"] == "token_ownership_conflict"
    body, delayed = first.confirm()
    if intervening == "rebind":
        assert post("logout/", {"refresh": second.pair["refresh"]}).status_code == 204
        second.sign_in("two")
        assert second.put().status_code == 200
    else:
        assert third.put().status_code == 200
        if intervening == "return":
            assert second.put(second.confirm()[1]).status_code == 200
    before = ownership(), first.family.push_recovery, first.family.last_attested_at
    assert post("reattest/", body, first.did).status_code == 204
    assert first.put(delayed).data["code"] == "token_ownership_conflict"
    assert before == (ownership(), first.family.push_recovery, first.family.last_attested_at)
    assert (third if intervening == "third" else second).device.push_token == "shared"
    rotated = post(REFRESH, credentials(first.login, first.pair), first.did).data
    assert post("reattest/", dict(body, refresh=rotated["refresh"]), first.did).status_code == 204
    assert post("reattest/", body, first.did).status_code == 204
    DeviceSession.objects.filter(pk=first.sid).update(previous_grace_until=timezone.now())
    assert post("reattest/", body, first.did).data["code"] == "token_reused"
    assert before == (ownership(), first.family.push_recovery, first.family.last_attested_at)


def test_recovery_replace_and_retry(mobile):
    """Reject late confirmations and allow only the newest bound operation."""
    first, second, third = mobile(), mobile(), mobile()
    first.put()
    second.put()
    first.sign_in("one")
    assert first.put().data["code"] == "token_ownership_conflict"
    older, old_intent = first.confirm()
    newer, intent = first.confirm(10)
    assert post("reattest/", older, first.did).status_code == 204
    late = dict(older, id_token="one:1:late")
    assert post("reattest/", late, first.did).data["code"] == "token_ownership_conflict"
    assert first.put(old_intent).data["code"] == "token_ownership_conflict"
    assert first.put(dict(intent, push_token="mismatch")).status_code == 409
    saved = first.put(intent)
    assert saved.status_code == 200
    assert post("reattest/", newer, first.did).status_code == 204
    assert first.family.push_recovery is None
    assert third.put().status_code == 200
    before = ownership()
    assert first.put(intent).data == saved.data and ownership() == before
    assert third.device.push_token == "shared"


def test_only_one_recovery_wins(mobile):
    """Two displaced installations contend for the same sequence."""
    first, second, third = mobile(), mobile(), mobile()
    for phone in (first, second, third):
        assert phone.put().status_code == 200
    intents = [phone.confirm()[1] for phone in (first, second)]
    results = race(lambda: first.put(intents[0]), lambda: second.put(intents[1]))
    assert sorted(r.status_code for r in results) == [200, 409]
    assert PushTokenOwnership.objects.get().assignment_seq == 4
    assert PushTokenTombstone.objects.count() == 2


def test_revoke_original_set_and_skip_replacement(mobile):
    """Never expose or revoke a replacement family, expired sign-in or the caller."""
    caller, other, replaced, lapsed = mobile(), mobile(), mobile(), mobile()
    other.put()
    assert caller.client.get(other.url).status_code == 404
    DeviceSession.objects.filter(pk=lapsed.sid).update(refresh_expires_at=timezone.now())
    listing = caller.client.get(DEVICES).json()
    assert len(listing) == 3 and sum(item["current"] for item in listing) == 1
    ids = [item["session_id"] for item in listing]
    replaced.sign_in("two")
    url = DEVICES + "revoke-others/"
    body = {"operation_id": uid(), "expected_session_ids": ids}
    result = caller.client.post(url, body, format="json")
    assert result.data["revoked"] == [other.sid]
    assert not other.device.push_token and PushTokenOwnership.objects.get().assignment_seq == 2
    other.sign_in("one")
    ids.reverse()
    assert caller.client.post(url, body, format="json").data == result.data
    assert not other.family.revoked_at and not replaced.family.revoked_at
    ids.append(other.sid)
    assert caller.client.post(url, body, format="json").data["code"] == "idempotency_conflict"
    single = {"operation_id": uid(), "expected_session_id": other.sid}
    assert caller.client.post(other.url + "revoke/", single, format="json").data["revoked"] == [other.sid]


def test_freshness_and_version_fences(mobile):
    """Stale cross-user login requires proof and a changed confirmation version cannot be rebased."""
    owner, caller = mobile(), mobile("two")
    owner.put()
    old = timezone.now() - timezone.timedelta(minutes=16)
    DeviceSession.objects.filter(pk=caller.sid).update(last_attested_at=old, created=old)
    before = ownership()
    assert caller.put().data["code"] == "token_ownership_conflict"
    assert ownership() == before
    _, delayed = caller.confirm()
    assert caller.put(caller.intent(None)).status_code == 200
    assert caller.put(delayed).data["code"] == "token_ownership_conflict"
    assert owner.device.push_token == "shared"
    _, fresh = caller.confirm(12)
    assert caller.put(fresh).status_code == 200
    assert not owner.device.push_token


def test_bad_registration_material(mobile):
    """Malformed time zones, wrong provider, invalid points and missing proof targets fail before mutation."""
    phone = mobile()
    for invalid in [
        {"timezone": "../x"},
        {"push_provider": "fcm"},
        {"preview_kid": "k"},
        {"preview_kid": "k", "preview_pubkey": "A" * 87},
        {"push_token": "bad/token"},
    ]:
        assert phone.put(phone.intent(**invalid)).status_code == 400
    assert phone.put(phone.intent(None, recovery_id=uid())).data["code"] == "token_ownership_conflict"
    assert not PushTokenOwnership.objects.exists()


def test_rollback_during_recovery(mobile, monkeypatch):
    """A failed final receipt insertion rolls back displacement, proof consumption and both marker changes."""
    first, second = mobile(), mobile()
    first.put()
    second.put()
    _, intent = first.confirm()
    before = ownership(), first.family.push_recovery

    def fail(**_kwargs):
        raise RuntimeError("simulated database failure")

    monkeypatch.setattr("users.devices.DeviceRegistrationReceipt.objects.create", fail)
    with pytest.raises(RuntimeError):
        first.put(intent)
    assert (ownership(), first.family.push_recovery) == before
    assert second.device.push_token == "shared" and first.device.push_token is None


def test_expired_confirmation(mobile):
    """The 15-minute deadline is independent of the current owner's counters."""
    first, second = mobile(), mobile()
    first.put()
    second.put()
    _, intent = first.confirm()
    saved = first.family.push_recovery
    saved["expires_at"] = (timezone.now() - timezone.timedelta(seconds=1)).isoformat()
    DeviceSession.objects.filter(pk=first.sid).update(push_recovery=saved)
    assert first.put(intent).data["code"] == "token_ownership_conflict"
    assert second.device.push_token == "shared"


def test_confirmation_and_migration_race(mobile):
    """A racing proof captures exactly the sequence on its own side of the transfer."""
    displaced, owner, third = mobile(), mobile(), mobile()
    displaced.put()
    owner.put()
    confirmation, transfer = race(displaced.confirm, third.put)
    assert transfer.status_code == 200
    captured = displaced.family.push_recovery["token_assignment_seq"]
    assert captured in (2, 3)
    result = displaced.put(confirmation[1])
    if captured == 2:
        assert result.data["code"] == "token_ownership_conflict" and third.device.push_token == "shared"
    else:
        assert result.status_code == 200 and displaced.device.push_token == "shared"


def test_recovery_proof_order(mobile, monkeypatch):
    """Authentication and Google verification failures must never consult or change the replay ledger."""
    phone = mobile()
    body, _ = phone.confirm()
    saved = phone.family.last_attested_at
    assert post("reattest/", dict(body, push_recovery=None, id_token="one:-5:older"), phone.did).status_code == 204
    assert phone.family.last_attested_at == saved
    before = ownership()

    def reject(*_args):
        raise MobileError("google_token_invalid", 400)

    monkeypatch.setattr("users.rotation.verify_google_proof", reject)
    cases = [
        (dict(body, installation_secret="wrong"), "installation_mismatch"),
        (dict(body, refresh="wrong"), "token_invalid"),
        (body, "google_token_invalid"),
    ]
    for request, code in cases:
        with CaptureQueriesContext(connection) as queries:
            result = post("reattest/", request, phone.did)
        assert result.data["code"] == code
        assert not any("users_reattestproofuse" in query["sql"] for query in queries)
    assert ownership() == before


def test_recovery_reuse_after_success(mobile):
    """A post-commit replay beyond refresh grace revokes the old family and fences its current token."""
    owner, caller = mobile(), mobile()
    caller.put()
    owner.put()
    body, intent = caller.confirm()
    assert caller.put(intent).status_code == 200
    assert post(REFRESH, credentials(caller.login, caller.pair), caller.did).status_code == 200
    DeviceSession.objects.filter(pk=caller.sid).update(previous_grace_until=timezone.now())
    assert post("reattest/", body, caller.did).data["code"] == "token_reused"
    assert caller.device.push_token is None and PushTokenOwnership.objects.get().assignment_seq == 4


def test_repeated_eviction_updates_marker(mobile):
    """A second migration writes the new sequence and timestamp and rejects pre-displacement proof."""
    first, second = mobile(), mobile()
    first.put()
    second.put()
    first.put(first.confirm()[1])
    second.put(second.confirm()[1])
    marker = PushTokenTombstone.objects.get(prior_device_id=first.did)
    assert marker.eviction_seq == first.device.push_eviction_seq == 2
    assert marker.migrated_at == PushTokenOwnership.objects.get().updated_at


def test_repeated_ownership_advances():
    """Both transitions on one locked object count, and a stale CAS consumes neither."""
    with transaction.atomic():
        now = timezone.now()
        counter = lock_ownership(digest("test"), now)
        advance_ownership(counter, now, expected=0)
        advance_ownership(counter, now)
        with pytest.raises(MobileError):
            advance_ownership(counter, now, expected=1)
        assert counter.assignment_seq == PushTokenOwnership.objects.get().assignment_seq == 2
