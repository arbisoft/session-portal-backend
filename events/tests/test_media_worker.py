import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections, transaction

from events.factories import VideoAssetFactory
from events.media import audit
from events.models import Event, VideoAsset
from events.services.eligibility import change_asset
from events.tasks import normalise_upload
from events.tests.test_staff_apis import fake_ffmpeg
from events.tests.test_transcoding import encode, needs_ffmpeg
from events.v1.transcoding import probe_duration


def lock_rows(asset):
    """A distinct connection must be able to lock both rows during conversion."""
    try:
        with transaction.atomic():
            Event.objects.select_for_update(nowait=True).get(pk=asset.event_id)
            VideoAsset.objects.select_for_update(nowait=True).get(pk=asset.pk)
    finally:
        connections.close_all()


@pytest.mark.django_db(transaction=True)
def test_admin_replacement_converts_after_commit(media_storage):
    """An admin replacement releases both row locks before the worker transcodes."""
    asset = VideoAssetFactory(video_file="previous.mp4")
    source = media_storage / "source.avi"
    encode(source, "-c:v", "mpeg4", "-c:a", "libmp3lame")

    def convert(path, output):
        assert not connection.in_atomic_block
        with ThreadPoolExecutor(1) as pool:
            pool.submit(lock_rows, asset).result(timeout=10)
        assert path == Path(asset.video_file.path)
        encode(output, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart")

    with patch("events.media.make_web_playable", side_effect=convert) as converter:
        with patch.object(normalise_upload, "apply_async") as dispatch:
            with transaction.atomic():
                asset.video_file = SimpleUploadedFile("source.avi", source.read_bytes())
                asset.save()
                dispatch.assert_not_called()
                assert asset.status == "PROCESSING" and not asset.playable_on_mobile
            dispatch.assert_called_once_with(args=[asset.pk], queue="media")
        converter.assert_not_called()
        normalise_upload(asset.pk)
        normalise_upload(asset.pk)
        converter.assert_called_once()
    asset.refresh_from_db()
    assert asset.status == "READY" and asset.playable_on_mobile


@pytest.mark.django_db
def test_short_conversion_is_not_certified(media_storage):
    """A readable output that lost part of the input must still fail certification."""
    folder = media_storage / "video_file"
    folder.mkdir()
    source = encode(folder / "long.avi", "-c:v", "mpeg4", "-c:a", "libmp3lame")
    asset = VideoAssetFactory(video_file=source.name, status="PROCESSING")

    def replace_with_shorter_file(_source, output):
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-t", "1", "-c:v", "libx264",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", str(output)],
            check=True,
        )

    with patch("events.media.make_web_playable", side_effect=replace_with_shorter_file):
        normalise_upload(asset.pk)
    asset.refresh_from_db()
    assert not asset.playable_on_mobile and asset.status == "FAILED"
    assert asset.video_file.name == source.name and list(folder.iterdir()) == [source]


@needs_ffmpeg
@pytest.mark.django_db
def test_conversion_across_second_boundary(media_storage):
    """MP3 padding puts the source just over eight seconds and the converted file just under."""
    folder = media_storage / "video_file"
    folder.mkdir()
    source = folder / "boundary.mkv"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=50:duration=7.98",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=7.98", "-c:v", "mpeg4", "-c:a", "libmp3lame", str(source)],
        check=True,
    )
    asset = VideoAssetFactory(video_file=source.name, status="PROCESSING")
    assert probe_duration(source) == 8
    normalise_upload(asset.pk)
    asset.refresh_from_db()
    assert asset.status == "READY" and asset.playable_on_mobile
    assert asset.duration == probe_duration(Path(asset.video_file.path)) == 7
    assert audit(asset, dry_run=True)[0]


@pytest.mark.django_db
@pytest.mark.usefixtures("mock_mp4_layout")
@pytest.mark.parametrize("supplied", [False, True])
def test_superseded_upload_discards_only_its_poster(media_storage, supplied):
    """A competing settlement wins after poster generation but before publication."""
    poster = SimpleUploadedFile("provided.jpg", b"original") if supplied else None
    asset = VideoAssetFactory(video_file=SimpleUploadedFile("video.mp4", b"video"), thumbnail=poster)
    posters = media_storage / "thumbnail"

    def settle(pk, **kwargs):
        if kwargs.get("status") == "READY":
            assert len(list(posters.iterdir())) == 1
            change_asset(pk, status="FAILED")
        return change_asset(pk, **kwargs)

    with patch("events.media.ffmpeg", fake_ffmpeg(60)), patch("events.media.change_asset", side_effect=settle):
        normalise_upload(asset.pk)
    asset.refresh_from_db()
    assert asset.status == "FAILED"
    assert [path.read_bytes() for path in posters.iterdir()] == ([b"original"] if supplied else [])
