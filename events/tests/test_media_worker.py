import fcntl
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import OperationalError, connection, connections, transaction
from django.utils import timezone

from events.factories import VideoAssetFactory
from events.media import audit, reconcile_conversion, retry_cleanup
from events.models import Event, VideoAsset
from events.services.eligibility import change_asset
from events.tasks import fail_stale_uploads, normalise_upload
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

    def convert(path, output, **_kwargs):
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

    def replace_with_shorter_file(_source, output, **_kwargs):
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


def age_upload(asset, settings):
    """Put a delivery past the sweep deadline without slowing down the test."""
    stale = timezone.now() - timedelta(seconds=settings.VIDEO_TRANSCODE_TIMEOUT_SECONDS, hours=2)
    VideoAsset.objects.filter(pk=asset.pk).update(conversion_started_at=stale)


@pytest.mark.django_db
@pytest.mark.usefixtures("media_storage")
def test_queue_wait_does_not_age_conversion(settings):
    """Even a day behind the backfill leaves the whole processing window available."""
    asset = VideoAssetFactory(video_file=SimpleUploadedFile("source.mp4", b"video"))
    VideoAsset.objects.filter(pk=asset.pk).update(modified=timezone.now() - timedelta(days=1))
    assert fail_stale_uploads() == 0
    start = timezone.now()
    with patch("events.tasks.ingest_source"):
        normalise_upload(asset.pk)
    asset.refresh_from_db()
    assert asset.conversion_started_at >= start
    assert fail_stale_uploads() == 0
    age_upload(asset, settings)
    change_asset(asset.pk, video_file="replacement.mp4")
    asset.refresh_from_db()
    assert asset.conversion_started_at is None and fail_stale_uploads() == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("mock_mp4_layout")
@pytest.mark.parametrize("committed", [True, False])
@pytest.mark.parametrize("outage", [True, False])
def test_retry_recovers_after_settlement_error(media_storage, committed, outage):
    """Drop the underlying connection before or after commit, optionally losing the cleanup query too."""
    asset = VideoAssetFactory(video_file=SimpleUploadedFile("source.avi", b"video"))
    assert normalise_upload.acks_late and normalise_upload.reject_on_worker_lost

    def settle(pk, **kwargs):
        if publish.call_count == 1:
            if committed:
                change_asset(pk, **kwargs)
            connection.connection.close()
            raise OperationalError("database restarted")
        return change_asset(pk, **kwargs)

    failure = OperationalError("database still unavailable") if outage else None
    with (
        patch("events.media.ffmpeg", fake_ffmpeg(60)),
        patch(
            "events.media.make_web_playable",
            side_effect=lambda src, dest, **_kwargs: dest.write_bytes(src.read_bytes()),
        ),
        patch("events.media.change_asset", side_effect=settle) as publish,
        patch("events.media.reconcile_conversion", wraps=reconcile_conversion, side_effect=failure),
        patch.object(retry_cleanup, "apply_async") as cleanup,
    ):
        result = normalise_upload.apply(args=[asset.pk])
    if outage:
        cleanup.assert_called_once()
        assert retry_cleanup.apply(args=cleanup.call_args.kwargs["args"]).successful()
    else:
        cleanup.assert_not_called()
    asset.refresh_from_db()
    assert list((media_storage / "video_file").iterdir()) == [Path(asset.video_file.path)]
    assert asset.video_file.name.endswith(".mp4")
    assert result.successful() and publish.call_count == (1 if committed else 2)
    assert asset.status == "READY" and asset.playable_on_mobile
    assert list((media_storage / "thumbnail").iterdir()) == [Path(asset.thumbnail.path)]


