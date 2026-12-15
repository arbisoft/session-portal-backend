"""Generate and walk a real multi-resolution fMP4 package."""

# pylint: disable=redefined-outer-name,unused-import
import os
import re
import shutil
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from rest_framework.test import APIClient

from django.core.files.storage import FileSystemStorage
from django.utils import timezone

from events.factories import EventFactory, VideoAssetFactory
from events.grants import sign_grant, verify
from events.models import HlsPackage, VideoAsset
from events.services.eligibility import change_asset
from events.services.hls import MASTER, Status, enqueue, published
from events.services.hls_lifecycle import GRANT_GRACE, MAX_FAILURES
from events.tasks import generate_hls, prune_hls
from events.tests.test_downloads import PROXY_TIMEOUT, proxy, unused_tcp_port
from events.tests.test_mobile import OBJECT, catalog
from events.tests.test_progress import web_client
from events.tests.test_transcoding import encode_mobile_mp4, needs_ffmpeg
from events.tests.test_video_stream import body
from users.models import DeviceSession, MobileAppConfig, default_flags

pytestmark = pytest.mark.django_db
PLAY = OBJECT + "playback/"
HEADERS = {"HTTP_X_APP_VERSION": "1.1.0", "HTTP_X_PLATFORM": "ios"}


@pytest.fixture
def package(catalog, settings, tmp_path, monkeypatch):
    """Enable 1.1 on a controlled media volume."""
    settings.MEDIA_ROOT = tmp_path
    settings.MEDIA_SERVE_MODE = "xaccel"
    monkeypatch.setattr("events.services.hls.shutil.disk_usage", lambda _: SimpleNamespace(total=100, free=30))
    monkeypatch.setattr(VideoAsset.captions_file.field, "storage", FileSystemStorage(location=tmp_path))
    MobileAppConfig.objects.create(platform="ios", flags={**default_flags(), "hls": True})
    return catalog


def links(response):
    """Read all absolute references including quoted attributes."""
    assert response["Content-Type"] == "application/vnd.apple.mpegurl"
    assert response["Access-Control-Allow-Origin"] == "*"
    assert response["Cache-Control"] == "private, no-store"
    return re.findall(r'https://[^"\s]+', response.content.decode())


@needs_ffmpeg
def test_real_package(package, tmp_path, django_capture_on_commit_callbacks):
    """First play is MP4. The same grant covers only the published object inventory."""
    client, asset = package
    encode_mobile_mp4(asset.video_file.path, "960x540")
    (tmp_path / "cue.vtt").write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello\n", encoding="utf-8")
    asset = change_asset(asset.pk, duration=2, captions_file="cue.vtt")
    with patch.object(generate_hls, "apply_async") as queued, django_capture_on_commit_callbacks(execute=True):
        assert client.get(PLAY, **HEADERS).data["hls"] is None
        assert client.get(PLAY, **HEADERS).data["stream"]["type"] == "mp4"
    queued.assert_called_once_with(args=[asset.pk, asset.media_version], queue="media")
    generate_hls(asset.pk, asset.media_version)
    assert HlsPackage.objects.get().inventory == {"en": 1, "360": 1, "540": 1}
    assert client.get(PLAY, HTTP_X_APP_VERSION="1.0.0", HTTP_X_PLATFORM="ios").data["hls"] is None
    url = client.get(PLAY, **HEADERS).data["hls"]["url"]
    receiver = APIClient()
    assert client.get(url).status_code == receiver.get(url + "&dt=x").status_code == 401
    assert receiver.get(url.replace("hls/master.m3u8", "stream/")).status_code == 401
    segment = inspect_links(receiver, url, asset)
    future = timezone.now() + timedelta(hours=3)
    with patch("events.grants.timezone.now", return_value=future):
        assert receiver.get(segment).data["code"] == "stream_token_expired"
    MobileAppConfig.objects.update(flags=default_flags())
    assert receiver.get(segment).status_code == 404
    MobileAppConfig.objects.update(flags={**default_flags(), "hls": True})
    DeviceSession.objects.update(revoked_at=timezone.now())
    assert receiver.get(segment).status_code == 401


