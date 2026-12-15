"""Pin query budgets on hot mobile event endpoints and media worker tasks."""

import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image
from rest_framework.test import APIClient

from django.contrib.auth.models import Group
from django.utils import timezone

from events import renditions, thumbnails
from events.factories import EventFactory, PlaylistFactory, TagFactory, UserFactory, VideoAssetFactory
from events.media import ingest_source
from events.models import EventPresenter, HlsPackage, MediaRendition, VideoAsset
from events.services.eligibility import change_asset
from users.models import REVIEWERS, MobileAppConfig, UserProfile, default_flags
from users.tests.test_performance import make_mobile_session


def create_playable_event(media_dir, idx, *, review_only=False):
    """Build a published mobile-certified event with taxonomy and thumbnail variants."""
    event = EventFactory(title=f"Perf Talk {idx}", review_only=review_only)
    event.tags.add(TagFactory(name=f"perf-tag-{idx}"))
    event.playlists.add(PlaylistFactory(name=f"perf-pl-{idx}"))
    EventPresenter.objects.create(event=event, user=UserFactory())
    video_name = f"perf_{idx}.mp4"
    (media_dir / "video_file").mkdir(parents=True, exist_ok=True)
    (media_dir / "video_file" / video_name).write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 1024)
    (media_dir / "thumbnail").mkdir(parents=True, exist_ok=True)
    thumb_name = f"perf_thumb_{idx}.jpg"
    Image.new("RGB", (640, 360), color=(20, 40, 60)).save(media_dir / "thumbnail" / thumb_name, "JPEG")
    asset = VideoAssetFactory(
        event=event, video_file=video_name, thumbnail=thumb_name, duration=120, file_size=1040, status="READY"
    )
    asset = change_asset(asset.pk, playable_on_mobile=True)
    thumbnails.generate(asset)
    return event, asset


def create_rendition(asset, label_seed):
    """Create a READY original rendition backed by the asset file."""
    return MediaRendition.objects.create(
        video_asset=asset,
        media_version=asset.media_version,
        kind="mp4",
        label="original",
        height=720,
        bitrate_kbps=2500,
        size_bytes=Path(asset.video_file.path).stat().st_size,
        sha256=str(label_seed) * 64,
        status="READY",
    )


def configure_mobile_settings(settings, tmp_path):
    """Enable protected media, downloads, HLS and progress for budget tests."""
    settings.PROTECTED_MEDIA = True
    settings.MEDIA_GRANT_KEYS = {"k1": "test-grant-key-1234567890"}
    settings.MOBILE_REPLAY_KEY = b"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
    settings.PROGRESS_COLLECTION_ENABLED = True
    settings.MEDIA_ROOT = tmp_path
    MobileAppConfig.objects.create(
        platform="ios",
        flags={**default_flags(), "downloads": True, "hls": True, "follows": True, "continue_watching": True},
    )


@pytest.mark.django_db
def test_catalog_and_search_query_budget(media_storage, settings, tmp_path, django_assert_num_queries):
    """Catalog feed and search stay at O(1) queries regardless of page size and cache poster readiness."""
    configure_mobile_settings(settings, tmp_path)
    client = make_mobile_session(UserFactory())[0]
    create_playable_event(media_storage, 0)
    client.get("/api/v1/app-config/?platform=ios&version=1.2.0")

    with django_assert_num_queries(7):
        assert client.get("/api/v1/events/all/").data["count"] == 1
    with django_assert_num_queries(7):
        assert client.get("/api/v1/events/all/?search=Perf").data["count"] == 1

    for idx in range(1, 5):
        create_playable_event(media_storage, idx)

    with django_assert_num_queries(7):
        response = client.get("/api/v1/events/all/")
    assert response.status_code == 200 and response.data["count"] == 5

    with django_assert_num_queries(7):
        search = client.get("/api/v1/events/all/?search=Perf")
    assert search.status_code == 200 and search.data["count"] == 5

    storage = VideoAsset.thumbnail.field.storage
    with patch.object(storage, "exists", wraps=storage.exists) as exists_check:
        assert client.get("/api/v1/events/all/").status_code == 200
        exists_check.assert_not_called()


