"""Offline caption grants share licence checks and the cellular attempt ledger."""

# pylint: disable=redefined-outer-name,unused-import
import hashlib
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient, APIRequestFactory

from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from events.models import DownloadAttempt, DownloadLicense, MediaRendition, VideoAsset
from events.services.captions import download_captions
from events.services.eligibility import change_asset
from events.tasks import prune_download_attempts
from events.tests.test_captions import SRT
from events.tests.test_mobile import catalog
from events.tests.test_video_stream import body
from users.models import DeviceSession
from users.tests.test_mobile import race

pytestmark = pytest.mark.django_db


@pytest.fixture
def licensed(catalog, tmp_path, monkeypatch):
    """Issue a real licence for a new converted recording."""
    _, asset = catalog
    monkeypatch.setattr(VideoAsset.captions_file.field, "storage", FileSystemStorage(location=tmp_path))
    asset.captions_file = SimpleUploadedFile("cc.srt", SRT)
    asset.save()
    rendition = MediaRendition.objects.create(
        video_asset=asset,
        kind="mp4",
        media_version=asset.media_version,
        label="original",
        height=540,
        bitrate_kbps=1200,
        size_bytes=asset.video_file.size,
        status="READY",
        sha256=hashlib.sha256(asset.video_file.read()).hexdigest(),
    )
    family = DeviceSession.objects.get()
    row = DownloadLicense.objects.create(
        video_asset=asset,
        event_id=asset.event_id,
        user=family.user,
        session=family,
        transfer_id=uuid.uuid4(),
        media_version=asset.media_version,
        association_id=asset.association_id,
        rendition=rendition,
        validated_visibility_version=asset.event.visibility_version,
        offline_valid_until=timezone.now() + timedelta(days=3),
    )
    request = APIRequestFactory().post("/api/v1/me/downloads/")
    request.user = family.user
    request.family = family
    (track,) = download_captions(request, row)
    return track, row


def test_download_track(licensed, settings):
    """Metadata covers exactly the licensed bytes. URLs expire independently of offline rights."""
    track, row = licensed
    url = track["url"]
    receiver = APIClient()
    assert "?dt=" in url and track["label"] == "English"
    response = receiver.get(url)
    assert response["Content-Disposition"] == "attachment" and response["Content-Type"] == "text/vtt"
    data = body(response)
    assert len(data) == track["size_bytes"] and hashlib.sha256(data).hexdigest() == track["sha256"]
    assert receiver.get(url + "&st=x").status_code == 401
    assert receiver.get(url.replace("en.vtt", "fr.vtt")).status_code == 401
    assert receiver.get(url.replace("?dt=", "?st=")).status_code == 401
    with patch("events.grants.timezone.now", return_value=timezone.now() + timedelta(hours=25)):
        assert receiver.get(url).data["code"] == "download_token_expired"
    settings.MEDIA_SERVE_MODE = "xaccel"
    redirect = receiver.get(url, HTTP_X_ACCEL_CAPABLE="1")
    assert redirect["X-Accel-Redirect"].endswith(f"/captions/{row.video_asset_id}/en.vtt")
    change_asset(row.video_asset_id, captions_file="replaced.vtt")
    denied = receiver.get(url)
    assert denied.status_code == 410 and denied.data["code"] == "media_changed"


def test_attempt_and_revocation(licensed):
    """Spend on admission including a 412, never on malformed ranges or revoked rights."""
    track, row = licensed
    receiver = APIClient()
    url = track["url"]
    continuation = url + f"&attempt={uuid.uuid4()}&offset=4"
    assert receiver.get(continuation).status_code == 400
    assert receiver.get(continuation, HTTP_RANGE="bytes=4-").status_code == 400
    assert receiver.get(continuation, HTTP_RANGE="bytes=4-", HTTP_IF_MATCH='"stale"').status_code == 412
    denied = receiver.get(continuation, HTTP_RANGE="bytes=4-", HTTP_IF_MATCH='"stale"')
    assert denied.status_code == 409 and not denied.content
    row.deleted_at = timezone.now()
    row.save()
    assert receiver.get(url).data["code"] == "license_revoked"
    prune_download_attempts()
    assert DownloadAttempt.objects.count() == 1
    DownloadAttempt.objects.update(expires_at=timezone.now() - timedelta(days=2))
    prune_download_attempts()
    assert not DownloadAttempt.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_racing_attempt(licensed):
    """Concurrent identical URLs admit exactly one body."""
    track, _ = licensed
    url = track["url"] + f"&attempt={uuid.uuid4()}&offset=0"

    def get():
        response = APIClient().get(url)
        response.close()
        return response.status_code

    assert sorted(race(get, get)) == [200, 409]