def inspect_links(receiver, url, asset):
    """Walk all child routes with the same tree grant."""
    sub, low, high = links(receiver.get(url))
    assert "/v/540.m3u8?" in high and "/v/360.m3u8?" in low
    init, segment = links(receiver.get(low))
    (cue,) = links(receiver.get(sub))
    for child in (sub, low, high, init, segment, cue):
        assert child.split("?")[1] == url.split("?")[1]
        assert receiver.options(child).status_code == 204
        assert receiver.head(child)["Access-Control-Allow-Origin"] == "*"
    cues = body(receiver.get(cue)).splitlines()
    assert b"Hello" in cues
    assert b"X-TIMESTAMP-MAP=MPEGTS:0,LOCAL:00:00:00.000" in cues
    assert b"ftyp" in body(receiver.get(init))
    assert b"moof" in body(receiver.get(segment))
    accelerated = receiver.get(segment, HTTP_X_ACCEL_CAPABLE="1")
    assert accelerated["Content-Type"] == "video/iso.segment"
    assert (
        accelerated["X-Accel-Redirect"] == f"/_protected/media_cors/hls/{asset.pk}/{asset.media_version}/360/0.m4s"
    )
    assert receiver.get(segment.replace("/0.m4s", "/1.m4s")).status_code == 404
    assert receiver.get(high.replace("540", "1080", 1)).status_code == 404
    assert receiver.get(cue.replace("en/0", "fr/0")).status_code == 404
    with patch("events.grants.sign", side_effect=AssertionError("signature was not cached")):
        assert receiver.head(segment).status_code == 200
    return segment


def test_limits_and_lost_version(package, monkeypatch):
    """Never enqueue a full backfill or publish a stale or incomplete encode."""
    _, asset = package
    monkeypatch.setattr("events.services.hls.shutil.disk_usage", lambda _: SimpleNamespace(total=100, free=29))
    published(asset.event_id)
    assert not HlsPackage.objects.exists()
    monkeypatch.setattr("events.services.hls.shutil.disk_usage", lambda _: SimpleNamespace(total=100, free=50))
    HlsPackage.objects.bulk_create(
        [HlsPackage(asset=asset, media_version=v, status=Status.PENDING) for v in range(10, 30)]
    )
    enqueue(asset.pk, asset.media_version)
    assert HlsPackage.objects.count() == 20
    HlsPackage.objects.all().delete()
    published(asset.event_id)
    assert HlsPackage.objects.get().status == Status.PENDING
    with patch("events.services.hls.package_files", side_effect=ValueError), pytest.raises(ValueError):
        generate_hls(asset.pk, asset.media_version)
    assert HlsPackage.objects.get().status == Status.FAILED
    enqueue(asset.pk, asset.media_version)
    change_asset(asset.pk, captions_file="replacement.vtt")
    generate_hls(asset.pk, asset.media_version)
    assert HlsPackage.objects.get().status == Status.RETIRED


def test_publication_policy(package, django_capture_on_commit_callbacks):
    """Publishing an eligible new event queues a package. Auditing historical events leaves them lazy."""

    _, asset = package
    with patch.object(generate_hls, "apply_async") as queued, django_capture_on_commit_callbacks(execute=True):
        for historical in (True, False):
            candidate = VideoAssetFactory(
                event=EventFactory(publication_suppressed=historical), video_file=asset.video_file.name
            )
            change_asset(candidate.pk, playable_on_mobile=True)
            assert not queued.called
    queued.assert_called_once_with(args=[candidate.pk, candidate.media_version], queue="media")


def test_web_and_unbound_grants(package):
    """A valid web token or a signed null session cannot authorize any part of the tree."""
    client, asset = package
    HlsPackage.objects.create(
        asset=asset, media_version=asset.media_version, status=Status.READY, inventory={"360": 1}
    )
    web = web_client()
    assert web.get(PLAY).data["hls"] is None
    url = client.get(PLAY, **HEADERS).data["hls"]["url"]
    grant = verify(url.split("?st=")[1], "hls", MASTER)
    for route in (MASTER, "hls/s/360/0.m4s"):
        assert web.get(OBJECT + route).status_code == 401
        for principal in ("web", "mobile"):
            token = sign_grant({**grant, "client": principal, "session": None})
            assert APIClient().get(OBJECT + route + "?st=" + token).status_code == 401


