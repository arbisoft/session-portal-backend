# pylint: disable=redefined-outer-name,unused-import
import base64
import json
from datetime import UTC, datetime, time, timedelta
from threading import Barrier
from time import monotonic
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from firebase_admin import exceptions, messaging

from django.contrib.auth.models import Group
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from events.factories import TagFactory, UserFactory, VideoAssetFactory
from events.models import PublicationCandidate
from events.services.eligibility import change_asset
from events.v1.serializers import EventCreateSerializer
from users.models import (
    REVIEWERS,
    DeviceSession,
    FollowState,
    MobileAppConfig,
    Notification,
    NotificationDispatch,
    NotificationPreference,
    PushDelivery,
    PushTokenOwnership,
    UserDevice,
    UserProfile,
)
from users.push import delivery, preview, providers, publication, revoke
from users.push.quiet import quiet_end
from users.sessions import digest
from users.tests.engagement import mobile, publish, uid
from users.tests.test_mobile import post, race

pytestmark = pytest.mark.django_db


class FakeProvider:
    """Record outgoing messages while running the real dispatch and settlement paths."""

    def __init__(self, outcome="accepted"):
        self.outcome = outcome
        self.messages = []

    def send(self, message):
        """Return a deterministic provider outcome."""
        self.messages.append(message)
        return self.outcome, ""

    def send_fcm(self, messages):
        """Capture each FCM message in request order."""
        return [self.send(message) for message in messages]

    def drain(self):
        """Process all currently due work."""
        delivery.send_due(self)


@pytest.fixture(autouse=True)
def isolated(settings, monkeypatch):
    """Never contact live push services from a test."""
    settings.PUSH_DELIVERY_ENABLED = True
    settings.ORIGIN_ID = "staff-staging"
    fake = FakeProvider()
    monkeypatch.setattr(providers, "transport", lambda: fake)
    monkeypatch.setattr(revoke, "transport", lambda: fake)
    return fake


def fan_out():
    """Advance settled publication markers and resume any unfinished dispatches."""
    PublicationCandidate.objects.update(created_at=timezone.now() - timedelta(minutes=3))
    publication.fan_out()


@pytest.fixture
def registered(mobile):
    """Create one active owner and a settled pending delivery."""
    phone = mobile()
    assert phone.put().status_code == 200
    publish()
    fan_out()
    assert PushDelivery.objects.count() == 1
    return phone


@pytest.mark.django_db(transaction=True)
def test_real_publication_path(mobile, monkeypatch):
    """Freeze the serializer's initial taxonomy and resume interrupted one-row batches."""
    phone, tag = mobile(), TagFactory()
    user = phone.family.user
    phone.put()
    NotificationPreference.objects.create(user=user, new_sessions=False)
    FollowState.objects.create(user=user, target_type="tag", target_id=tag.pk, following=True)
    UserFactory()
    UserFactory(is_active=False)
    asset = VideoAssetFactory(event=None, video_file="talk.mp4")
    change_asset(asset.pk, playable_on_mobile=True)
    serializer = EventCreateSerializer(
        data={
            "title": "Frozen",
            "description": "Initial",
            "event_time": timezone.now().isoformat(),
            "tags": [tag.pk],
            "video_asset_id": asset.pk,
        },
        context={"request": SimpleNamespace(user=user)},
    )
    serializer.is_valid(raise_exception=True)
    event = serializer.save()
    event.tags.clear()
    publication.fan_out()
    assert not NotificationDispatch.objects.exists()
    candidate = PublicationCandidate.objects.get()
    assert candidate.targets["tag"] == [tag.pk]
    publication.start_dispatch(candidate.pk)
    dispatch = NotificationDispatch.objects.get()
    monkeypatch.setattr(publication, "BATCH_SIZE", 1)
    assert publication.resume(dispatch.pk)
    assert Notification.objects.count() == 1
    race(publication.fan_out, publication.fan_out)
    event.status = "ARCHIVED"
    event.save()
    event.status = "PUBLISHED"
    event.save()
    fan_out()
    assert NotificationDispatch.objects.get().state == "deliveries_done"
    assert Notification.objects.count() == 2 and PushDelivery.objects.count() == 1
    assert Notification.objects.filter(user=user).count() == 1
    FollowState.objects.update(following=False)
    FakeProvider().drain()
    assert PushDelivery.objects.get().state == "skipped"


