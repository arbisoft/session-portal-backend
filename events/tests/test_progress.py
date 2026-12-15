"""Exercise the shared playback and progress contracts."""

# pylint: disable=redefined-outer-name,unused-import
import json
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from django.utils import timezone

from events.factories import EventFactory, VideoAssetFactory
from events.models import ProgressMutationReceipt, WatchProgress, WatchProgressSession
from events.services.eligibility import change_asset
from events.services.progress import enabled
from events.tasks import prune_progress_receipts
from events.tests.test_mobile import OBJECT, catalog
from users.models import DeviceSession, MobileAppConfig, default_flags
from users.tests.test_mobile import race

pytestmark = pytest.mark.django_db
ROOT = "/api/v1/me/progress/"
FIELDS = {"revision", "server_received_at", "origin_platform", "resume_position_s"}


@pytest.fixture
def progress(catalog, settings):
    """Enable PO-6 for iOS and construct a deterministic operation."""
    settings.PROGRESS_COLLECTION_ENABLED = True
    client, asset = catalog
    MobileAppConfig.objects.create(platform="ios", flags={**default_flags(), "continue_watching": True})
    asset = change_asset(asset.pk, duration=1000)
    data = {
        "asset_id": asset.pk,
        "media_version": asset.media_version,
        "duration_s": asset.duration,
        "position_s": 30,
        "mutation_id": str(uuid.uuid4()),
        "play_session_id": str(uuid.uuid4()),
        "sequence": 1,
        "base_revision": 0,
        "completed": False,
        "restart": False,
        "origin_platform": "ios",
    }
    return client, asset, data


def put(client, asset, data, **changes):
    """Write through the authenticated route."""
    return client.put(f"{ROOT}{asset.event_id}/", {**data, **changes}, format="json")


def web_client() -> APIClient:
    """Use the same viewer without a device family."""
    web = APIClient()
    web.credentials(
        HTTP_AUTHORIZATION="Bearer " + str(RefreshToken.for_user(DeviceSession.objects.get().user).access_token)
    )
    return web


@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("mobile", [False, True])
def test_collection_matrix(progress, settings, approved, mobile):
    """Mobile rollout never grants or withdraws web approval."""
    client, asset, data = progress
    assert put(client, asset, data).status_code == 200
    settings.PROGRESS_COLLECTION_ENABLED = approved
    MobileAppConfig.objects.update(flags={**default_flags(), "continue_watching": mobile})
    MobileAppConfig.objects.create(platform="android", flags={**default_flags(), "continue_watching": True})
    for actor, allowed in [(client, approved and mobile), (web_client(), approved)]:
        assert actor.get(ROOT).status_code == (200 if allowed else 403)
        assert actor.post(ROOT + "batch/", {"items": []}, format="json").status_code == (200 if allowed else 403)
        assert bool(FIELDS.intersection(actor.get(OBJECT + "playback/").data)) == allowed
        origin = "ios" if actor is client else "web"
        result = put(actor, asset, data, origin_platform=origin, mutation_id=str(uuid.uuid4()))
        assert result.status_code == (409 if allowed else 403)
    settings.REVIEW_ENVIRONMENT = True
    assert not enabled(client)


def test_gate(progress):
    """Disable reads and collection even with existing state."""
    client, asset, data = progress
    assert not FIELDS.intersection(client.get(OBJECT + "playback/").data)
    assert put(client, asset, data).status_code == 200
    MobileAppConfig.objects.all().delete()
    assert put(client, asset, data).status_code == client.get(ROOT).status_code == 403
    assert client.post(ROOT + "batch/", {}, format="json").status_code == 403
    assert not FIELDS.intersection(client.get(OBJECT + "playback/").data)
    assert ProgressMutationReceipt.objects.count() == 1