@pytest.mark.parametrize("reason", ["version", "detach", "uncertified", "archive", "delete"])
def test_grace_period(package, tmp_path, reason):
    """Retirement retains the old path even when the asset itself is gone."""
    _, asset = package
    job = HlsPackage.objects.create(asset=asset, media_version=asset.media_version, status=Status.READY)
    tree = tmp_path / "hls" / str(asset.pk) / str(asset.media_version)
    tree.mkdir(parents=True)
    (tree / "master.m3u8").write_text("test", encoding="utf-8")
    if reason == "version":
        asset = change_asset(asset.pk, captions_file="new.vtt")
        assert not HlsPackage.objects.filter(asset=asset, media_version=asset.media_version).exists()
    elif reason == "detach":
        change_asset(asset.pk, event_id=None)
    elif reason == "uncertified":
        change_asset(asset.pk, playable_on_mobile=False)
    elif reason == "archive":
        asset.event.status = "ARCHIVED"
        asset.event.save()
    else:
        asset.delete()
    job.refresh_from_db()
    assert job.status == Status.RETIRED and job.retired_at
    assert str(job.retired_asset_id) == tree.parent.name
    with patch("events.services.hls_lifecycle.timezone.now", return_value=job.retired_at + timedelta(hours=6)):
        prune_hls()
    assert tree.exists()
    with patch("events.services.hls_lifecycle.timezone.now", return_value=job.retired_at + GRANT_GRACE + timedelta(1)):
        prune_hls()
        prune_hls()
    assert not tree.exists() and not HlsPackage.objects.exists()


def test_settlement_and_missing_tree(package, tmp_path):
    """A later settlement also retires legacy rows, even if their files are already gone."""
    _, asset = package
    asset = change_asset(asset.pk, captions_file="new.vtt")
    old = HlsPackage.objects.create(asset=asset, media_version=asset.media_version - 1, status=Status.READY)
    enqueue(asset.pk, asset.media_version)
    with patch("events.services.hls.package_files", return_value={"360": 1}):
        generate_hls(asset.pk, asset.media_version)
    old.refresh_from_db()
    assert old.status == Status.RETIRED
    HlsPackage.objects.filter(pk=old.pk).update(retired_at=timezone.now() - timedelta(days=1))
    prune_hls()
    assert HlsPackage.objects.get().status == Status.READY
    assert (tmp_path / "hls" / str(asset.pk) / str(asset.media_version)).exists()


def test_backoff_and_workdir_cleanup(package, tmp_path):
    """Repeated playback cannot immediately retry or resurrect an exhausted encode."""
    _, asset = package
    with patch("events.services.hls_lifecycle.logger.error") as alert:
        for attempt in range(1, MAX_FAILURES + 1):
            enqueue(asset.pk, asset.media_version)
            with patch("events.services.hls.package_files", side_effect=ValueError), pytest.raises(ValueError):
                generate_hls(asset.pk, asset.media_version)
            job = HlsPackage.objects.get()
            assert job.attempts == attempt and job.last_failed_at
            enqueue(asset.pk, asset.media_version)
            assert HlsPackage.objects.get().status == Status.FAILED
            HlsPackage.objects.update(last_failed_at=timezone.now() - timedelta(days=1))
        enqueue(asset.pk, asset.media_version)
        assert HlsPackage.objects.get().status == Status.FAILED
        alert.assert_called_once()
    root = tmp_path / "hls" / str(asset.pk)
    abandoned = root / "tmp-old"
    abandoned.mkdir()
    os.utime(abandoned, (0, 0))
    recent = root / "tmp-new"
    recent.mkdir()
    (root / "tmp-link").symlink_to(tmp_path, target_is_directory=True)
    prune_hls()
    assert not abandoned.exists() and recent.exists() and (root / "tmp-link").is_symlink()


def test_no_package_to_retire(package):
    """Replacing an unencoded recording requires no cleanup record."""
    _, asset = package
    change_asset(asset.pk, captions_file="new.vtt")
    prune_hls()
    assert not HlsPackage.objects.exists()


