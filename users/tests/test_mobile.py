# pylint: disable=redefined-outer-name
import secrets
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace

import pytest
from rest_framework.test import APIClient

from django.contrib.auth.models import Group
from django.core.cache import cache
from django.db import connections
from django.utils import timezone

from events.models import DownloadLicense
from users.errors import MobileError
from users.factories import UserFactory
from users.identity import ISSUER
from users.models import (
    REVIEWERS,
    DeviceSession,
    GoogleIdentity,
    PushTokenOwnership,
    ReattestProofUse,
    User,
    UserDevice,
    UserProfile,
)
from users.tasks import expire_stale_sessions
from users.tokens import MobileRefreshToken, reviewer_deadline

pytestmark = pytest.mark.django_db(transaction=True)
BASE = "/api/v1/users/"
LOGIN = "login/google-id-token/"
REFRESH = "token/refresh/"
REVIEW = "login/email/mobile/"


def race(*calls):
    """Release simultaneous requests on separate database connections."""
    barrier = Barrier(len(calls))

    def worker(call):
        try:
            barrier.wait(timeout=10)
            return call()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(worker, calls))


def proof(token, now):
    """Supply deterministic claims for transaction tests that do not exercise cryptography."""
    stamp = int(now.timestamp())
    name = token.split(":")[0]
    return {
        "sub": name,
        "iss": ISSUER,
        "iat": stamp - (60 if ":" not in token else 0),
        "exp": stamp + 600,
        "email": name + "@arbisoft.com",
        "picture": "https://example.org/avatar",
    }


@pytest.fixture(autouse=True)
def setup(settings, monkeypatch):
    """Isolate throttle keys and replace external proof verification."""
    cache.clear()
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    monkeypatch.setattr("users.v1.mobile.verify_google_proof", proof)
    monkeypatch.setattr("users.rotation.verify_google_proof", proof)


def attempt(**values):
    """Build a fresh installation and login attempt unless explicitly overridden."""
    return {
        **{
            "installation_secret": secrets.token_urlsafe(32),
            "login_seq": 1,
            "login_attempt_id": str(uuid.uuid4()),
            "id_token": "one",
            "device": {"device_id": str(uuid.uuid4()), "platform": "ios"},
        },
        **values,
    }


def post(route, data, device=None):
    """Send a body credential without bearer authentication."""
    return APIClient().post(BASE + route, data, format="json", HTTP_X_DEVICE_ID=device or "")


def access(pair, did):
    """Request the profile using the supplied access token and device binding."""
    return APIClient().get(BASE + "me/", HTTP_X_DEVICE_ID=did, HTTP_AUTHORIZATION="Bearer " + pair["access"])


@pytest.fixture
def session():
    """Sign in and return the original attempt, response and installation ID."""
    data = attempt()
    result = post(LOGIN, data)
    assert result.status_code == 200, result.data
    return data, result.data, data["device"]["device_id"]


def credentials(data, pair):
    """Pair a refresh token with its installation secret."""
    return {"refresh": pair["refresh"], "installation_secret": data["installation_secret"]}


def test_login_order_replay_and_replacement(session):
    """Verify that only the winning login can recover its credentials."""
    data, pair, did = session
    assert DeviceSession.objects.get().user.last_login
    assert post(LOGIN, data).data == pair
    assert post(LOGIN, {**data, "id_token": "two"}).data["code"] == "idempotency_conflict"
    assert post(LOGIN, {**data, "login_attempt_id": str(uuid.uuid4())}).data["last_login_seq"] == 1
    assert access(pair, did).data["avatar"] == proof("one", timezone.now())["picture"]
    assert access(pair, str(uuid.uuid4())).status_code == 401
    newer = attempt(
        device=data["device"], installation_secret=data["installation_secret"], login_seq=2, id_token="two"
    )
    assert post(LOGIN, newer).status_code == 200
    assert access(pair, did).data["code"] == "session_replaced"
    assert post(REFRESH, credentials(data, pair), did).data["code"] == "session_replaced"
    assert post(LOGIN, data).data["code"] == "login_superseded"
    assert DeviceSession.objects.filter(revoked_at=None).count() == 1