@pytest.mark.django_db
def test_reviewer_catalog_query_budget(media_storage, settings, tmp_path, django_assert_num_queries):
    """Reviewer catalog requests check group membership once instead of per thumbnail URL."""
    configure_mobile_settings(settings, tmp_path)
    settings.REVIEW_ENVIRONMENT = True
    group, _ = Group.objects.get_or_create(name=REVIEWERS)
    reviewer = UserFactory()
    reviewer.groups.add(group)
    UserProfile.objects.create(user=reviewer, reviewer_expires_at=timezone.now() + timedelta(days=10))
    client = make_mobile_session(reviewer, reviewer=True)[0]
    create_playable_event(media_storage, 0, review_only=True)
    client.get("/api/v1/app-config/?platform=ios&version=1.2.0")

    with django_assert_num_queries(8):
        assert client.get("/api/v1/events/all/").data["count"] == 1

    for idx in range(1, 5):
        create_playable_event(media_storage, idx, review_only=True)

    with django_assert_num_queries(8):
        response = client.get("/api/v1/events/all/")
    assert response.status_code == 200 and response.data["count"] == 5


@pytest.mark.django_db
def test_detail_playback_hls_and_taxonomy_budgets(media_storage, settings, tmp_path, django_assert_num_queries):
    """Detail, playback, HLS segments and taxonomy endpoints keep tight query budgets."""
    configure_mobile_settings(settings, tmp_path)
    client = make_mobile_session(UserFactory())[0]
    event, asset = create_playable_event(media_storage, 0)
    hls_dir = tmp_path / "hls" / str(asset.pk) / str(asset.media_version) / "360"
    hls_dir.mkdir(parents=True, exist_ok=True)
    (hls_dir.parent / "master.m3u8").write_text("#EXTM3U\n360/index.m3u8\n", encoding="utf-8")
    (hls_dir / "index.m3u8").write_text('#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n0.m4s\n#EXT-X-ENDLIST\n', encoding="utf-8")
    (hls_dir / "init.mp4").write_bytes(b"ftyp" + b"\x00" * 32)
    (hls_dir / "0.m4s").write_bytes(b"moof" + b"\x00" * 32)
    HlsPackage.objects.create(asset=asset, media_version=asset.media_version, status="READY", inventory={"360": 1})
    client.get("/api/v1/app-config/?platform=ios&version=1.2.0")

    with django_assert_num_queries(7):
        assert client.get(f"/api/v1/events/videoasset/{event.slug}/").status_code == 200
    with django_assert_num_queries(7):
        play = client.get(f"/api/v1/events/videoasset/{event.slug}/playback/")
    assert play.status_code == 200

    anon = APIClient()
    hls_url = play.data["hls"]["url"].replace(settings.PUBLIC_API_ORIGIN, "")
    with django_assert_num_queries(5):
        assert anon.get(hls_url).status_code == 200
    with django_assert_num_queries(5):
        assert anon.get(hls_url.replace("master.m3u8", "s/360/0.m4s")).status_code == 200

    with django_assert_num_queries(2):
        assert client.get("/api/v1/events/tags/").status_code == 200
    with django_assert_num_queries(2):
        assert client.get("/api/v1/events/playlists/").status_code == 200


@pytest.mark.django_db
def test_download_transfer_query_budgets(media_storage, settings, tmp_path, django_assert_num_queries):
    """Download options, replay, URL renewal and file delivery stay tightly bounded."""
    configure_mobile_settings(settings, tmp_path)
    client = make_mobile_session(UserFactory())[0]
    event, asset = create_playable_event(media_storage, 0)
    rendition = create_rendition(asset, 0)
    client.get("/api/v1/app-config/?platform=ios&version=1.2.0")

    with django_assert_num_queries(5):
        assert client.get(f"/api/v1/events/videoasset/{event.slug}/download-options/").status_code == 200

    payload = {"transfer_id": str(uuid.uuid4()), "event_id": event.pk, "rendition_id": rendition.pk}
    issued = client.post("/api/v1/me/downloads/", payload, format="json")
    assert issued.status_code == 201
    with django_assert_num_queries(15):
        assert client.post("/api/v1/me/downloads/", payload, format="json").status_code == 200

    license_id = issued.data["license_id"]
    with django_assert_num_queries(7):
        assert client.post(f"/api/v1/me/downloads/{license_id}/renew-url/").status_code == 200

    dl_url = issued.data["url"].replace(settings.PUBLIC_API_ORIGIN, "")
    with django_assert_num_queries(2):
        assert APIClient().get(dl_url).status_code == 200