def test_replay_conflict_and_web(progress):
    """Web and mobile share the revision but retain independent session floors."""
    client, asset, data = progress
    first = put(client, asset, data)
    assert first.status_code == 200
    assert put(client, asset, data, position_s=99).data["code"] == "idempotency_conflict"
    row = client.get(ROOT).data["results"][0]
    assert row["event"]["video_id"] == asset.pk
    playback = client.get(OBJECT + "playback/").data
    assert playback["resume_position_s"] == row["position_s"] == 30
    for key in FIELDS - {"resume_position_s"}:
        assert playback[key] == row[key] == first.data[key]
    web = web_client()
    second = put(
        web,
        asset,
        data,
        mutation_id=str(uuid.uuid4()),
        play_session_id=str(uuid.uuid4()),
        position_s=300,
        origin_platform="web",
        base_revision=1,
    )
    assert second.data["revision"] == 2
    assert put(client, asset, data).data == first.data
    for changes in [{"base_revision": 2}, {"sequence": 9}]:
        error = put(client, asset, data, mutation_id=str(uuid.uuid4()), **changes)
        assert error.status_code == 409 and error.data["code"] == "revision_conflict"
        assert error.data["canonical"]["position_s"] == 300
    assert client.get(OBJECT + "playback/").data["origin_platform"] == "web"
    assert web.get(ROOT).data["count"] == 1
    change_asset(asset.pk, captions_file="new.vtt")
    assert put(client, asset, data).data == first.data
    assert put(client, asset, data, mutation_id=str(uuid.uuid4())).data["code"] == "media_changed"
    assert web.get(ROOT).data["count"] == 0
    assert not FIELDS.intersection(client.get(OBJECT + "playback/").data)


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"position_s": -1}, "invalid"),
        ({"duration_s": 999}, "invalid"),
        ({"position_s": 1001}, "invalid"),
        ({"position_s": 950}, "invalid"),
        ({"completed": True}, "invalid"),
        ({"restart": True, "position_s": 29}, "invalid"),
        ({"restart": True, "position_s": 950, "completed": True}, "invalid"),
        ({"origin_platform": "android"}, "invalid"),
        ({"sequence": 0}, "revision_conflict"),
        ({"asset_id": 100000}, "media_changed"),
        ({"media_version": 3}, "media_changed"),
    ],
)
def test_invalid(progress, changes, code):
    """Invalid operations leave neither a session floor nor a receipt."""
    client, asset, data = progress
    assert put(client, asset, data, **changes).data["code"] == code
    assert not any(
        model.objects.exists() for model in (WatchProgress, WatchProgressSession, ProgressMutationReceipt)
    )


def test_batch_restart_retention(progress):
    """Isolate failures and preserve completion until restart crosses the continue threshold."""
    client, asset, data = progress

    def batch(items):
        return client.post(ROOT + "batch/", {"items": items}, format="json")

    def item(index, position, **extra):
        return {
            **data,
            "event_id": asset.event_id,
            "mutation_id": str(uuid.uuid4()),
            "sequence": index,
            "base_revision": index - 1,
            "position_s": position,
            **extra,
        }

    assert batch([{}] * 101).status_code == 400
    reply = batch([item(1, 950, completed=True), {}, item(1, 99), item(2, 29)])
    assert [entry["status"] for entry in reply.data["results"]] == [200, 400, 409, 200]
    row = WatchProgress.objects.get()
    assert row.completed_at and not row.reset_at and client.get(ROOT).data["count"] == 0
    assert batch([item(3, 30, restart=True)]).data["results"][0]["completed"] is False
    assert client.get(ROOT).data["count"] == 1
    old = timezone.now() - timedelta(days=366)
    ProgressMutationReceipt.objects.update(created_at=timezone.now() - timedelta(days=32))
    prune_progress_receipts()
    assert not ProgressMutationReceipt.objects.exists() and WatchProgress.objects.exists()
    WatchProgress.objects.update(server_received_at=old)
    WatchProgressSession.objects.update(updated_at=old)
    prune_progress_receipts()
    assert not WatchProgress.objects.exists() and not WatchProgressSession.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_simultaneous_first_write(progress):
    """Only one of two distinct operations based on revision zero can commit."""
    client, asset, data = progress

    def submit():
        other = APIClient()
        other.credentials(**client._credentials)  # pylint: disable=protected-access
        return put(other, asset, data, mutation_id=str(uuid.uuid4())).status_code

    assert sorted(race(submit, submit)) == [200, 409]
    assert WatchProgress.objects.get().revision == ProgressMutationReceipt.objects.count() == 1