@pytest.mark.parametrize("secret", [None, "malformed", secrets.token_urlsafe(32)])
def test_impersonation(session, secret):
    """A second subject with the device UUID alone cannot displace the original owner."""
    data, pair, did = session
    UserDevice.objects.update(push_token="held")
    for route, body in [
        (LOGIN, {**data, "login_seq": 99, "id_token": "two"}),
        (LOGIN, data),
        (REFRESH, credentials(data, pair)),
        ("reattest/", dict(credentials(data, pair), id_token="two")),
    ]:
        result = post(route, {**body, "installation_secret": secret}, did)
        assert result.data["code"] == "installation_mismatch"
        assert "last_login_seq" not in result.data
    assert UserDevice.objects.get().push_token == "held"
    assert access(pair, did).status_code == 200
    assert not GoogleIdentity.objects.filter(sub="two").exists()
    assert post(LOGIN, attempt(id_token="two")).status_code == 200


@pytest.mark.parametrize("same", [True, False])
def test_first_login_race(same):
    """Serialize first registration before admitting a competing attempt."""
    first = attempt()
    other = attempt(device=first["device"], login_seq=2, id_token="two")
    if same:
        other["installation_secret"] = first["installation_secret"]
    results = race(lambda: post(LOGIN, first), lambda: post(LOGIN, other))
    assert DeviceSession.objects.filter(revoked_at=None).count() == 1
    if same:
        assert results[1].status_code == 200
        assert UserDevice.objects.get().last_login_seq == 2
    else:
        assert sorted(r.status_code for r in results) == [200, 409]
        assert next(r for r in results if r.status_code == 409).data["code"] == "installation_mismatch"


def test_lapsed_relogin(session):
    """Close expired rows before inserting a replacement."""
    data, _, _ = session
    DeviceSession.objects.update(refresh_expires_at=timezone.now())
    assert post(LOGIN, {**data, "login_seq": 2, "login_attempt_id": str(uuid.uuid4())}).status_code == 200
    assert DeviceSession.objects.filter(expired_at__isnull=False, revoked_at=None).count() == 1


def test_concurrent_rotation_and_grace(session):
    """Return one pair under contention and revoke reuse beyond grace."""
    data, pair, did = session

    def refresh():
        return post(REFRESH, credentials(data, pair), did)

    first, second = race(refresh, refresh)
    assert first.status_code == 200, first.data
    assert first.data == second.data and first.data["refresh"] != pair["refresh"]
    DeviceSession.objects.update(last_attested_at=timezone.now() - timedelta(days=8))
    assert refresh().data == first.data
    assert post(REFRESH, credentials(data, first.data), did).data["code"] == "reattest_required"
    DeviceSession.objects.update(previous_grace_until=timezone.now())
    assert refresh().data["code"] == "token_reused"
    assert DeviceSession.objects.get().revoke_reason == "reuse"
    assert access(pair, did).data["code"] == "token_revoked"


def test_stale_expired_refresh_preserves_live_family(session):
    """An expired predecessor must leave the current family and its push token alone."""
    data, pair, did = session
    old = MobileRefreshToken(pair["refresh"])
    new = post(REFRESH, credentials(data, pair), did)
    old["exp"] = int(timezone.now().timestamp()) - 1
    stale = dict(credentials(data, pair), refresh=str(old))
    assert post(REFRESH, stale, did).data == new.data
    UserDevice.objects.update(push_token="held")
    DeviceSession.objects.update(previous_grace_until=timezone.now())
    assert post(REFRESH, stale, did).data["code"] == "token_invalid"
    assert UserDevice.objects.get().push_token == "held"
    assert post(REFRESH, credentials(data, new.data), did).status_code == 200


