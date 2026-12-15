# pylint: disable=redefined-outer-name,protected-access
import uuid
from importlib import import_module
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from jsonschema import Draft4Validator
from PIL import Image
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from django.apps import apps
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.state import ProjectState
from django.utils import timezone

from events.factories import EventFactory, TagFactory, UserFactory, VideoAssetFactory
from events.models import DownloadLicense, Event, EventSlugAlias, MediaAudit, PublicationCandidate, VideoAsset
from events.queries import ProtectedFieldMutationError
from events.services.eligibility import change_asset
from events.slugs import rename_event
from events.tasks import generate_thumbnails, normalise_asset
from events.tests.test_transcoding import encode
from events.tests.test_video_stream import attach_file, body
from users.models import REVIEWERS, DeviceSession, MobileAppConfig, Notification, UserProfile
from users.tests.test_mobile import LOGIN, attempt, post, proof, race

pytestmark = pytest.mark.django_db
BASE = "/api/v1/events/"
OBJECT = BASE + "videoasset/talk/"


@pytest.fixture
def catalog(media_storage, monkeypatch):  # pylint: disable=unused-argument
    """Sign in a mobile user and publish one certified event."""
    monkeypatch.setattr("users.v1.mobile.verify_google_proof", proof)
    pair = post(LOGIN, attempt()).data
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer " + pair["access"], HTTP_X_DEVICE_ID=pair["device"]["device_id"])
    asset = attach_file(VideoAssetFactory(event=EventFactory(title="Talk")))
    return client, change_asset(asset.pk, playable_on_mobile=True)


def test_visibility(catalog):
    """Apply identical publication and environment checks to metadata and media."""
    client, asset = catalog
    tag = TagFactory()
    asset.event.tags.add(tag)
    for fields in [{"review_only": True}, {"status": "DRAFT"}, {"status": "ARCHIVED"}]:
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
    """Check receiver preflight, range delivery and trusted acceleration."""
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
    preflight = anonymous.options(
        OBJECT + "stream/", HTTP_ORIGIN="https://receiver.example", HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET"
    )
    assert preflight.status_code == 204 and preflight["Access-Control-Allow-Origin"] == "*"
    assert "Access-Control-Allow-Credentials" not in preflight
    DeviceSession.objects.update(revoked_at=timezone.now())
    assert anonymous.get(url).status_code == 401


def test_web_and_epoch_invalidation(catalog, settings):
    """Neither republishing nor reattaching can resurrect a grant."""
    client, asset = catalog
    web = APIClient()
    web.credentials(HTTP_AUTHORIZATION="Bearer " + str(RefreshToken.for_user(UserFactory()).access_token))
    settings.MEDIA_SERVE_MODE = "xaccel"
    result = web.get(OBJECT + "stream/", HTTP_X_ACCEL_CAPABLE="1")
    assert result["X-Accel-Redirect"].startswith("/_protected/media/videos/")
    assert "Access-Control-Allow-Origin" not in result
    web_url = web.get(OBJECT + "playback/").data["stream"]["url"]
    assert web_url == settings.PUBLIC_API_ORIGIN + OBJECT + "stream/"
    assert APIClient().get(web_url).status_code == 401
    assert web.head(web_url).status_code == 200
    url = client.get(OBJECT + "playback/").data["stream"]["url"]
    event = asset.event
    event.status = "ARCHIVED"
    event.save()
    assert APIClient().get(url).status_code == 404
    event.status = "PUBLISHED"
    event.save()
    assert APIClient().get(url).status_code == 403
    url = client.get(OBJECT + "playback/").data["stream"]["url"]
    change_asset(asset.pk, event_id=None)
    replacement = change_asset(asset.pk, event_id=event.pk, playable_on_mobile=True)
    assert replacement.association_id != asset.association_id
    assert APIClient().get(url).status_code == 403
    with pytest.raises(ProtectedFieldMutationError):
        VideoAsset.objects.update(status="READY")
    with pytest.raises(ProtectedFieldMutationError):
        Event.objects.bulk_update([event], ["status"])


def test_view_receipt_across_rename(catalog):
    """Replaying a view after rename must not increment twice."""
    client, asset = catalog
    data = {"event_id": asset.event_id, "operation_id": str(uuid.uuid4())}
    assert client.post(OBJECT + "view/", data, format="json").data["view_count"] == 1
    rename_event(asset.event_id, "Changed")
    assert client.get(OBJECT).data["event"]["slug"] == "changed"
    assert client.post(OBJECT + "view/", data, format="json").data["view_count"] == 1
    asset.refresh_from_db()
    assert asset.view_count == 1


