"""SubRip conversion, grant isolation and protected serving."""
# pylint: disable=redefined-outer-name,unused-import
from io import BytesIO, StringIO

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
    assert asset.captions_source == "talk.SRT"
    assert (cues / "talk.SRT").read_bytes() == SRT
    (cues / "old.srt").write_bytes(SRT)
    old = VideoAssetFactory()
    # Reproduce a historical row that predates conversion.
    VideoAsset._base_manager.filter(pk=old.pk).update(captions_file="old.srt")  # pylint: disable=protected-access
    output = StringIO()
    call_command("convert_captions", "--dry-run", stdout=output)
    assert f"Valid SRT: {old.pk}" in output.getvalue()
    old.refresh_from_db()
    assert old.media_version == 1 and not old.captions_source and not (cues / str(old.pk)).exists()
    call_command("convert_captions")
    call_command("convert_captions")
    old.refresh_from_db()
    assert old.captions_source == "old.srt"
    assert old.media_version == 2 and old.captions_file.name.endswith("/en.vtt")
    assert (cues / "old.srt").read_bytes() == SRT
    (cues / "old.srt").write_bytes(b"not a cue")
    VideoAsset._base_manager.filter(pk=old.pk).update(captions_file="old.srt")  # pylint: disable=protected-access
    errors = StringIO()
    with pytest.raises(CommandError):
        call_command("convert_captions", "--dry-run", stderr=errors)
    assert f"Failed (ValidationError): {old.pk}" in errors.getvalue()
    with pytest.raises(CommandError):
        call_command("convert_captions")
    old.refresh_from_db()
    assert old.media_version == 2 and old.captions_file.name == "old.srt"


def test_upload_and_replace(catalog, settings, cues):
    """An old URL can never expose a replacement even when its name is reused."""
    client, asset = catalog
    settings.PROTECTED_MEDIA = True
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
    assert b"New" in (cues / asset.captions_source).read_bytes()


def test_invalid_input(settings):
    """Do not publish a truncated or oversized conversion."""
    with pytest.raises(ValidationError):
        srt_to_vtt(BytesIO(SRT + b"\n2\n00:99:01,000 --> broken\nCue"))
    settings.CAPTIONS_MAX_FILE_BYTES = 2
    with pytest.raises(ValidationError):
        srt_to_vtt(BytesIO(SRT))


def test_legacy_encoding():
    """Retain Windows punctuation without relaxing timestamp checks."""
    source = SRT[3:].replace(b"First", b"\x93Caf\xe9\x94")
    assert "“Café”" in srt_to_vtt(BytesIO(source)).decode()
    with pytest.raises(ValidationError):
        srt_to_vtt(BytesIO(source + b"\n2\n00:00:05,000 --> invalid\nBad"))


def test_paired_cutover(catalog, settings):
    """Phase 2a preserves historical detail paths and only offers playable WebVTT cues."""
    client, asset = catalog
    settings.PROTECTED_MEDIA = False
    rows = VideoAsset._base_manager.filter(pk=asset.pk)  # pylint: disable=protected-access
    rows.update(captions_file="legacy.srt")
    assert client.get(OBJECT).data["captions_file"].endswith("/legacy.srt")
    assert not client.get(OBJECT + "playback/").data["captions"]
    rows.update(captions_file="converted.vtt")
    legacy = client.get(OBJECT).data["captions_file"]
    assert legacy.endswith("/converted.vtt")
    assert client.get(OBJECT + "playback/").data["captions"][0]["url"] == legacy
    settings.PROTECTED_MEDIA = True
    assert "?st=" in client.get(OBJECT).data["captions_file"]
    assert "?st=" in client.get(OBJECT + "playback/").data["captions"][0]["url"]
    settings.PROTECTED_MEDIA = False
    assert client.get(OBJECT).data["captions_file"] == legacy