def test_reattest_replay_rotation(session):
    """Match proof replay by family and recovery fields across token rotation."""
    data, pair, did = session
    body = dict(
        credentials(data, pair),
        id_token="one:fresh",
        push_recovery={
            "operation_id": str(uuid.uuid4()),
            "recovery_id": str(uuid.uuid4()),
            "token_hash": "a" * 64,
        },
    )

    def confirm(values):
        return post("reattest/", values, did)

    assert confirm(dict(body, id_token="two")).data["code"] == "wrong_subject"
    assert confirm(body).status_code == 204
    saved = DeviceSession.objects.get().push_recovery
    PushTokenOwnership.objects.update(assignment_seq=42)
    new = post(REFRESH, credentials(data, pair), did).data
    assert confirm(body).status_code == 204
    assert confirm(dict(body, refresh=new["refresh"])).status_code == 204
    assert confirm(dict(body, push_recovery=None)).data["code"] == "idempotency_conflict"
    assert ReattestProofUse.objects.count() == 1
    assert DeviceSession.objects.get().push_recovery == saved
    DeviceSession.objects.update(previous_grace_until=timezone.now())
    assert confirm(body).data["code"] == "token_reused"
    assert DeviceSession.objects.get().revoke_reason == "reuse"


def test_offline_logout(session):
    """Deferred sign-out cannot invalidate the next family."""
    data, pair, did = session
    body = {key: pair[key] for key in ("session_id", "revoke_credential")}
    assert post("logout/revoke/", dict(body, revoke_credential="bad")).status_code == 401
    assert post("logout/revoke/", body).status_code == 204
    assert post(LOGIN, data).data["code"] == "login_superseded"
    new = post(LOGIN, {**data, "login_seq": 2, "login_attempt_id": str(uuid.uuid4())}).data
    UserDevice.objects.update(push_token="held")
    assert post("logout/revoke/", body).status_code == 204
    assert UserDevice.objects.get().push_token == "held"
    assert access(new, did).status_code == 200
    assert post("logout/", {"refresh": new["refresh"]}).status_code == 204
    assert PushTokenOwnership.objects.get().assignment_seq == 1


@pytest.fixture
def reviewer(settings):
    """Provision a synthetic account on the isolated origin."""

    settings.REVIEW_ENVIRONMENT = True
    settings.VPN_CIDRS = ["127.0.0.0/8"]
    user = User.objects.create_user("review", email="review@example.com", password="example")
    user.groups.add(Group.objects.create(name=REVIEWERS))
    UserProfile.objects.create(user=user, reviewer_expires_at=timezone.now() + timedelta(days=2))
    return user


def test_reviewer_deadline_per_user(reviewer, django_assert_num_queries):
    """One request can check multiple users and cache both deadlines and denials."""
    request = SimpleNamespace()
    other = UserFactory()
    deadline = reviewer.profile.reviewer_expires_at
    assert reviewer_deadline(reviewer, request=request) == deadline
    assert reviewer_deadline(other, request=request) is None
    with django_assert_num_queries(0):
        assert reviewer_deadline(reviewer, request=request) == deadline
        assert reviewer_deadline(other, request=request) is None


def test_reviewer_cap_and_expiry(reviewer):
    """Concurrent sign-ins evict the oldest reviewer and honor the account deadline."""

    def sign_in(address="127.0.0.1"):
        return APIClient().post(
            BASE + REVIEW,
            attempt(email=reviewer.email, password="example"),
            format="json",
            REMOTE_ADDR=address,
        )

    assert post(LOGIN, attempt()).status_code == 404
    for _ in range(4):
        assert sign_in().status_code == 200
    first, second = race(sign_in, lambda: sign_in("172.20.0.1"))
    assert first.status_code == second.status_code == 200
    assert DeviceSession.objects.filter(revoked_at=None).count() == 5
    assert DeviceSession.objects.earliest("created").revoke_reason == "reviewer_cap"
    assert DeviceSession.objects.latest("created").expires_hard_at == reviewer.profile.reviewer_expires_at
    UserProfile.objects.update(reviewer_expires_at=timezone.now())
    result = post(
        REFRESH,
        {"refresh": first.data["refresh"], "installation_secret": "bad"},
        first.data["device"]["device_id"],
    )
    assert result.data["code"] == "installation_mismatch"
    assert access(first.data, first.data["device"]["device_id"]).data["code"] == "session_expired_hard"


