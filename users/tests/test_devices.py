# pylint: disable=redefined-outer-name,unused-import
import pytest

from django.utils import timezone

from users.models import DeviceSession, PushTokenOwnership, PushTokenTombstone, ReattestProofUse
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
def test_replayed_proof_never_refences(mobile, intervening):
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