def test_reserved_freeze_and_rollbacks(settings, staff_client):
    """Check reserved names and atomic rollback of pending claims."""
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
    """Concurrent staff uploads should both commit under distinct URLs."""
    user = UserFactory(is_staff=True)
    assets = [VideoAssetFactory(event=None, video_file="ready.mp4") for _ in range(2)]

    def create(asset):
        client = APIClient()
        client.force_authenticate(user)
        return client.post(
            BASE,
            {
                "title": "Same",
                "description": "talk",
                "event_time": timezone.now().isoformat(),
                "video_asset_id": asset.pk,
            },
            format="json",
        )

    results = race(*(lambda asset=asset: create(asset) for asset in assets))
    assert [r.status_code for r in results] == [201, 201], [r.data for r in results]
    assert len({r.data["slug"] for r in results}) == 2
    assert EventSlugAlias.objects.filter(kind="canonical", event__isnull=False).count() == 2


def test_audit_and_publication(media_storage):
    """Historical certification must suppress publication alerts."""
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


@pytest.mark.parametrize("platform", ["ios", "android"])
def test_default_config_accepts_internal_build(catalog, platform):
    """A default policy allows 0.1.0 on a version-gated endpoint without advertising an upgrade."""
    client, _ = catalog
    MobileAppConfig.objects.create(platform=platform)
    headers = {"HTTP_X_PLATFORM": platform, "HTTP_X_APP_VERSION": "0.1.0"}
    config = client.get(f"/api/v1/app-config/?platform={platform}&version=0.1.0", **headers)
    assert config.data["min_supported_version"] == config.data["latest_version"] == "0.0.0"
    assert client.get(BASE + "all/", **headers).status_code == 200


def test_config_and_exemptions():
    """Compare numeric versions while keeping configuration and sign-out available."""
    MobileAppConfig.objects.create(platform="ios", min_supported_version="1.10.0")
    client = APIClient()
    client.credentials(HTTP_X_PLATFORM="ios", HTTP_X_APP_VERSION="1.9.0")
    assert client.get(BASE + "all/").status_code == 426
    config = client.get("/api/v1/app-config/?platform=ios&version=1.9.0")
    assert config.status_code == 200 and config["Cache-Control"] == "public, max-age=300"
    assert config.data["network_mode"] == "vpn"
    for path in ["logout/", "logout/revoke/"]:
        assert client.post("/api/v1/users/" + path, {}, format="json").status_code == 400


def test_unread_count_and_scope(catalog):
    """Hidden events cannot contribute to the unread count."""

    client, asset = catalog
    user = DeviceSession.objects.get().user
    for event in [asset.event, EventFactory(review_only=True), EventFactory(status="DRAFT")]:
        Notification.objects.insert_sequenced([Notification(user=user, type="new_session", event=event)])
    assert client.get("/api/v1/users/me/").data["unread_notifications"] == 1
    assert PublicationCandidate.objects.filter(event=asset.event).count() == 1
    change_asset(asset.pk, playable_on_mobile=False)
    assert client.get("/api/v1/users/me/").data["unread_notifications"] == 0
    change_asset(asset.pk, playable_on_mobile=True)
    assert PublicationCandidate.objects.filter(event=asset.event).count() == 1


def poster_bytes(encoding):
    """Build a real historical poster for the media worker."""
    buffer = BytesIO()
    Image.new("RGB", (320, 180), "red").save(buffer, encoding)
    return ContentFile(buffer.getvalue())


def test_protected_caption_and_thumbnail(catalog, settings, monkeypatch, tmp_path):
    """A caption requires a live family while a thumbnail survives logout."""

    client, asset = catalog
    settings.PROTECTED_MEDIA = True
    monkeypatch.setattr(VideoAsset.captions_file.field, "storage", FileSystemStorage(location=tmp_path))
    (tmp_path / "cue.vtt").write_text("WEBVTT\n\n")
    asset.thumbnail.save("poster.jpg", poster_bytes("JPEG"), save=False)
    asset = change_asset(asset.pk, captions_file="cue.vtt", thumbnail=asset.thumbnail.name)
    generate_thumbnails(asset.pk)
    caption = client.get(OBJECT + "playback/").data["captions"][0]["url"]
    event = client.get(OBJECT).data["event"]
    assert event["thumbnail"].startswith(OBJECT + "thumbnail/640.webp?st=")
    assert event["thumbnail_url"] == settings.PUBLIC_API_ORIGIN + event["thumbnail"]
    anonymous = APIClient()
    assert body(anonymous.get(caption)) == b"WEBVTT\n\n"
    assert anonymous.get(caption.replace("en.vtt", "fr.vtt")).status_code == 401
    assert anonymous.get(event["thumbnail"].replace("640.webp", "320.webp")).status_code == 401
    DeviceSession.objects.update(revoked_at=timezone.now())
    assert anonymous.get(caption).status_code == 401
    assert Image.open(BytesIO(body(anonymous.get(event["thumbnail"])))).size == (640, 360)