def test_rollback_repair_review(settings):
    """Roll back eligibility with its source and recover missing work without cross-environment delivery."""
    with transaction.atomic():
        publish()
        transaction.set_rollback(True)
    assert not PublicationCandidate.objects.exists()
    settings.REVIEW_ENVIRONMENT = True
    settings.ORIGIN_ID = "review"
    user = UserFactory()
    user.groups.add(Group.objects.create(name=REVIEWERS))
    UserProfile.objects.create(user=user, reviewer_expires_at=timezone.now() + timedelta(days=1))
    publish(review_only=True)
    publish(review_only=True, publication_suppressed=True)
    PublicationCandidate.objects.all().delete()
    publication.repair_publications()
    assert PublicationCandidate.objects.count() == 1
    fan_out()
    assert Notification.objects.get().user == user
    assert not PushDelivery.objects.exists()


def test_claim_crash_and_stale_result(registered, isolated):
    """Provider acceptance followed by a crash can duplicate transport but never the inbox."""
    outgoing = delivery.run_locked(delivery.claim_due(), delivery.prepare_batch)
    message = outgoing[0][1]
    isolated.send(message)
    assert not delivery.claim_due()
    PushDelivery.objects.update(lease_until=timezone.now())
    isolated.drain()
    delivery.settle_batch(outgoing, [("invalid_token", "old")])
    assert len(isolated.messages) == 2
    assert isolated.messages[0].data == isolated.messages[1].data
    assert registered.device.push_token and PushDelivery.objects.get().state == "accepted"


def test_rotation_during_send(registered):
    """A stale invalid-token response cannot prune the rotated address."""
    outgoing = delivery.run_locked(delivery.claim_due(), delivery.prepare_batch)
    registered.put(registered.intent("rotated"))
    delivery.settle_batch(outgoing, [("invalid_token", "old")])
    assert registered.device.push_token == "rotated" and PushDelivery.objects.get().state == "pending"
    PushDelivery.objects.update(next_attempt_at=timezone.now())
    fake = FakeProvider("invalid_token")
    fake.drain()
    assert fake.messages[0].token == "rotated"
    assert registered.device.push_token is None and PushDelivery.objects.get().state == "invalid_token"
    assert PushTokenOwnership.objects.get(pk=digest("rotated")).assignment_seq == 2


@pytest.mark.parametrize("block", ["expiry", "archive", "logout", "permission", "preferences", "replacement"])
def test_retry_rechecks(block, registered):
    """A retry cannot bypass visibility, permission, preference or family barriers."""
    fake = FakeProvider("retry")
    fake.drain()
    row = PushDelivery.objects.get()
    assert row.attempts == 1 and row.next_attempt_at > timezone.now()
    if block == "expiry":
        DeviceSession.objects.update(refresh_expires_at=timezone.now())
    elif block == "archive":
        event = row.notification.event
        event.status = "ARCHIVED"
        event.save()
    elif block == "logout":
        post("logout/", {"refresh": registered.pair["refresh"]})
    elif block == "permission":
        registered.put(registered.intent(notifications_enabled=False))
    elif block == "preferences":
        NotificationPreference.objects.create(user=registered.family.user, new_sessions=False)
    else:
        registered.sign_in("two")
        registered.put()
    PushDelivery.objects.update(next_attempt_at=timezone.now())
    fake.drain()
    assert len(fake.messages) == 1 and PushDelivery.objects.get().state == "skipped"


def test_attempt_cap(registered):
    """Limit ambiguous outcomes even after repeated worker deaths."""
    for _ in range(6):
        delivery.claim_due()
        PushDelivery.objects.update(lease_until=timezone.now())
    row = PushDelivery.objects.get()
    assert row.attempts == 5 and row.state == "failed" and registered.device.push_token


def decode(value):
    """Decode the native unpadded URL-safe representation."""
    return base64.urlsafe_b64decode(value + "==")


