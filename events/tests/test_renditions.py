"""Exercise the media queue on real files and recover interrupted work."""

# pylint: disable=redefined-outer-name
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone

from events.factories import VideoAssetFactory
from events.media import ingest_source
from events.models import MediaRendition, VideoAsset
from events.renditions import digest
from events.services.eligibility import change_asset
from events.tasks import generate_renditions, recover_media_work
from events.tests.test_transcoding import codecs, encode, needs_ffmpeg
from events.tests.test_video_stream import attach_file
from events.v1.transcoding import TranscodeError
from events.v1.uploads import conversion_claim

pytestmark = pytest.mark.django_db


@pytest.fixture
def source(media_storage, monkeypatch):
    """Store generated files on the test volume and simulate available capacity."""
    monkeypatch.setattr(MediaRendition.file.field, "storage", FileSystemStorage(location=media_storage / "copies"))
    monkeypatch.setattr("events.renditions.shutil.disk_usage", lambda _: SimpleNamespace(free=31, total=100))
    return attach_file(VideoAssetFactory())


def prepare(asset, size="1280x720"):
    """Exercise certification and scheduling without running a broker."""
    encode(
        Path(asset.video_file.path),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        size=size,
    )
    return ingest_source(asset, asset.video_file.path)


@needs_ffmpeg
def test_generate_and_retire(source, django_capture_on_commit_callbacks):
    """Only complete files are offered. Original never owns a copy."""
    with patch.object(generate_renditions, "delay") as send, django_capture_on_commit_callbacks(execute=True):
        asset = prepare(source)
        send.assert_not_called()
    send.assert_called_once_with(asset.pk, asset.media_version)
    generate_renditions(asset.pk, asset.media_version)
    rows = asset.renditions.all()
    assert set(rows.values_list("label", flat=True)) == {"540p", "720p", "original"}
    for row in rows:
        path = Path(row.source_file.path)
        assert row.status == "READY" and row.sha256 == digest(path) and row.size_bytes == path.stat().st_size
        assert codecs(path)["height"] == row.height
    assert not rows.get(label="original").file
    with patch("events.renditions.digest") as hashing:
        generate_renditions(asset.pk, asset.media_version)
        hashing.assert_not_called()
    copy = Path(rows.get(label="720p").file.path)
    fields = ("pk", "file", "size_bytes", "sha256")
    expected = set(rows.values_list(*fields))
    updated = change_asset(asset.pk, captions_file="new.vtt")
    assert updated.media_version == asset.media_version + 1
    carried = rows.filter(status="READY", media_version=updated.media_version)
    assert set(carried.values_list(*fields)) == expected and copy.exists()
    with django_capture_on_commit_callbacks(execute=True):
        change_asset(asset.pk, video_file="replacement.mp4")
        assert rows.filter(status="RETIRED").count() == 3 and copy.exists()
    assert not copy.exists() and Path(asset.video_file.path).exists()
    generate_renditions(asset.pk, asset.media_version)
    assert not rows.filter(status="READY").exists()


@needs_ffmpeg
def test_recover_failed_and_stale(source):
    """A failed conversion never advertises bytes and an interrupted claim can run again."""
    asset = prepare(source, size="960x540")
    with patch("events.renditions.inspect_conversion", side_effect=TranscodeError):
        generate_renditions(asset.pk, asset.media_version)
    assert asset.renditions.get(status="FAILED").label == "540p"
    asset.renditions.filter(status="FAILED").update(status="PROCESSING")
    with conversion_claim(asset.video_file.path):
        generate_renditions(asset.pk, asset.media_version)
    assert asset.renditions.filter(status="PROCESSING").exists()
    generate_renditions(asset.pk, asset.media_version)
    assert asset.renditions.filter(status="READY").count() == 2
    asset.refresh_from_db()
    assert asset.rendition_requested_at is None


def test_low_disk_and_lost_dispatch(source, django_capture_on_commit_callbacks):
    """Do not probe on low space. The sweep retries a missed send."""
    asset = change_asset(source.pk, playable_on_mobile=True)
    with (
        patch("events.renditions.shutil.disk_usage", return_value=SimpleNamespace(free=29, total=100)),
        patch("events.renditions.inspect_or_fail") as probe,
    ):
        generate_renditions(asset.pk, asset.media_version)
        probe.assert_not_called()
    with patch.object(generate_renditions, "delay") as send, django_capture_on_commit_callbacks(execute=True):
        call_command("backfill_renditions", dry_run=True)
        with transaction.atomic():
            call_command("backfill_renditions")
            transaction.set_rollback(True)
    send.assert_not_called()
    VideoAsset.objects.filter(pk=asset.pk).update(rendition_requested_at=timezone.now() - timedelta(hours=2))
    with patch.object(generate_renditions, "delay") as send:
        recover_media_work()
        send.assert_called_once_with(asset.pk, asset.media_version)


def test_backfill_order_and_posters(source, django_capture_on_commit_callbacks):
    """Historical sources are queued newest first and poster-only backfill skips missing images."""
    first = change_asset(source.pk, playable_on_mobile=True, thumbnail="first.png")
    second = change_asset(attach_file(VideoAssetFactory()).pk, playable_on_mobile=True)
    with patch.object(generate_renditions, "delay") as send, django_capture_on_commit_callbacks(execute=True):
        call_command("backfill_renditions", batch=1, sleep=0)
    assert [args.args[0] for args in send.call_args_list] == [second.pk, first.pk]
    with (
        patch("events.tasks.generate_thumbnails.delay") as posters,
        django_capture_on_commit_callbacks(execute=True),
    ):
        call_command("backfill_thumbnails")
    posters.assert_called_once_with(first.pk)


@pytest.mark.parametrize(
    "height,labels", [(480, ["original"]), (1080, ["original", "540p", "720p"]), (2160, ["540p", "720p"])]
)
def test_source_height_boundaries(source, height, labels):
    """The ladder never upscales or offers an oversized original."""
    asset = change_asset(source.pk, playable_on_mobile=True)
    details = {
        "compatible": True,
        "readable": True,
        "duration": asset.duration,
        "duration_seconds": asset.duration,
        "height": height,
    }
    with (
        patch("events.renditions.inspect_or_fail", return_value=details),
        patch("events.renditions.claim_variant", return_value=None) as claim,
    ):
        generate_renditions(asset.pk, asset.media_version)
    assert [args.args[1] for args in claim.call_args_list] == labels


@pytest.mark.django_db(transaction=True)
def test_replace_during_conversion(source):
    """Replacement while encoding wins without a lock wait or stale publication."""
    asset = change_asset(source.pk, playable_on_mobile=True)
    details = {
        "compatible": True,
        "readable": True,
        "duration": asset.duration,
        "duration_seconds": asset.duration,
        "height": 540,
    }

    def replace(_source, output, _info, _row):
        assert not transaction.get_connection().in_atomic_block
        output.write_bytes(b"superseded")
        change_asset(asset.pk, captions_file="new.vtt")

    with (
        patch("events.renditions.inspect_or_fail", return_value=details),
        patch("events.renditions.encode_variant", side_effect=replace),
    ):
        generate_renditions(asset.pk, asset.media_version)
    assert asset.renditions.get(status="RETIRED").label == "540p"
    assert asset.renditions.get(status="READY").media_version == asset.media_version + 1
    assert not list(Path(MediaRendition.file.field.storage.location).glob("*.mp4"))