def test_hidden_and_wrong_device(progress):
    """Only new writes check visibility. Wrong or revoked installations cannot read or write."""
    client, asset, data = progress
    assert put(client, asset, data).status_code == 200
    event = asset.event
    event.status = "ARCHIVED"
    event.save()
    assert put(client, asset, data).status_code == 200
    assert put(client, asset, data, mutation_id=str(uuid.uuid4())).status_code == 404
    assert client.get(ROOT).data["count"] == 0
    wrong = APIClient()
    headers = dict(client._credentials)  # pylint: disable=protected-access
    wrong.credentials(**{**headers, "HTTP_X_DEVICE_ID": str(uuid.uuid4())})
    assert wrong.get(ROOT).status_code == 401
    DeviceSession.objects.update(revoked_at=timezone.now())
    assert put(client, asset, data).status_code == client.get(ROOT).status_code == 401
    assert client.post(ROOT + "batch/", {"items": []}, format="json").status_code == 401


def test_last_thirty_seconds(progress):
    """The remaining-time threshold can win before the 95 percent threshold."""
    client, asset, data = progress
    asset = change_asset(asset.pk, duration=300)
    reply = put(client, asset, data, duration_s=300, position_s=270, completed=True)
    assert reply.status_code == 200 and reply.data["completed"]
    assert client.get(ROOT).data["count"] == 0


@pytest.mark.parametrize("platform", ["web", "ios"])
def test_restart_contract(progress, platform):
    """Replay the same seek and checkpoint sequence on both transports."""
    client, asset, data = progress
    if platform == "web":
        client = web_client()
    fixture = Path(__file__).parents[2] / "docs/mobile/progress-restart.json"
    for step in json.loads(fixture.read_text(encoding="utf-8")):
        if not step["write"]:
            assert WatchProgress.objects.get().completed_at
            continue
        reply = put(
            client, asset, data, origin_platform=platform, position_s=step["position_s"],
            mutation_id=str(uuid.uuid4()), **step["write"]
        )
        assert reply.status_code == 200
        assert reply.data["completed"] == step["write"]["completed"]
        assert reply.data["revision"] == step["write"]["sequence"]
        assert bool(WatchProgress.objects.get().reset_at) == (reply.data["revision"] > 1)


def test_empty_conflict(progress):
    """A stale first write receives the empty canonical snapshot."""
    client, asset, data = progress
    reply = put(client, asset, data, base_revision=4)
    assert reply.status_code == 409 and reply.data["code"] == "revision_conflict"
    state = reply.data["canonical"]
    assert state["revision"] == state["position_s"] == 0
    assert state["origin_platform"] is state["server_received_at"] is None
    assert not state["completed"] and not WatchProgress.objects.exists()


def test_card_query_count(progress, django_assert_num_queries):
    """Increasing the page size must not issue extra card lookups."""
    client, asset, data = progress
    assert put(client, asset, data).status_code == 200
    with django_assert_num_queries(9):
        assert client.get(ROOT).data["count"] == 1
    other = VideoAssetFactory(event=EventFactory(), video_file="second.mp4", duration=1000)
    change_asset(other.pk, playable_on_mobile=True)
    assert put(client, other, data, mutation_id=str(uuid.uuid4()), asset_id=other.pk).status_code == 200
    with django_assert_num_queries(9):
        page = client.get(ROOT).data
    assert page["count"] == len(page["results"]) == 2