def test_migration_historical_claims():
    """Run the data migration against nullable and colliding legacy names."""

    migration = import_module("events.migrations.0019_claim_historical_slugs")
    with connection.schema_editor(atomic=False) as editor:
        migration_state = ProjectState.from_apps(apps)
        slug = migration_state.models["events", "event"].fields["slug"].clone()
        slug._unique = False
        slug.null = True
        migration_state.models["events", "event"].fields["slug"] = slug
        historical = migration_state.apps.get_model("events", "Event")
        historical._meta.db_table = "historical_mobile_event"
        claim = migration_state.apps.get_model("events", "EventSlugAlias")
        claim._meta.db_table = "historical_mobile_claim"
        historical._meta.local_many_to_many = []
        historical._meta.indexes = []
        editor.create_model(historical)
        editor.create_model(claim)
        user = UserFactory()
        for index, old in enumerate(["results", "results-42", "results-42", None, "existing"], 42):
            historical.objects.create(
                pk=index, slug=old, title="Results", creator_id=user.pk, event_time=timezone.now()
            )
        migration.populate(migration_state.apps, editor)
        assert claim.objects.get(pk="results").kind == "reserved"
        assert claim.objects.get(pk="results-42").kind == "ambiguous"
        assert claim.objects.get(pk="existing").kind == "canonical"
        assert historical.objects.get(pk=42).slug not in ("results", "results-42")
        assert historical.objects.filter(publication_suppressed=True).count() == 5


def test_web_staff_can_inspect_draft_without_media(catalog, staff_client):
    """Draft visibility is metadata-only and never extends to a mobile session."""
    client, asset = catalog
    event = asset.event
    event.status = Event.EventStatus.DRAFT
    event.save()
    assert client.get(OBJECT).status_code == 404
    detail = staff_client.get(OBJECT)
    assert detail.status_code == 200 and detail.data["event"]["status"] == "DRAFT"
    assert not detail.data["video_file"] and not detail.data["event"]["video_file"]
    assert staff_client.get(OBJECT + "playback/").status_code == 404
    assert staff_client.get(OBJECT + "stream/").status_code == 404


def test_catalog_response_contract(catalog):
    """Validate live JSON and pagination parameters against the published OpenAPI components."""
    client, _ = catalog
    change_asset(VideoAssetFactory(event=EventFactory(), video_file="more.mp4").pk, playable_on_mobile=True)
    schema = APIClient().get("/api/schema/", {"format": "json"}).json()
    paths = schema["paths"]
    params = paths[BASE + "all/"]["get"]["parameters"]
    assert {"page", "page_size", "search", "modified_after", "tag", "playlist"} <= {p["name"] for p in params}

    # OpenAPI 3.0 represents optional nulls with a keyword absent from JSON Schema draft 4.
    for component in schema["components"]["schemas"].values():
        for field in component.get("properties", {}).values():
            if field.get("nullable") and "type" in field:
                field["type"] = [field["type"], "null"]

    for route in ("all/", "videoasset/{event_slug}/", "recommendations/{event_slug}/"):
        operation = paths[BASE + route]["get"]
        response = client.get(BASE + route.format(event_slug="talk"), {"page_size": 1})
        assert response.status_code == 200
        expected = operation["responses"]["200"]["content"]["application/json"]["schema"]
        Draft4Validator({**expected, "components": schema["components"]}).validate(response.json())


def run_backfill(asset):
    """Execute the job issued by the real batch command without an external broker."""
    with patch.object(normalise_asset, "apply_async") as dispatch:
        call_command("backfill_normalise", "--sleep", "0")
        dispatch.assert_called_once_with(args=[asset.pk], queue="media")
        normalise_asset(*dispatch.call_args.kwargs["args"])
    asset.refresh_from_db()