def test_prefix_lock(reviewer):
    """Lock failed attempts by network prefix without blocking a different reviewer location."""
    for _ in range(5):
        response = post(REVIEW, attempt(email=reviewer.email, password="wrong"))
    assert response.data["code"] == "reviewer_locked"
    assert response.data["retry_after"] == 900
    assert (
        APIClient()
        .post(
            BASE + REVIEW,
            attempt(email=reviewer.email, password="example"),
            format="json",
            REMOTE_ADDR="172.20.0.1",
        )
        .status_code
        == 200
    )


def test_review_license_limit_and_revocation(reviewer):
    """Serialize the final licence slot and release rights on denial."""

    data = attempt(email=reviewer.email, password="example")
    pair = post(REVIEW, data).data
    family = DeviceSession.objects.get()

    def create():
        try:
            row = DownloadLicense.objects.create(
                session=family,
                user=reviewer,
                event_id=1,
                association_id=uuid.uuid4(),
                media_version=1,
                validated_visibility_version=1,
                transfer_id=uuid.uuid4(),
                offline_valid_until=timezone.now() + timedelta(days=30),
            )
            assert row.offline_valid_until <= family.expires_hard_at
            return "ok"
        except MobileError as error:
            return error.get_codes()

    for _ in range(19):
        assert create() == "ok"
    assert sorted(race(create, create)) == ["ok", "reviewer_cap_reached"]
    assert post("logout/", {"refresh": pair["refresh"]}).status_code == 204
    assert DownloadLicense.objects.filter(revision=2, revoke_reason="logout").count() == 20


def test_refresh_denials(session):
    """Hard expiry takes precedence over ordinary expiry."""
    data, pair, did = session
    DeviceSession.objects.update(refresh_expires_at=timezone.now(), expires_hard_at=timezone.now())
    response = post(REFRESH, credentials(data, pair), did)
    assert response.data["code"] == "session_expired_hard"
    assert DeviceSession.objects.get().revoked_at


def test_stale_device_cleanup(session):
    """A stale session cannot retain a live registration after cleanup."""

    data, pair, did = session
    DeviceSession.objects.update(refresh_expires_at=timezone.now())
    UserDevice.objects.update(push_token="held")
    assert access(pair, did).data["code"] == "token_invalid"
    expire_stale_sessions()
    assert post(REFRESH, credentials(data, pair), did).data["code"] == "token_invalid"
    assert DeviceSession.objects.get().expired_at and not DeviceSession.objects.get().revoked_at
    assert PushTokenOwnership.objects.get().assignment_seq == 1


def test_reattest_proof_race():
    """Only one recovery request may consume a signed proof under contention."""

    def prepare():
        data = attempt()
        pair = post(LOGIN, data).data
        return lambda: post(
            "reattest/", dict(credentials(data, pair), id_token="one:same"), data["device"]["device_id"]
        )

    results = race(prepare(), prepare())
    assert sorted(r.status_code for r in results) == [204, 409]
    assert ReattestProofUse.objects.count() == 1


def test_reject_wrong_issuer_and_mixed_credentials(session):
    """Reject cross-origin and mixed claims without consuming a valid family."""
    data, pair, did = session
    token = MobileRefreshToken(pair["refresh"])
    token["iss"] = "https://foreign.example"
    assert post(REFRESH, dict(credentials(data, pair), refresh=str(token)), did).data["code"] == "token_invalid"
    assert access({"access": str(token.access_token)}, did).data["code"] == "token_invalid"
    mixed = MobileRefreshToken(pair["refresh"]).access_token
    mixed["user_id"] = mixed["uid"]
    assert access({"access": str(mixed)}, did).data["code"] == "token_invalid"
    assert post(REFRESH, credentials(data, pair), did).status_code == 200


