"""SubRip conversion, grant isolation and protected serving."""
# pylint: disable=redefined-outer-name,unused-import
from io import BytesIO

import pytest
from rest_framework.test import APIClient

from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError

from events.factories import VideoAssetFactory
from events.models import VideoAsset
from events.services.captions import srt_to_vtt
from events.tests.test_mobile import OBJECT, catalog
from events.tests.test_video_stream import body

pytestmark = pytest.mark.django_db
SRT = b"\xef\xbb\xbf1\r\n00:00:01,500 --> 00:00:04,010\r\nFirst\r\nSecond\r\n"


@pytest.fixture(autouse=True)
def cues(tmp_path, monkeypatch):
    """Keep original and converted attachments within a per-test directory."""
    monkeypatch.setattr(VideoAsset.captions_file.field, "storage", FileSystemStorage(location=tmp_path))
    return tmp_path


def test_creation_and_backfill(cues):
    """Keep original bytes, skip VTT, fence versions and fail closed on malformed history."""
    asset = VideoAssetFactory(captions_file=SimpleUploadedFile("talk.SRT", SRT))
    assert asset.captions_file.name == f"{asset.pk}/en.vtt"
    assert (cues / "talk.SRT").read_bytes() == SRT
    (cues / "old.srt").write_bytes(SRT)
    old = VideoAssetFactory()
    # Reproduce a historical row that predates conversion.
    VideoAsset._base_manager.filter(pk=old.pk).update(captions_file="old.srt")  # pylint: disable=protected-access
    call_command("convert_captions")
    call_command("convert_captions")
    old.refresh_from_db()
    assert old.media_version == 2 and old.captions_file.name.endswith("/en.vtt")
    assert (cues / "old.srt").read_bytes() == SRT
    (cues / "old.srt").write_bytes(b"not a cue")
    VideoAsset._base_manager.filter(pk=old.pk).update(captions_file="old.srt")  # pylint: disable=protected-access
    with pytest.raises(CommandError):
        call_command("convert_captions")
    old.refresh_from_db()
    assert old.media_version == 2 and old.captions_file.name == "old.srt"


def test_upload_and_replace(catalog, settings, cues):
    """An old URL can never expose a replacement even when its name is reused."""
    client, asset = catalog
    settings.MEDIA_SERVE_MODE = "xaccel"
    asset.captions_file = SimpleUploadedFile("talk.srt", SRT)
    asset.save()
    url = client.get(OBJECT + "playback/").data["captions"][0]["url"]
    assert url.startswith(settings.PUBLIC_API_ORIGIN + OBJECT + "captions/en.vtt?st=")
    assert "captions/en.vtt?st=" in client.get(OBJECT).data["captions_file"]
    receiver = APIClient()
    response = receiver.get(url)
    assert response["Content-Type"] == "text/vtt"
    assert body(response).strip() == b"WEBVTT\n\n00:00:01.500 --> 00:00:04.010\nFirst\nSecond"
    accelerated = receiver.head(url, HTTP_X_ACCEL_CAPABLE="1")
    assert accelerated["X-Accel-Redirect"] == f"/_protected/media_cors/captions/{asset.pk}/en.vtt"
    asset.captions_file = SimpleUploadedFile("talk.srt", SRT.replace(b"First", b"New"))
    asset.save()
    assert receiver.get(url).status_code == 403
    assert b"First" in (cues / str(asset.pk) / "en.vtt").read_bytes()
    assert b"New" in asset.captions_file.read()


def test_invalid_input(settings):
    """Do not publish a truncated or oversized conversion."""
    with pytest.raises(ValidationError):
        srt_to_vtt(BytesIO(SRT + b"\n2\n00:99:01,000 --> broken\nCue"))
    settings.CAPTIONS_MAX_FILE_BYTES = 2
    with pytest.raises(ValidationError):
        srt_to_vtt(BytesIO(SRT))