@pytest.mark.django_db
@pytest.mark.usefixtures("media_storage")
def test_exhausted_upload_retries_are_swept(settings):
    """A persistent database outage stops retrying and the next healthy sweep settles the timeout."""
    asset = VideoAssetFactory(video_file=SimpleUploadedFile("source.mp4", b"video"))
    with patch("events.tasks.ingest_source", side_effect=OperationalError("database unavailable")) as ingest:
        assert normalise_upload.apply(args=[asset.pk]).failed()
    assert ingest.call_count == 4
    assert fail_stale_uploads() == 0
    age_upload(asset, settings)
    assert settings.CELERY_BEAT_SCHEDULE["fail-stale-uploads"]["task"] == fail_stale_uploads.name
    assert fail_stale_uploads() == 1
    asset.refresh_from_db()
    assert asset.status == "FAILED" and not asset.playable_on_mobile
    assert fail_stale_uploads() == 0


@pytest.mark.django_db
@pytest.mark.usefixtures("media_storage")
def test_live_upload_survives_redelivery_and_sweep(settings):
    """Only a worker holding the file lock may process a live source."""
    asset = VideoAssetFactory(video_file=SimpleUploadedFile("source.mp4", b"video"))
    age_upload(asset, settings)
    with open(asset.video_file.path, "rb") as worker, patch("events.tasks.ingest_source") as ingest:
        fcntl.flock(worker, fcntl.LOCK_EX)
        normalise_upload(asset.pk)
        ingest.assert_not_called()
        assert fail_stale_uploads() == 0
    assert fail_stale_uploads() == 1


@pytest.mark.django_db
def test_sweep_rechecks_stale_snapshot(settings):
    """An import that settled after the scan keeps its new processing window."""
    asset = VideoAssetFactory(status="PROCESSING")
    age_upload(asset, settings)

    def resume(pk, **kwargs):
        change_asset(pk, video_file="new.mp4")
        return change_asset(pk, **kwargs)

    with patch("events.tasks.change_asset", side_effect=resume):
        assert fail_stale_uploads() == 0
    asset.refresh_from_db()
    assert asset.status == "PROCESSING" and asset.video_file.name == "new.mp4"


@pytest.mark.django_db
@pytest.mark.usefixtures("media_storage")
@pytest.mark.parametrize("error", [PermissionError, OSError])
def test_sweep_settles_unreadable_source(settings, error):
    """An open failure is retryable until the worker's stale deadline."""
    asset = VideoAssetFactory(video_file=SimpleUploadedFile("source.mp4", b"video"))
    with patch("events.v1.uploads.open", side_effect=error) as attempt:
        assert normalise_upload.apply(args=[asset.pk]).failed()
        assert attempt.call_count == 4
        assert fail_stale_uploads() == 0
        age_upload(asset, settings)
        assert fail_stale_uploads() == 1
    asset.refresh_from_db()
    assert asset.status == "FAILED"


@needs_ffmpeg
@pytest.mark.django_db
def test_conversion_ignores_trailing_subtitle(media_storage):
    """A subtitle ending at eight seconds must not extend the five seconds of selected media."""
    folder = media_storage / "video_file"
    folder.mkdir()
    source = folder / "subtitled.mkv"
    subtitle = media_storage / "cue.srt"
    subtitle.write_text("1\n00:00:04,000 --> 00:00:08,000\nLast line\n", encoding="utf-8")
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=25:duration=5",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=5", "-i", str(subtitle),
         "-c:v", "mpeg4", "-c:a", "pcm_s16le", "-c:s", "srt", str(source)],
        check=True,
    )
    assert probe_duration(source) == 8
    asset = VideoAssetFactory(video_file=source.name, status="PROCESSING")
    normalise_upload(asset.pk)
    asset.refresh_from_db()
    assert asset.status == "READY" and asset.duration == 5
    assert audit(asset, dry_run=True)[0]


@pytest.mark.parametrize(
    "name, priority",
    [("normalise_upload", 0), ("generate_thumbnails", 0), ("generate_renditions", 9), ("generate_hls", 9)],
)
def test_media_priority(name, priority):
    """Check resolved Celery routes, including producers that explicitly select the media queue."""
    app = normalise_upload.app
    task = app.tasks[f"events.tasks.{name}"]
    options = {"queue": "media"} if name in ("normalise_upload", "generate_hls") else {}
    route = app.amqp.router.route(options, task.name)
    assert route["queue"].name == "media"
    assert route["priority"] == priority
    assert task.acks_late
