"""Pin query budgets on mobile user, inbox, auth and push worker paths."""

import secrets
import uuid
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from rest_framework.test import APIClient

from django.db import transaction
from django.utils import timezone

from events.factories import EventFactory, PlaylistFactory, TagFactory, UserFactory, VideoAssetFactory
from events.models import EventPresenter, PublicationCandidate
from events.services.eligibility import change_asset
from users import models as user_models
from users.push.delivery import locked_claims, prepare_batch
from users.push.publication import repair_publications
from users.sessions import digest, secret_hash
from users.tokens import mint_pair

DeviceSession = user_models.DeviceSession
FollowState = user_models.FollowState
MobileAppConfig = user_models.MobileAppConfig
Notification = user_models.Notification
NotificationDispatch = user_models.NotificationDispatch
NotificationPreference = user_models.NotificationPreference
PushDelivery = user_models.PushDelivery
UserDevice = user_models.UserDevice
UserProfile = user_models.UserProfile
default_flags = user_models.default_flags


def make_mobile_session(user, *, reviewer=False):
    """Create one active mobile device session and its authenticated client."""
    raw_secret = secrets.token_urlsafe(32)
    device = UserDevice.objects.create(
        device_id=uuid.uuid4(),
        installation_secret_hash=secret_hash(raw_secret),
        platform="ios",
        app_version="1.2.0",
    )
    now = timezone.now()
    family = DeviceSession.objects.create(
        device=device,
        user=user,
        kind="reviewer" if reviewer else "google",
        current_jti="init",
        revoke_credential_hash=digest("cap"),
        last_attested_at=now,
        refresh_expires_at=now + timedelta(days=30),
        expires_hard_at=now + timedelta(days=7) if reviewer else None,
    )
    pair = mint_pair(family, now)
    family.save()
    device.active_session = family
    device.save(update_fields=["active_session"])
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {pair['access']}",
        HTTP_X_DEVICE_ID=str(device.device_id),
        HTTP_X_PLATFORM="ios",
        HTTP_X_APP_VERSION="1.2.0",
    )
    return client, family, device, pair, raw_secret


def create_mobile_event(idx):
    """Create a published mobile-certified event for inbox and follow tests."""
    event = EventFactory(title=f"Inbox Talk {idx}")
    asset = VideoAssetFactory(event=event, video_file=f"inbox_{idx}.mp4", duration=60, status="READY")
    change_asset(asset.pk, playable_on_mobile=True)
    return event


@pytest.mark.django_db(transaction=True)
def test_me_inbox_follows_devices_query_budgets(django_assert_num_queries):
    """Current user, inbox, follows, devices and staff search stay O(1) in queries."""
    MobileAppConfig.objects.create(platform="ios", flags={**default_flags(), "follows": True})
    user = UserFactory(first_name="Perf", last_name="Viewer")
    UserProfile.objects.create(user=user, avatar_url="https://example.com/avatar.jpg")
    client, _, _, _, _ = make_mobile_session(user)
    client.get("/api/v1/app-config/?platform=ios&version=1.2.0")

    first = create_mobile_event(0)
    Notification.objects.insert_sequenced([Notification(user=user, event=first, type="new_session", title=first.title)])

    with django_assert_num_queries(2):
        assert client.get("/api/v1/users/me/").status_code == 200
    with django_assert_num_queries(8):
        assert len(client.get("/api/v1/me/notifications/").data["results"]) == 1

    for idx in range(1, 5):
        ev = create_mobile_event(idx)
        Notification.objects.insert_sequenced([Notification(user=user, event=ev, type="new_session", title=ev.title)])
    with django_assert_num_queries(8):
        assert len(client.get("/api/v1/me/notifications/").data["results"]) == 5

    with django_assert_num_queries(2):
        assert client.get("/api/v1/me/follows/").data == []

    tag = TagFactory(name="perf-follow-tag")
    playlist = PlaylistFactory(name="perf-follow-pl")
    presenter = UserFactory(first_name="Speaker", last_name="One")
    first.tags.add(tag)
    first.playlists.add(playlist)
    EventPresenter.objects.create(event=first, user=presenter)
    FollowState.objects.create(user=user, target_type="tag", target_id=tag.pk, following=True, revision=1)
    FollowState.objects.create(user=user, target_type="playlist", target_id=playlist.pk, following=True, revision=1)
    FollowState.objects.create(user=user, target_type="presenter", target_id=presenter.pk, following=True, revision=1)
    with django_assert_num_queries(5):
        assert len(client.get("/api/v1/me/follows/").data) == 3

    with django_assert_num_queries(2):
        assert len(client.get("/api/v1/me/devices/").data) == 1
    make_mobile_session(user)
    make_mobile_session(user)
    with django_assert_num_queries(2):
        assert len(client.get("/api/v1/me/devices/").data) == 3

    staff_client = APIClient()
    staff_client.force_authenticate(user=UserFactory(is_staff=True))
    with django_assert_num_queries(1):
        assert len(staff_client.get("/api/v1/users/search/?q=Perf").data) >= 1


