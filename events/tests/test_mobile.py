import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from django.core.management import call_command
from django.utils import timezone

from events.factories import EventFactory, TagFactory, UserFactory, VideoAssetFactory
from events.models import Event, EventSlugAlias, MediaAudit, PublicationCandidate, VideoAsset
from events.queries import ProtectedFieldMutationError
from events.services.eligibility import change_asset
from events.slugs import rename_event
from events.tests.test_transcoding import encode
from events.tests.test_video_stream import attach_file, body
from users.models import DeviceSession, MobileAppConfig
from users.tests.test_mobile import LOGIN, attempt, post, proof, race

pytestmark = pytest.mark.django_db
BASE = "/api/v1/events/"
OBJECT = BASE + "videoasset/talk/"


@pytest.fixture
def catalog(media_storage, monkeypatch):
    monkeypatch.setattr("users.v1.mobile.verify_google_proof", proof)
    pair = post(LOGIN, attempt()).data
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer " + pair["access"], HTTP_X_DEVICE_ID=pair["device"]["device_id"])
    asset = attach_file(VideoAssetFactory(event=EventFactory(title="Talk")))
    return client, change_asset(asset.pk, playable_on_mobile=True)


def test_visibility(catalog):
    client, asset = catalog
    tag = TagFactory()
    asset.event.tags.add(tag)
    for fields in [dict(review_only=True), dict(status="DRAFT"), dict(status="ARCHIVED")]:
        hidden = EventFactory(**fields)
        hidden.tags.add(TagFactory())
        change_asset(VideoAssetFactory(event=hidden, video_file="talk.mp4").pk, playable_on_mobile=True)
        assert client.get(BASE + f"videoasset/{hidden.slug}/").status_code == 404
    assert len(client.get(BASE + "tags/").data) == 1
    result = client.get(BASE + "all/").data
    assert result["count"] == 1
    assert result["results"][0]["tags_detail"] == [{"id": tag.pk, "name": tag.name}]
    assert client.get(BASE + "all/", {"modified_after": timezone.now().isoformat()}).data["count"] == 0
    change_asset(asset.pk, playable_on_mobile=False)
    assert client.get(BASE + "all/").data["count"] == 0
    assert not client.get(BASE + "tags/").data
    detail = client.get(OBJECT)
    assert detail.data["status"] == "PROCESSING"
    assert not detail.data["video_file"] and not detail.data["thumbnail"]
    assert client.get(OBJECT + "playback/").status_code == 404


def test_grant_and_marker(catalog, settings):
    settings.PUBLIC_API_ORIGIN = "https://public.example.org"
    settings.MEDIA_SERVE_MODE = "xaccel"
    client, asset = catalog
    assert client.get(OBJECT + "stream/").status_code == 401
    response = client.get(OBJECT + "playback/")
    assert response.status_code == 200, response.data
    url = response.data["stream"]["url"]
    assert urlsplit(url).netloc == "public.example.org"
    anonymous = APIClient()
    assert client.get(url).status_code == 401
    assert anonymous.get(url + "bad").status_code == 401
    assert anonymous.get(url + "&dt=bad").status_code == 401
    assert anonymous.get(url.replace("stream/", "captions/en.vtt")).status_code == 401
    partial = anonymous.get(url, HTTP_RANGE="bytes=1-4")
    assert partial.status_code == 206 and body(partial) == bytes([1, 2, 3, 4])
    assert partial["Access-Control-Allow-Origin"] == "*"
    miss = anonymous.get(url, HTTP_IF_MATCH='"wrong"')
    assert miss.status_code == 412 and miss.content == b""
    accelerated = anonymous.get(url, HTTP_X_ACCEL_CAPABLE="1")
    assert accelerated["X-Accel-Redirect"] == "/_protected/media_cors/videos/" + asset.video_file.name
    assert accelerated.content == b""
    preflight = anonymous.options(OBJECT + "stream/")
    assert preflight.status_code == 204 and preflight["Access-Control-Allow-Origin"] == "*"
    assert "Access-Control-Allow-Credentials" not in preflight
    DeviceSession.objects.update(revoked_at=timezone.now())
    assert anonymous.get(url).status_code == 401