@needs_ffmpeg
def test_caption_reuses_ladder(package, tmp_path):
    """Even successive edits delayed beyond cleanup grace share the same video bytes."""
    _, asset = package
    encode_mobile_mp4(asset.video_file.path, "960x540")
    asset = change_asset(asset.pk, duration=2)
    enqueue(asset.pk, asset.media_version)
    generate_hls(asset.pk, asset.media_version)
    root = tmp_path / "hls" / str(asset.pk)
    first = root / str(asset.media_version)
    (tmp_path / "cue.vtt").write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nNew cue\n", encoding="utf-8")
    asset = change_asset(asset.pk, captions_file="superseded.vtt")
    asset = change_asset(asset.pk, captions_file="cue.vtt")
    HlsPackage.objects.update(retired_at=timezone.now() - timedelta(days=1))
    prune_hls()
    with patch("events.services.hls.encode_variants", side_effect=AssertionError("unexpected encode")):
        for caption in (True, False):
            if not caption:
                asset = change_asset(asset.pk, captions_file=None)
            enqueue(asset.pk, asset.media_version)
            generate_hls(asset.pk, asset.media_version)
            tree = root / str(asset.media_version)
            assert ("SUBTITLES" in (tree / "master.m3u8").read_text(encoding="utf-8")) == caption
            assert (tree / "sub").exists() == caption
            if caption:
                assert b"New cue" in (tree / "sub/fileSequence0.vtt").read_bytes()
            for height in ("360", "540"):
                for name in ("index.m3u8", "init.mp4", "0.m4s"):
                    assert (tree / height / name).samefile(first / height / name)
    prune_hls()
    assert not first.exists() and (tree / "360/0.m4s").is_file()
    assert HlsPackage.objects.get(status=Status.READY).inventory == {"360": 1, "540": 1}
    replacement = change_asset(asset.pk, video_file="other.mp4", captions_file="cue.vtt", playable_on_mobile=True)
    assert not HlsPackage.objects.filter(asset=asset, reuse_for_version=replacement.media_version).exists()


@needs_ffmpeg
@pytest.mark.skipif(not shutil.which("nginx"), reason="Requires nginx on PATH")
@pytest.mark.django_db(transaction=True)
def test_proxy_hls(package, proxy, settings, tmp_path):
    """Follow the signed playlists through nginx and compare accelerated bytes with ffmpeg output."""
    client, asset = package
    encode_mobile_mp4(asset.video_file.path, "960x540")
    (tmp_path / "cue.vtt").write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello\n", encoding="utf-8")
    asset = change_asset(asset.pk, duration=2, captions_file="cue.vtt")
    enqueue(asset.pk, asset.media_version)
    generate_hls(asset.pk, asset.media_version)
    tree = tmp_path / "hls" / str(asset.pk) / str(asset.media_version)

    def fetch(remote, mime, byte_range=None):
        headers = {"Range": byte_range} if byte_range else {}
        local = remote.replace(settings.PUBLIC_API_ORIGIN, proxy)
        response = requests.get(local, headers=headers, timeout=PROXY_TIMEOUT)
        assert response.status_code == (206 if byte_range else 200)
        assert response.headers["Content-Type"] == mime
        assert response.headers["Access-Control-Allow-Origin"] == "*"
        if mime != "application/vnd.apple.mpegurl":
            assert response.headers["X-Test-HLS-Accelerated"] == "1"
        return response

    def playlist(remote):
        response = fetch(remote, "application/vnd.apple.mpegurl")
        assert response.content.startswith(b"#EXTM3U")
        return re.findall(r'https://[^"\s]+', response.text)

    sub, low = playlist(client.get(PLAY, **HEADERS).data["hls"]["url"])[:2]
    init, segment = playlist(low)
    assert fetch(init, "video/mp4").content == (tree / "360/init.mp4").read_bytes()
    assert fetch(playlist(sub)[0], "text/vtt").content == (tree / "sub/fileSequence0.vtt").read_bytes()
    data = (tree / "360/0.m4s").read_bytes()
    assert fetch(segment, "video/iso.segment").content == data
    partial = fetch(segment, "video/iso.segment", "bytes=4-63")
    assert partial.headers["Content-Range"] == f"bytes 4-63/{len(data)}"
    assert partial.content == data[4:64]