@pytest.mark.parametrize("failure", ["truncated", "duration", "zero"])
def test_failed_audit_survives_backfill(media_storage, failure):
    """A valid codec header cannot override a short read or mismatched duration."""
    folder = media_storage / "video_file"
    folder.mkdir()
    path = encode(
        folder / "legacy.mp4", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart"
    )
    if failure == "truncated":
        data = bytearray(path.read_bytes())
        offset = data.index(b"mdat") - 4
        del data[len(data) * 3 // 4:]
        data[offset:offset + 4] = (len(data) - offset).to_bytes(4, "big")
        path.write_bytes(data)
    expected_duration = {"truncated": 2, "duration": 4, "zero": 0}
    asset = VideoAssetFactory(video_file=path.name, duration=expected_duration[failure])
    call_command("audit_media")
    result = MediaAudit.objects.get()
    assert result.details["compatible"] and not result.passed
    if failure == "truncated":
        assert not result.details["readable"]
    run_backfill(asset)
    assert not asset.playable_on_mobile and asset.status == "READY"


def test_unchanged_history_keeps_license(catalog):
    """Certifying the same source preserves the version and live offline rights."""
    _, asset = catalog
    encode(
        Path(asset.video_file.path), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart"
    )
    asset = change_asset(asset.pk, playable_on_mobile=False, duration=2)
    family = DeviceSession.objects.get()
    version = asset.media_version
    license_row = DownloadLicense.objects.create(
        user=family.user, session=family, transfer_id=uuid.uuid4(), video_asset=asset, event_id=asset.event_id,
        association_id=asset.association_id, media_version=version, validated_visibility_version=1,
        offline_valid_until=family.refresh_expires_at,
    )
    run_backfill(asset)
    license_row.refresh_from_db()
    assert asset.playable_on_mobile and asset.media_version == version
    assert license_row.revision == 1 and not license_row.revoked_at


@pytest.mark.parametrize("review", [False, True])
def test_thumbnail_uses_generated_variants(catalog, settings, review):
    """All serialized sizes resolve in staff and forced review mode after generation."""
    client, asset = catalog
    settings.PROTECTED_MEDIA = not review
    settings.REVIEW_ENVIRONMENT = review
    settings.MEDIA_SERVE_MODE = "xaccel"
    if review:
        family = DeviceSession.objects.get()
        family.user.groups.add(Group.objects.create(name=REVIEWERS))
        family.kind = "reviewer"
        family.expires_hard_at = family.refresh_expires_at
        family.save()
        UserProfile.objects.filter(user=family.user).update(reviewer_expires_at=family.expires_hard_at)
        asset.event.review_only = True
        asset.event.save()
    asset.thumbnail.save("poster.png", poster_bytes("PNG"), save=True)
    assert not client.get(OBJECT).data["event"]["thumbnail"]
    generate_thumbnails(asset.pk)
    call_command("backfill_thumbnails")
    with patch("events.thumbnails.Image.open") as decode:
        generate_thumbnails(asset.pk)
        decode.assert_not_called()
    event = client.get(BASE + "all/").data["results"][0]
    assert set(event["thumbnails"]) == {"w320", "w640", "w1280"}
    receiver = APIClient()
    detail = client.get(OBJECT, HTTP_ACCEPT="application/json,image/jpeg")
    assert "Accept" in detail["Vary"] and ".webp?" in detail.data["event"]["thumbnail"]
    assert receiver.get(event["thumbnail"], HTTP_ACCEPT="image/png").status_code == 406
    for key, url in event["thumbnails"].items():
        check_poster_formats(receiver, url, int(key[1:]))


def check_poster_formats(receiver: APIClient, url: str, width: int) -> None:
    """Check both representations of a single signed path through both serving layers."""
    jpeg = receiver.get(url, HTTP_ACCEPT="image/webp;q=0.1,image/jpeg")
    assert "Accept" in jpeg["Vary"]
    fallback = receiver.head(url, HTTP_ACCEPT="image/jpeg", HTTP_X_ACCEL_CAPABLE="1")
    assert fallback["X-Accel-Redirect"].endswith(f"/{width}.jpg")
    assert jpeg["Content-Type"] == "image/jpeg"
    assert Image.open(BytesIO(body(jpeg))).size == (width, width * 9 // 16)
    response = receiver.get(url)
    assert response.status_code == 200 and response["Content-Type"] == "image/webp"
    assert Image.open(BytesIO(body(response))).size == (width, width * 9 // 16)
    accelerated = receiver.get(url, HTTP_X_ACCEL_CAPABLE="1")
    assert accelerated["X-Accel-Redirect"].startswith("/_protected/media_cors/thumbnails/")
    assert accelerated["X-Accel-Redirect"].endswith(f"/{width}.webp")


def test_operator_rename(catalog, settings):
    """Operators can change a canonical slug outside the write freeze and retain the old link."""
    client, asset = catalog
    settings.EVENT_WRITES_FROZEN = True
    with pytest.raises(CommandError, match="unavailable"):
        call_command("rename_event", str(asset.event_id), "New talk")
    assert client.get(OBJECT).data["event"]["slug"] == "talk"
    settings.EVENT_WRITES_FROZEN = False
    call_command("rename_event", str(asset.event_id), "New talk")
    assert client.get(OBJECT).data["event"]["slug"] == "new-talk"
    assert EventSlugAlias.objects.get(pk="talk").kind == "alias"
    assert EventSlugAlias.objects.get(pk="new-talk").kind == "canonical"