def test_web_and_epoch_invalidation(catalog, settings):
    _, asset = catalog
    web = APIClient()
    web.credentials(HTTP_AUTHORIZATION="Bearer " + str(RefreshToken.for_user(UserFactory()).access_token))
    settings.MEDIA_SERVE_MODE = "xaccel"
    result = web.get(OBJECT + "stream/", HTTP_X_ACCEL_CAPABLE="1")
    assert result["X-Accel-Redirect"].startswith("/_protected/media/videos/")
    assert "Access-Control-Allow-Origin" not in result
    url = web.get(OBJECT + "playback/").data["stream"]["url"]
    event = asset.event
    event.status = "ARCHIVED"
    event.save()
    assert APIClient().get(url).status_code == 404
    event.status = "PUBLISHED"
    event.save()
    assert APIClient().get(url).status_code == 403
    url = web.get(OBJECT + "playback/").data["stream"]["url"]
    change_asset(asset.pk, event_id=None)
    replacement = change_asset(asset.pk, event_id=event.pk, playable_on_mobile=True)
    assert replacement.association_id != asset.association_id
    assert APIClient().get(url).status_code == 403
    with pytest.raises(ProtectedFieldMutationError):
        VideoAsset.objects.update(status="READY")
    with pytest.raises(ProtectedFieldMutationError):
        Event.objects.bulk_update([event], ["status"])


def test_view_receipt_across_rename(catalog):
    client, asset = catalog
    data = dict(event_id=asset.event_id, operation_id=str(uuid.uuid4()))
    assert client.post(OBJECT + "view/", data, format="json").data["view_count"] == 1
    rename_event(asset.event_id, "Changed")
    assert client.get(OBJECT).data["event"]["slug"] == "changed"
    assert client.post(OBJECT + "view/", data, format="json").data["view_count"] == 1
    asset.refresh_from_db()
    assert asset.view_count == 1


def test_reserved_freeze_and_rollbacks(settings, staff_client):
    settings.EVENT_WRITES_FROZEN = True
    assert staff_client.post(BASE, {}).status_code == 503
    settings.EVENT_WRITES_FROZEN = False
    for title in ["Results", "!!!", "a" * 255]:
        first, second = EventFactory(title=title), EventFactory(title=title)
        assert first.slug != "results" and first.slug != second.slug and len(second.slug) <= 255
    with patch.object(EventSlugAlias, "save", side_effect=RuntimeError), pytest.raises(RuntimeError):
        EventFactory(title="Failed")
    assert not Event.objects.filter(title="Failed").exists()


@pytest.mark.django_db(transaction=True)
def test_serializer_slug_race():
    user = UserFactory(is_staff=True)
    assets = [VideoAssetFactory(event=None, video_file="ready.mp4") for _ in range(2)]

    def create(asset):
        client = APIClient()
        client.force_authenticate(user)
        return client.post(
            BASE,
            dict(title="Same", description="talk", event_time=timezone.now().isoformat(), video_asset_id=asset.pk),
            format="json",
        )

    results = race(*(lambda asset=asset: create(asset) for asset in assets))
    assert [r.status_code for r in results] == [201, 201], [r.data for r in results]
    assert len({r.data["slug"] for r in results}) == 2
    assert EventSlugAlias.objects.filter(kind="canonical", event__isnull=False).count() == 2


def test_audit_and_publication(media_storage):
    folder = media_storage / "video_file"
    folder.mkdir()
    encode(
        folder / "legacy.mp4", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart"
    )
    asset = VideoAssetFactory(event=EventFactory(publication_suppressed=True), video_file="legacy.mp4", duration=2)
    call_command("audit_media", "--dry-run")
    assert not MediaAudit.objects.exists()
    call_command("audit_media")
    asset.refresh_from_db()
    assert asset.playable_on_mobile and not PublicationCandidate.objects.exists()
    Path(asset.video_file.path).write_bytes(b"bad")
    call_command("audit_media")
    asset.refresh_from_db()
    assert not asset.playable_on_mobile
    assert MediaAudit.objects.count() == 2


def test_config_and_exemptions():
    MobileAppConfig.objects.create(platform="ios", min_supported_version="1.10.0")
    client = APIClient()
    client.credentials(HTTP_X_PLATFORM="ios", HTTP_X_APP_VERSION="1.9.0")
    assert client.get(BASE + "all/").status_code == 426
    config = client.get("/api/v1/app-config/?platform=ios&version=1.9.0")
    assert config.status_code == 200 and config["Cache-Control"] == "public, max-age=300"
    assert config.data["network_mode"] == "vpn"
    for path in ["logout/", "logout/revoke/"]:
        assert client.post("/api/v1/users/" + path, {}, format="json").status_code == 400
