"""Exercise the media queue on real files and recover interrupted work."""

# pylint: disable=redefined-outer-name
import subprocess
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, patch

import pytest

from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone

from events.factories import VideoAssetFactory
from events.media import ingest_source
from events.models import MediaRendition, VideoAsset
from events.renditions import claim_variant, digest
from events.services.eligibility import change_asset
from events.tasks import generate_renditions, generate_thumbnails, recover_media_work
from events.tests.test_transcoding import codecs, encode_mobile_mp4, needs_ffmpeg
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
    encode_mobile_mp4(asset.video_file.path, size)
    return ingest_source(asset, asset.video_file.path)


@needs_ffmpeg
def test_generate_and_retire(source, django_capture_on_commit_callbacks):
    """Only complete files are offered. Original never owns a copy."""
    with patch.object(generate_renditions, "delay") as send, django_capture_on_commit_callbacks(execute=True):
        asset = prepare(source)
        send.assert_not_called()
    send.assert_called_once_with(asset.pk, asset.media_version, ANY)
    generate_renditions(asset.pk, asset.media_version)
    rows = asset.renditions.all()
    assert set(rows.values_list("label", flat=True)) == {"540p", "720p", "original"}
    for row in rows:
        path = Path(row.source_file.path)
        assert row.status == "READY" and row.sha256 == digest(path) and row.size_bytes == path.stat().st_size
        assert codecs(path)["height"] == row.height
    assert not rows.get(label="original").file
    with patch("events.media.readable") as decode, patch("events.renditions.digest") as hashing:
        generate_renditions(asset.pk, asset.media_version)
        call_command("backfill_renditions")
        generate_renditions(asset.pk, asset.media_version)
        decode.assert_not_called()
        hashing.assert_not_called()
        asset.refresh_from_db()
        assert asset.rendition_requested_at is None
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
    VideoAsset.objects.filter(pk=asset.pk).update(rendition_requested_at=timezone.now())
    with conversion_claim(asset.video_file.path):
        generate_renditions(asset.pk, asset.media_version)
    assert asset.renditions.filter(status="PROCESSING").exists()
    generate_renditions(asset.pk, asset.media_version)
    assert asset.renditions.filter(status="READY").count() == 2
    asset.refresh_from_db()
    assert asset.rendition_requested_at is None


@pytest.fixture
def partial_ladder(source):
    """Simulate an interrupted encode after publishing the original."""
    asset = change_asset(source.pk, playable_on_mobile=True)
    asset.renditions.create(
        media_version=asset.media_version, kind="mp4", label="original", height=540, bitrate_kbps=1200, status="READY"
    )
    claim_variant(asset, "540p", 540, 1200)
    return asset


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("ffmpeg", 30), OSError()])
def test_retry_decode_failure(partial_ladder, error):
    """A failed decode retires interrupted work and schedules the normal one-hour retry."""
    asset = partial_ladder
    probe = {"compatible": True, "duration": asset.duration, "duration_seconds": asset.duration, "height": 540}
    now = timezone.now()
    with (
        patch("events.renditions.inspect_or_fail", return_value=probe),
        patch("events.renditions.readable", side_effect=error),
        patch("events.services.eligibility.timezone.now", return_value=now),
    ):
        generate_renditions(asset.pk, asset.media_version)
    asset.refresh_from_db()
    assert dict(asset.renditions.values_list("label", "status")) == {"original": "READY", "540p": "FAILED"}
    assert asset.rendition_status == "PENDING" and asset.rendition_attempts == 1
    assert asset.rendition_requested_at == now + timedelta(hours=1)
    assert asset.rendition_dispatched_at is None


@pytest.mark.parametrize("failure", [{"compatible": False, "error": "OSError"}, {"compatible": True, "height": None}])
def test_retry_after_failed_probe(partial_ladder, failure):
    """A transient metadata failure still gets a full inspection before certification."""
    asset = partial_ladder
    details = {
        "compatible": True,
        "readable": True,
        "duration": asset.duration,
        "duration_seconds": asset.duration,
        "height": 540,
    }
    with (
        patch("events.renditions.inspect_or_fail", side_effect=[failure, details]) as inspect,
        patch("events.renditions.build_variant", return_value=True) as build,
    ):
        generate_renditions(asset.pk, asset.media_version)
    inspect.assert_called_with(Path(asset.video_file.path), decode=True)
    build.assert_called_once_with(ANY, details)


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
        recover_media_work()
        send.assert_called_once_with(asset.pk, asset.media_version, ANY)