def decrypt(key, envelope, aad):
    """Independently reproduce the native key derivation and authenticated decoding."""
    peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), decode(envelope["epk"]))
    shared = key.exchange(ec.ECDH(), peer)
    secret = HKDF(hashes.SHA256(), 32, bytes(32), b"sp-push-v1|" + aad).derive(shared)
    return json.loads(AESGCM(secret).decrypt(decode(envelope["iv"]), decode(envelope["ct"]), aad))


def key_fields(key):
    """Build a canonical SEC1 registration."""
    raw = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return {"preview_kid": "k1", "preview_pubkey": preview.encode(raw)}


@pytest.mark.parametrize("platform", ["ios", "android"])
def test_confidential_wire(mobile, platform, isolated):
    """Check exact alert keys, authenticated preview bytes and non-disclosure on both transports."""
    phone = mobile(platform=platform)
    key = ec.generate_private_key(ec.SECP256R1())
    assert phone.put(phone.intent(**key_fields(key))).status_code == 200
    NotificationPreference.objects.create(user=phone.family.user, show_previews=True)
    event = publish(title="Private strategy review")
    fan_out()
    isolated.drain()
    message = isolated.messages[0]
    assert set(message.data) == set(providers.ROUTE) | {"pv"}
    if platform == "ios":
        headers, payload = providers.apns_payload(message)
        assert headers["apns-priority"] == "10" and headers["apns-push-type"] == "alert"
        assert set(payload) == set(message.data) | {"aps"}
        assert set(payload["aps"]) == {"alert", "sound", "mutable-content", "thread-id"}
        assert payload["aps"]["mutable-content"] == 1
    else:
        fcm = providers.fcm_message(message)
        assert fcm.android.notification is None and fcm.notification is None
        payload = fcm.data
        assert set(payload) == set(message.data) | {"channel_id", "tag", "fallback_title", "fallback_body"}
        assert all(isinstance(v, str) for v in payload.values())
    assert event.title not in json.dumps(payload) and event.slug not in json.dumps(payload)
    aad = f"1|staff-staging|{phone.sid}|{message.data['notification_id']}|{event.pk}|new_session".encode()
    envelope = message.data["pv"]
    assert set(envelope) == {"kid", "epk", "iv", "ct"}
    assert decrypt(key, envelope, aad) == {"title": event.title, "body": "New session available", "badge": 3}
    with pytest.raises(InvalidTag):
        decrypt(key, envelope, aad + b"|")
    with pytest.raises(InvalidTag):
        decrypt(ec.generate_private_key(ec.SECP256R1()), envelope, aad)


def test_preview_policy(registered, isolated):
    """Off or locked means generic, and restoring only the key is sufficient."""
    key = key_fields(ec.generate_private_key(ec.SECP256R1()))
    registered.put(registered.intent(**key))
    isolated.drain()
    assert "pv" not in isolated.messages[-1].data
    NotificationPreference.objects.create(user=registered.family.user, show_previews=True)
    config = MobileAppConfig(platform="ios")
    for locked, fields, expected in ((False, {}, False), (True, key, False), (False, key, True)):
        config.flags["app_lock_required"] = locked
        config.save()
        registered.put(registered.intent(**fields))
        publish()
        fan_out()
        isolated.drain()
        assert ("pv" in isolated.messages[-1].data) == expected


@pytest.mark.django_db(transaction=True)
def test_revoke_after_commit(registered, isolated, settings, monkeypatch):
    """A background revoke uses only the previous family ID and never creates a durable delivery."""
    settings.ORIGIN_ID = "staff-prod"
    monkeypatch.setattr(revoke.send_revoke, "apply_async", lambda args, **kw: revoke.send_revoke(*args))
    post("logout/", {"refresh": registered.pair["refresh"]})
    message = isolated.messages[0]
    expected = {"v": "1", "origin_id": "staff-prod", "type": "revoke", "session_id": registered.sid}
    assert message.token == "shared" and not registered.device.push_token
    assert providers.fcm_message(message).data == expected
    headers, payload = providers.apns_payload(message)
    assert headers["apns-push-type"] == "background" and headers["apns-priority"] == "5"
    assert payload == {"aps": {"content-available": 1}, **expected}
    assert PushDelivery.objects.count() == 1