@pytest.mark.django_db
def test_download_validate_query_budgets(media_storage, settings, tmp_path, django_assert_num_queries):
    """Batch license validation skips taxonomy prefetches unless metadata changed."""
    configure_mobile_settings(settings, tmp_path)
    client = make_mobile_session(UserFactory())[0]
    issued = []
    for idx in range(3):
        event, asset = create_playable_event(media_storage, idx)
        rendition = create_rendition(asset, idx)
        resp = client.post(
            "/api/v1/me/downloads/",
            {"transfer_id": str(uuid.uuid4()), "event_id": event.pk, "rendition_id": rendition.pk},
            format="json",
        )
        assert resp.status_code == 201
        issued.append(resp)
    client.get("/api/v1/app-config/?platform=ios&version=1.2.0")

    valid_body = [
        {
            "license_id": r.data["license_id"],
            "event_id": r.data["event"]["id"],
            "media_version": r.data["media_version"],
            "modified": r.data["event"]["modified"],
        }
        for r in issued
    ]
    validate_url = "/api/v1/me/downloads/validate/"
    with django_assert_num_queries(9):
        assert client.post(validate_url, {"licenses": valid_body[:1]}, format="json").status_code == 200
    with django_assert_num_queries(9):
        assert client.post(validate_url, {"licenses": valid_body}, format="json").status_code == 200

    stale_body = [{**entry, "modified": "2020-01-01T00:00:00Z"} for entry in valid_body]
    with django_assert_num_queries(12):
        updated = client.post(validate_url, {"licenses": stale_body}, format="json")
    assert updated.status_code == 200 and all(row["status"] == "updated" for row in updated.data["results"])


@pytest.mark.django_db
@pytest.mark.usefixtures("mock_mp4_layout")
def test_ingest_source_probes_once(media_storage):
    """Transcoding reuses the initial conversion plan without running ffprobe a second time."""
    folder = media_storage / "video_file"
    folder.mkdir(parents=True, exist_ok=True)
    source = folder / "legacy.avi"
    source.write_bytes(b"avi-bytes")
    asset = VideoAssetFactory(video_file=source.name, status="PROCESSING")

    source_probe = {
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "mpeg4", "pix_fmt": "yuv420p", "height": 720},
            {"index": 1, "codec_type": "audio", "codec_name": "mp3"},
        ],
        "format": {"format_name": "avi", "duration": "60.0"},
    }
    output_probe = {
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "height": 720},
            {"index": 1, "codec_type": "audio", "codec_name": "aac"},
        ],
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "60.0"},
    }
    probed = []

    def fake_probe(path):
        probed.append(str(path))
        return output_probe if str(path).endswith(".mp4") else source_probe

    def fake_run(command, **_kwargs):
        Path(command[-1]).write_bytes(b"mp4-bytes")

    with (
        patch("events.media.ffmpeg.probe", side_effect=fake_probe),
        patch("events.v1.transcoding.subprocess.run", side_effect=fake_run),
        patch("events.media.thumbnail", return_value=""),
    ):
        updated = ingest_source(asset, source)
    assert updated.status == "READY" and updated.playable_on_mobile
    assert probed == [str(source), str(folder / "legacy.mp4")]


@pytest.mark.django_db
def test_rendition_retry_probes_once(media_storage):
    """Retrying a partially completed rendition ladder reuses its initial probe."""
    folder = media_storage / "video_file"
    folder.mkdir(parents=True, exist_ok=True)
    source = folder / "talk.mp4"
    source.write_bytes(b"0" * 1024)
    asset = VideoAssetFactory(video_file=source.name, duration=60, status="READY")
    asset = change_asset(asset.pk, playable_on_mobile=True)
    create_rendition(asset, "a")
    probe_result = {
        "compatible": True,
        "duration": 60,
        "duration_seconds": 60.0,
        "height": 720,
        "video_index": 0,
        "audio_index": 1,
    }
    with (
        patch("events.renditions.shutil.disk_usage", return_value=SimpleNamespace(free=80, total=100)),
        patch("events.renditions.inspect_or_fail", return_value=probe_result) as inspect_mock,
        patch("events.renditions.readable", return_value=True) as decode_mock,
        patch("events.renditions.claim_variant", return_value=None),
    ):
        renditions.generate(asset)
    inspect_mock.assert_called_once_with(source)
    decode_mock.assert_called_once_with(source)
