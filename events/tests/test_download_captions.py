"""Offline caption grants share licence checks and first-byte auditing."""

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

from events.models import DownloadLicense, MediaRendition, VideoAsset
from events.services.captions import download_captions
from events.services.eligibility import change_asset
from events.tests.test_captions import SRT
from events.tests.test_mobile import catalog
from events.tests.test_video_stream import body
from users.models import DeviceSession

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
    track, = download_captions(request, row)
    with asset.captions_file.open("rb") as converted:
        data = converted.read()
    assert track["sha256"] == hashlib.sha256(data).hexdigest()
    assert track["size_bytes"] == len(data)
    return track["url"], row


def test_download_track(licensed, settings):
    """Serve the converted track. URLs expire independently of offline rights."""
    url, row = licensed
    receiver = APIClient()
    assert "?dt=" in url
    response = receiver.get(url)
    assert response["Content-Disposition"] == "attachment" and response["Content-Type"] == "text/vtt"
    data = body(response)
    assert data.startswith(b"WEBVTT") and data == row.video_asset.captions_file.open("rb").read()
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


def test_first_byte_audit(licensed):
    """Only admitted GETs generate an audit entry, without the signed URL."""
    url, row = licensed
    receiver = APIClient()
    with patch("events.v1.playback.logger.info") as audit:
        assert receiver.head(url).status_code == 200
        assert receiver.get(url, HTTP_IF_MATCH='"stale"').status_code == 412
        assert receiver.get(url + f"&attempt={uuid.uuid4()}").status_code == 400
        audit.assert_not_called()
        assert body(receiver.get(url, HTTP_RANGE="bytes=0-3")) == b"WEBV"
        audit.assert_called_once_with(
            "Download admitted license=%s user=%s purpose=%s status=%s",
            row.pk, row.user_id, "download_caption", 206,
        )
        row.deleted_at = timezone.now()
        row.save()
        denied = receiver.get(url)
        assert denied.status_code == 410 and denied.data["code"] == "license_revoked"
        audit.assert_called_once()