def test_provider_classification():
    """Only confirmed unregistration may clear a token."""
    for status, reason, outcome in (
        (410, "Unregistered", "invalid_token"),
        (400, "BadDeviceToken", "failed"),
        (410, "DeviceTokenNotForTopic", "failed"),
        (429, "", "retry"),
        (503, "", "retry"),
        (200, "", "accepted"),
    ):
        assert providers.apns_outcome(httpx.Response(status, json={"reason": reason}))[0] == outcome
    assert providers.fcm_outcome(messaging.UnregisteredError("test"))[0] == "invalid_token"
    assert providers.fcm_outcome(exceptions.InvalidArgumentError("test"))[0] == "failed"
    for cls in (exceptions.UnavailableError, exceptions.InternalError, messaging.QuotaExceededError):
        assert providers.fcm_outcome(cls("test"))[0] == "retry"


def test_quiet_dst():
    """Skip nonexistent local minutes and use the second occurrence of a repeated end."""
    prefs = NotificationPreference(quiet_start=time(22), quiet_end=time(2, 30))
    zone = "America/New_York"
    gap = datetime(2026, 3, 8, 6, 10, tzinfo=UTC)
    assert quiet_end(prefs, zone, gap) == gap.replace(hour=7, minute=0)
    prefs.quiet_end = time(1, 30)
    fold = datetime(2026, 11, 1, 5, 45, tzinfo=UTC)
    assert quiet_end(prefs, zone, fold) == fold.replace(hour=6, minute=30)
    assert quiet_end(prefs, "Asia/Karachi", fold) == fold


def test_quarantine_until_new_destination(registered, isolated):
    """A bad device token or environment error must not destroy a device's push token."""
    outgoing = delivery.run_locked(delivery.claim_due(), delivery.prepare_batch)
    delivery.settle_batch(outgoing, [("failed", "apns_quarantined")])
    assert registered.device.push_token == "shared" and registered.device.push_quarantined
    registered.put(registered.intent(local_unread=4))
    publish()
    fan_out()
    isolated.drain()
    assert not isolated.messages
    registered.put(registered.intent(apns_environment="production"))
    assert not registered.device.push_quarantined
    publish()
    fan_out()
    isolated.drain()
    assert len(isolated.messages) == 1


def test_apns_transport(registered, settings, monkeypatch, tmp_path):
    """Exercise actual ES256 signing and HTTP requests without using provider credentials."""
    key = ec.generate_private_key(ec.SECP256R1())
    signing_file = tmp_path / "test.p8"
    signing_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    settings.APNS_TEAM_ID = "test-team"
    settings.APNS_KEY_ID = "test-key"
    settings.APNS_KEY_FILE = str(signing_file)
    provider = providers.DirectProvider()
    requests = []

    def receive(request):
        requests.append(request)
        return httpx.Response(200)

    provider.client.close()
    with httpx.Client(transport=httpx.MockTransport(receive)) as client:
        provider.client = client
        delivery.send_due(provider)
        assert requests[0].url.host == "api.sandbox.push.apple.com"
        assert requests[0].url.path.endswith(registered.device.push_token)
        authorization = requests[0].headers["authorization"]
        assert authorization == provider.authorize()
        claims = jwt.decode(authorization.split()[1], key.public_key(), algorithms=["ES256"])
        assert claims["iss"] == "test-team"
        monkeypatch.setattr(providers, "time", SimpleNamespace(time=lambda: claims["iat"] + 3000))
        assert authorization != provider.authorize()


@pytest.mark.filterwarnings("error::DeprecationWarning")
def test_fcm_transport(mobile, monkeypatch):
    """The real SDK encoder receives a data-only message and its response maps to the right claim."""
    phone = mobile(platform="android")
    phone.put()
    publish()
    fan_out()
    messages = []

    def send(batch, app):
        assert app == "fake"
        messages.extend(batch)
        return SimpleNamespace(responses=[SimpleNamespace(exception=exceptions.InvalidArgumentError("bad"))])

    monkeypatch.setattr(providers, "firebase_app", lambda: "fake")
    monkeypatch.setattr(messaging, "send_each", send)
    provider = providers.DirectProvider()
    delivery.send_due(provider)
    provider.client.close()
    assert len(messages) == 1 and messages[0].token == phone.device.push_token
    assert messages[0].android.priority == "high" and messages[0].data["tag"].startswith("ns-")
    assert PushDelivery.objects.get().last_error == "invalid_argument"