@pytest.mark.django_db
def test_auth_refresh_and_revoke_query_budgets(settings, django_assert_num_queries):
    """Refresh rotation and multi-device remote revocation avoid lazy user lookups."""
    settings.MOBILE_REPLAY_KEY = b"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
    MobileAppConfig.objects.create(platform="ios", flags=default_flags())
    user = UserFactory()
    client, _, device, pair, raw_secret = make_mobile_session(user)
    client.get("/api/v1/app-config/?platform=ios&version=1.2.0")

    anon = APIClient()
    with django_assert_num_queries(5):
        refreshed = anon.post(
            "/api/v1/users/token/refresh/",
            {"refresh": pair["refresh"], "installation_secret": raw_secret},
            format="json",
            HTTP_X_DEVICE_ID=str(device.device_id),
        )
    assert refreshed.status_code == 200

    remote_ids = [str(make_mobile_session(user)[1].pk) for _ in range(3)]
    with django_assert_num_queries(18):
        revoked = client.post(
            "/api/v1/me/devices/revoke-others/",
            {"operation_id": str(uuid.uuid4()), "expected_session_ids": remote_ids},
            format="json",
        )
    assert revoked.status_code == 200 and len(revoked.data["revoked"]) == 3


@pytest.mark.django_db
def test_push_prepare_batch_is_constant_queries(settings, django_assert_num_queries):
    """Preparing preview-enabled push deliveries batches policy and unread badge counts."""
    settings.PUSH_DELIVERY_ENABLED = True
    settings.ORIGIN_ID = "staff-staging"
    event = create_mobile_event(0)
    dispatch = NotificationDispatch.objects.create(
        event=event, targets={"tag": [], "playlist": [], "presenter": []}, review_only=False
    )
    key = ec.generate_private_key(ec.SECP256R1())
    pubkey = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    now = timezone.now()

    def build_claims(count):
        lease = uuid.uuid4()
        rows = []
        for idx in range(count):
            recipient = UserFactory()
            NotificationPreference.objects.create(user=recipient, new_sessions=True, show_previews=True)
            _, family, device, _, _ = make_mobile_session(recipient)
            device.notifications_enabled = True
            device.push_token = f"fcm-token-{lease}-{idx}"
            device.push_provider = "fcm"
            device.save()
            family.preview_pubkey = pubkey
            family.preview_kid = "k1"
            family.save()
            notice = Notification(user=recipient, dispatch=dispatch, event=event, type="new_session", title=event.title)
            Notification.objects.insert_sequenced([notice])
            rows.append(
                PushDelivery.objects.create(
                    notification=notice,
                    user=recipient,
                    session=family,
                    device=device,
                    provider="fcm",
                    token_hash=digest(device.push_token),
                    token_generation=device.token_generation,
                    state=PushDelivery.State.SENDING,
                    claim=lease,
                    deliver_after=now,
                    next_attempt_at=now,
                    sending_started_at=now,
                    lease_until=now + timedelta(minutes=5),
                    attempts=1,
                )
            )
        return rows

    small = build_claims(2)
    with django_assert_num_queries(7), transaction.atomic():
        assert len(prepare_batch(locked_claims(small))) == 2

    larger = build_claims(5)
    with django_assert_num_queries(7), transaction.atomic():
        assert len(prepare_batch(locked_claims(larger))) == 5


@pytest.mark.django_db
def test_repair_publications_skips_existing(django_assert_num_queries):
    """Events that already have unprocessed publication candidates incur no per-event queries."""
    for idx in range(5):
        create_mobile_event(idx)
    assert PublicationCandidate.objects.filter(processed_at=None).count() == 5

    with django_assert_num_queries(2):
        repair_publications()
