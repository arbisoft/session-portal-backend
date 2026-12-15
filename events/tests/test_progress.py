"""Exercise the shared playback and progress contracts."""

# pylint: disable=redefined-outer-name,unused-import
import uuid
from datetime import timedelta

import pytest
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from django.utils import timezone

from events.models import ProgressMutationReceipt, WatchProgress, WatchProgressSession
from events.services.eligibility import change_asset
from events.tasks import prune_progress_receipts
from events.tests.test_mobile import OBJECT, catalog
from users.models import DeviceSession, MobileAppConfig, default_flags
from users.tests.test_mobile import race

pytestmark = pytest.mark.django_db
ROOT = "/api/v1/me/progress/"
FIELDS = {"revision", "server_received_at", "origin_platform", "resume_position_s"}


@pytest.fixture
def progress(catalog):
    """Enable PO-6 for iOS and construct a deterministic operation."""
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
    web = APIClient()
    web.credentials(
        HTTP_AUTHORIZATION="Bearer " + str(RefreshToken.for_user(DeviceSession.objects.get().user).access_token)
    )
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
    assert put(client, asset, data).data["code"] == "media_changed"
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
        ({"restart": True}, "invalid"),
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
    reply = batch([item(1, 950, completed=True), {}, item(1, 99), item(2, 29, restart=True)])
    assert [entry["status"] for entry in reply.data["results"]] == [200, 400, 409, 200]
    row = WatchProgress.objects.get()
    assert row.completed_at and row.reset_at and client.get(ROOT).data["count"] == 0
    assert batch([item(3, 31)]).data["results"][0]["completed"] is False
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
    """Access is checked even on exact retries. Wrong or revoked installations cannot read or write."""
    client, asset, data = progress
    assert put(client, asset, data).status_code == 200
    event = asset.event
    event.status = "ARCHIVED"
    event.save()
    assert put(client, asset, data).status_code == 404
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