def test_travel_and_preference_reschedule(registered, monkeypatch):
    """A changed installation zone or a disabled quiet period can release an existing hold."""
    now = timezone.now().replace(hour=23, minute=0, second=0, microsecond=0)
    monkeypatch.setattr("users.subscriptions.timezone", SimpleNamespace(now=lambda: now))
    url = "/api/v1/me/notification-settings/"
    body = {
        "field": "quiet_hours",
        "value": {"start": "22:00", "end": "07:00"},
        "mutation_id": uid(),
        "base_revision": 0,
    }
    registered.client.patch(url, body, format="json")
    assert PushDelivery.objects.get().deliver_after == now + timedelta(hours=8)
    monkeypatch.setattr("users.devices.timezone", SimpleNamespace(now=lambda: now))
    registered.put(registered.intent(timezone="Asia/Tokyo"))
    assert PushDelivery.objects.get().deliver_after == now
    registered.client.patch(url, dict(body, value=None, base_revision=1, mutation_id=uid()), format="json")
    assert PushDelivery.objects.get().deliver_after == now


def test_admin_publication_and_personal_test(client):
    """The initial admin form's taxonomy is frozen after inlines and its test action targets staff alone."""
    staff = UserFactory(is_staff=True, is_superuser=True)
    client.force_login(staff)
    tag = TagFactory()
    asset = VideoAssetFactory(event=None, video_file="admin.mp4")
    change_asset(asset.pk, playable_on_mobile=True)
    data = {
        "title": "Admin talk",
        "description": "Published in the admin",
        "event_type": "SESSION",
        "creator": staff.pk,
        "event_time_0": "2026-01-01",
        "event_time_1": "12:00:00",
        "status": "PUBLISHED",
        "tags": [tag.pk],
        "videoasset": asset.pk,
        "eventpresenter_set-TOTAL_FORMS": 1,
        "eventpresenter_set-INITIAL_FORMS": 0,
        "eventpresenter_set-0-user": staff.pk,
    }
    response = client.post(reverse("admin:events_event_add"), data)
    assert response.status_code == 302
    candidate = PublicationCandidate.objects.get()
    assert candidate.targets["tag"] == [tag.pk] and candidate.targets["presenter"] == [staff.pk]
    client.post(
        reverse("admin:events_event_changelist"),
        {
            "action": "send_test_notification",
            "_selected_action": [candidate.event_id],
            "index": 0,
        },
    )
    assert Notification.objects.get().user == staff


def test_personal_push_ignores_categories(mobile, isolated):
    """Staff can test a device with categories disabled, subject to OS permission."""
    phone = mobile()
    user = phone.family.user
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    phone.put()
    NotificationPreference.objects.create(user=user, new_sessions=False, followed=False)
    event = publish()
    assert publication.send_test(user, event)
    isolated.drain()
    assert PushDelivery.objects.get().state == "accepted"
    assert publication.send_test(user, event)
    phone.put(phone.intent(notifications_enabled=False))
    isolated.drain()
    assert len(isolated.messages) == 1 and PushDelivery.objects.filter(state="skipped").count() == 1


@pytest.mark.parametrize(
    "scenario",
    [
        (datetime(2026, 3, 8, 6, 10, tzinfo=UTC), time(2, 30), datetime(2026, 3, 8, 7, tzinfo=UTC)),
        (datetime(2026, 11, 1, 5, 45, tzinfo=UTC), time(1, 30), datetime(2026, 11, 1, 6, 30, tzinfo=UTC)),
    ],
)
def test_held_delivery_dst(registered, isolated, monkeypatch, scenario):
    """Recheck a due row across a skipped end and the second occurrence of an ambiguous end."""
    start, end, release = scenario
    registered.put(registered.intent(timezone="America/New_York"))
    DeviceSession.objects.update(refresh_expires_at=release + timedelta(days=1))
    NotificationPreference.objects.create(user=registered.family.user, quiet_start=time(22), quiet_end=end)
    PushDelivery.objects.update(deliver_after=start, next_attempt_at=start)
    now = start
    monkeypatch.setattr(delivery, "timezone", SimpleNamespace(now=lambda: now))
    isolated.drain()
    held = PushDelivery.objects.get()
    assert held.deliver_after == release and held.state == "pending" and held.attempts == 0
    now = release - timedelta(seconds=1)
    isolated.drain()
    assert not isolated.messages
    now = release
    isolated.drain()
    assert len(isolated.messages) == 1 and PushDelivery.objects.get().state == "accepted"