def test_backfill_order_and_posters(source, django_capture_on_commit_callbacks):
    """Historical sources are queued newest first and poster-only backfill skips missing images."""
    first = change_asset(source.pk, playable_on_mobile=True, thumbnail="first.png")
    second = change_asset(attach_file(VideoAssetFactory()).pk, playable_on_mobile=True)
    VideoAsset.objects.update(rendition_requested_at=None, thumbnail_requested_at=None)
    with patch.object(generate_renditions, "delay") as send, django_capture_on_commit_callbacks(execute=True):
        call_command("backfill_renditions", batch=1, sleep=0)
        call_command("backfill_renditions", batch=1, sleep=0)
    assert [args.args[0] for args in send.call_args_list] == [second.pk, first.pk]
    with (
        patch("events.tasks.generate_thumbnails.delay") as posters,
        django_capture_on_commit_callbacks(execute=True),
    ):
        call_command("backfill_thumbnails")
    posters.assert_called_once_with(first.pk, ANY)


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


@pytest.mark.parametrize("kind", ["rendition", "thumbnail"])
def test_failure_budget_and_manual_restart(source, kind):
    """Permanent failures back off, alert once, and require an explicit operator retry."""
    asset = change_asset(source.pk, playable_on_mobile=True, thumbnail="bad.jpg")
    if kind == "thumbnail":
        task, args = generate_thumbnails, (asset.pk,)
        failure = patch("events.thumbnails.generate", side_effect=ValueError)
    else:
        task, args = generate_renditions, (asset.pk, asset.media_version)
        failure = patch("events.renditions.inspect_or_fail", return_value={"compatible": False})
    with failure as process, patch("events.services.eligibility.logger") as alert:
        for attempt in range(1, 4):
            start = timezone.now()
            task(*args)
            task(*args)
            asset.refresh_from_db()
            assert process.call_count == getattr(asset, f"{kind}_attempts") == attempt
            requested = getattr(asset, f"{kind}_requested_at")
            if attempt < 3:
                assert requested >= start + timedelta(hours=attempt)
                VideoAsset.objects.filter(pk=asset.pk).update(**{f"{kind}_requested_at": start})
        assert requested is None and getattr(asset, f"{kind}_status") == "FAILED"
        alert.error.assert_called_once_with("Media work exhausted kind=%s asset=%s attempts=%s", kind, asset.pk, 3)
        with patch.object(task, "delay") as send:
            recover_media_work()
            send.assert_not_called()
        call_command(f"backfill_{kind}s")
        asset.refresh_from_db()
        assert getattr(asset, f"{kind}_attempts") == 0 and getattr(asset, f"{kind}_requested_at")


@needs_ffmpeg
def test_bad_variant_stops_after_three_attempts(source):
    """Completed targets survive while the failed encode becomes terminal."""
    asset = prepare(source, size="960x540")
    with patch("events.renditions.encode_variant", side_effect=TranscodeError) as encode_copy:
        for _ in range(3):
            VideoAsset.objects.filter(pk=asset.pk).update(rendition_requested_at=timezone.now())
            generate_renditions(asset.pk, asset.media_version)
        generate_renditions(asset.pk, asset.media_version)
        assert encode_copy.call_count == 3
    asset.refresh_from_db()
    assert asset.rendition_status == "FAILED" and asset.rendition_requested_at is None
    assert asset.renditions.get(label="540p").status == "FAILED"
    assert asset.renditions.get(label="original").status == "READY"


def test_queue_lease_and_stale_delivery(source, django_capture_on_commit_callbacks):
    """A queued backfill survives hourly sweeps and an old message cannot run a replacement."""
    with patch.object(generate_renditions, "delay") as send, django_capture_on_commit_callbacks(execute=True):
        asset = change_asset(source.pk, playable_on_mobile=True)
    args = send.call_args.args
    with patch.object(generate_renditions, "delay") as resend:
        with patch("events.services.eligibility.timezone.now", return_value=timezone.now() + timedelta(hours=4)):
            recover_media_work()
            resend.assert_not_called()
        VideoAsset.objects.filter(pk=asset.pk).update(rendition_dispatched_at=timezone.now() - timedelta(days=2))
        recover_media_work()
        recover_media_work()
        resend.assert_called_once_with(*args)
    change_asset(asset.pk, captions_file="another.vtt")
    with patch("events.renditions.inspect_or_fail") as probe:
        generate_renditions(*args)
        probe.assert_not_called()


def test_failed_send_releases_dispatch(source, django_capture_on_commit_callbacks):
    """An unavailable broker consumes no attempts and leaves work immediately recoverable."""
    with (
        patch.object(generate_renditions, "delay", side_effect=OSError),
        django_capture_on_commit_callbacks(execute=True),
    ):
        asset = change_asset(source.pk, playable_on_mobile=True)
    asset.refresh_from_db()
    assert asset.rendition_requested_at and not asset.rendition_dispatched_at and not asset.rendition_attempts
    with patch.object(generate_renditions, "delay") as send:
        recover_media_work()
        recover_media_work()
        send.assert_called_once_with(asset.pk, asset.media_version, ANY)