def test_deactivation_releases_registration_and_revokes_families(session):
    """Reactivation must not restore old credentials."""
    _, pair, did = session
    post(LOGIN, attempt())
    UserDevice.objects.filter(pk=did).update(push_token="token")
    user = User.objects.get()
    user.is_active = False
    user.save()
    assert DeviceSession.objects.filter(revoke_reason="account_inactive").count() == 2
    assert not UserDevice.objects.exclude(active_session=None).exists()
    assert PushTokenOwnership.objects.get().assignment_seq == 1
    user.is_active = True
    user.save()
    assert access(pair, did).data["code"] == "token_revoked"


def test_login_requires_replay_configuration(settings):
    """Missing encryption configuration cannot leave a committed login."""
    settings.MOBILE_REPLAY_KEY = None
    response = post(LOGIN, attempt())
    assert response.status_code == 503 and response["Retry-After"] == "60"
    assert not UserDevice.objects.exists()


def test_review_rejects_registration_material(reviewer):
    """Never accept remote notification credentials on the review origin."""
    data = attempt(email=reviewer.email, password="example")
    data["device"]["push_token"] = "device"
    assert post(REVIEW, data).status_code == 400
    assert not UserDevice.objects.exists()


def test_reattest_rejects_stale_credential_before_missing_proof(session):
    """Only a valid refresh reaches Google proof validation."""
    data, pair, did = session
    original = credentials(data, pair)
    assert post("reattest/", {"refresh": pair["refresh"]}, did).data["code"] == "installation_mismatch"
    assert post("reattest/", original, did).data["code"] == "google_token_invalid"
    assert post(REFRESH, original, did).status_code == 200
    DeviceSession.objects.update(previous_grace_until=timezone.now())
    assert post("reattest/", original, did).data["code"] == "token_reused"
    assert DeviceSession.objects.get().revoke_reason == "reuse"


@pytest.mark.parametrize("disabled", ["view", "rate"])
def test_refresh_without_throttle(session, monkeypatch, disabled):
    """Proof validation and rotation work independently of the rate limiter."""
    data, pair, did = session
    if disabled == "view":
        monkeypatch.setattr("users.v1.mobile.Refresh.throttle_classes", [])
    else:
        monkeypatch.setattr("users.throttles.RefreshThrottle.THROTTLE_RATES", {})
    body = credentials(data, pair)
    assert post("reattest/", dict(body, id_token="one:fresh"), did).status_code == 204
    assert post(REFRESH, dict(body, refresh="invalid"), did).status_code == 401
    assert post(REFRESH, body, did).status_code == 200


def test_device_uuid_header(session):
    """Both bearer and body credential endpoints compare UUID values."""
    data, pair, did = session
    assert access(pair, "broken").status_code == 401
    assert post(REFRESH, credentials(data, pair), "broken").status_code == 401
    assert access(pair, did.upper()).status_code == 200
    assert post(REFRESH, credentials(data, pair), did.upper()).status_code == 200


def test_offline_logout_unknown_id(session):
    """A missing family and an incorrect capability yield identical denials."""
    _, pair, did = session
    invalid = {"session_id": pair["session_id"], "revoke_credential": "bad"}
    known = post("logout/revoke/", invalid)
    missing = post("logout/revoke/", dict(invalid, session_id=str(uuid.uuid4())))
    assert missing.status_code == known.status_code == 401
    assert missing.data == known.data
    assert access(pair, did).status_code == 200


def test_offline_logout_vpn_and_proxy(settings):
    """A trusted proxy's malformed address falls back to its peer, and VPN callers share no quota."""
    settings.TRUSTED_PROXY_IPS = ["127.0.0.1"]
    settings.VPN_CIDRS = ["10.0.0.0/8"]
    client = APIClient()
    body = {"session_id": str(uuid.uuid4()), "revoke_credential": "bad"}
    for address, expected in [("10.1.1.1", 401), ("not an IP", 429)]:
        for _ in range(11):
            response = client.post(BASE + "logout/revoke/", body, format="json", HTTP_X_REAL_IP=address)
        assert response.status_code == expected