def test_malformed_dispatch_isolated(registered, isolated):
    """A missing follow target fails only its delivery in a batch of three."""
    broken = publish()
    publish()
    fan_out()
    user = registered.family.user
    tag = TagFactory()
    NotificationPreference.objects.create(user=user, new_sessions=False, followed=True)
    FollowState.objects.create(user=user, target_type="tag", target_id=tag.pk, following=True)
    NotificationDispatch.objects.update(targets={"tag": [tag.pk], "playlist": [], "presenter": []})
    NotificationDispatch.objects.filter(event=broken).update(targets={"tag": [tag.pk], "playlist": []})

    isolated.drain()

    failed = PushDelivery.objects.get(notification__event=broken)
    assert failed.state == "failed" and failed.last_error == "unexpected"
    assert failed.claim is None and failed.lease_until is None
    assert len(isolated.messages) == PushDelivery.objects.filter(state="accepted").count() == 2


@pytest.mark.parametrize("step", ["prepare", "send", "settle"])
def test_unexpected_claim_failure(registered, isolated, monkeypatch, step):
    """A malformed row cannot delay the rest of the queue or leak its exception."""
    first = PushDelivery.objects.get()
    publish()
    fan_out()
    target = isolated if step == "send" else delivery
    original = getattr(target, step)

    def fail_once(*args):
        if step == "send":
            match = args[0].data["notification_id"] == str(first.notification_id)
        else:
            match = args[0].pk == first.pk
        if match:
            raise ValueError("sensitive")
        return original(*args)

    monkeypatch.setattr(target, step, fail_once)
    isolated.drain()
    first.refresh_from_db()
    assert first.state == "failed" and first.last_error == "unexpected"
    assert first.claim is None and first.lease_until is None
    assert PushDelivery.objects.exclude(pk=first.pk).get().state == "accepted"
    assert registered.device.push_token == "shared"


@pytest.mark.parametrize("reason", sorted(providers.APNS_CONFIG_REASONS))
def test_apns_configuration_errors(reason):
    """A deployment error never invalidates an individual installation."""
    response = httpx.Response(400, json={"reason": reason})
    assert providers.apns_outcome(response) == ("failed", "apns_configuration")
    assert providers.apns_outcome(httpx.Response(403)) == ("failed", "apns_configuration")


def test_topic_recovery_without_registration(mobile, settings, monkeypatch):
    """A repaired deployment can reach both destinations on the next beat."""
    phones = [mobile(), mobile()]
    for index, phone in enumerate(phones):
        assert phone.put(phone.intent(f"device-{index}")).status_code == 200
    publish()
    fan_out()
    settings.APNS_TOPIC = "wrong"
    barrier = Barrier(2)
    provider = providers.DirectProvider()
    monkeypatch.setattr(provider, "authorize", lambda: "test")

    def receive(request):
        if request.headers["apns-topic"] == "wrong":
            barrier.wait(timeout=10)
            return httpx.Response(400, json={"reason": "DeviceTokenNotForTopic"})
        return httpx.Response(200)

    provider.client.close()
    with httpx.Client(transport=httpx.MockTransport(receive)) as client:
        provider.client = client
        delivery.send_due(provider)
        assert PushDelivery.objects.filter(state="failed", last_error="apns_configuration").count() == 2
        assert all(phone.device.push_token and not phone.device.push_quarantined for phone in phones)
        settings.APNS_TOPIC = "correct"
        PushDelivery.objects.update(next_attempt_at=timezone.now())
        delivery.send_due(provider)
    assert PushDelivery.objects.filter(state="accepted").count() == 2


def seed_devices(user, count):
    """Build distinct installations with live families without thousands of unrelated login requests."""
    now = timezone.now()
    devices = [
        UserDevice(
            device_id=uid(), platform="android", push_provider="fcm", push_token=f"test-{index}",
            notifications_enabled=True, timezone="UTC",
        )
        for index in range(count)
    ]
    UserDevice.objects.bulk_create(devices)
    families = [
        DeviceSession(device=device, user=user, last_attested_at=now, refresh_expires_at=now + timedelta(days=1))
        for device in devices
    ]
    DeviceSession.objects.bulk_create(families)
    for family in families:
        family.device.active_session = family
    UserDevice.objects.bulk_update(devices, ["active_session"])


def test_thousand_device_tick(monkeypatch):
    """One tick must deliver a normal publication well before the fifteen-minute alarm."""
    seed_devices(UserFactory(), 1001)
    publish()
    fan_out()
    batches = []

    def send(messages, app):
        assert app == "fake"
        batches.append([message.token for message in messages])
        return SimpleNamespace(responses=[SimpleNamespace(exception=None) for _ in messages])

    monkeypatch.setattr(providers, "firebase_app", lambda: "fake")
    monkeypatch.setattr(messaging, "send_each", send)
    provider = providers.DirectProvider()
    started = monotonic()
    delivery.send_due(provider)
    elapsed = monotonic() - started
    provider.client.close()
    assert [len(batch) for batch in batches] == [500, 500, 1]
    assert len({token for batch in batches for token in batch}) == 1001
    assert PushDelivery.objects.filter(state="accepted", attempts=1, claim=None).count() == 1001
    assert elapsed < 120


def test_budget_stops_before_next_batch(registered, isolated, monkeypatch):
    """Never start another provider batch once the tick budget has expired."""
    publish()
    fan_out()
    monkeypatch.setattr(delivery, "APNS_CONCURRENCY", 1)
    monkeypatch.setattr(delivery, "monotonic", lambda: len(isolated.messages) * 46)
    isolated.drain()
    assert len(isolated.messages) == 1 and PushDelivery.objects.filter(state="pending", attempts=0).count() == 1
    isolated.drain()
    assert len(isolated.messages) == 2 and registered.device.push_token == "shared"


def test_fcm_mixed_results(monkeypatch):
    """A partial SDK batch must settle against the matching registration, even after the first failure."""
    seed_devices(UserFactory(), 4)
    publish()
    fan_out()
    outcomes = [
        exceptions.InvalidArgumentError("bad"), None, exceptions.UnavailableError("busy"),
        messaging.UnregisteredError("gone"),
    ]
    tokens = []

    def send(messages, app):
        assert app == "fake"
        tokens.extend(message.token for message in messages)
        return SimpleNamespace(responses=[SimpleNamespace(exception=error) for error in outcomes])

    monkeypatch.setattr(providers, "firebase_app", lambda: "fake")
    monkeypatch.setattr(messaging, "send_each", send)
    provider = providers.DirectProvider()
    delivery.send_due(provider)
    provider.client.close()
    rows = {row.token_hash: row for row in PushDelivery.objects.select_related("device")}
    assert [rows[digest(token)].state for token in tokens] == ["failed", "accepted", "pending", "invalid_token"]
    assert rows[digest(tokens[-1])].device.push_token is None


def test_config_failure_stops_tick(monkeypatch, isolated):
    """Suppress invalidation in a suspect batch and leave unclaimed work for the next run."""
    seed_devices(UserFactory(), 3)
    publish()
    fan_out()
    monkeypatch.setattr(delivery, "FCM_BATCH", 2)
    results = [("invalid_token", "unregistered"), ("failed", "fcm_configuration")]
    monkeypatch.setattr(isolated, "send_fcm", lambda messages: results)
    isolated.drain()
    assert PushDelivery.objects.filter(state="failed", last_error="fcm_configuration").count() == 2
    assert PushDelivery.objects.filter(state="pending", attempts=0).count() == 1
    assert UserDevice.objects.filter(push_token__isnull=False, push_quarantined=False).count() == 3
