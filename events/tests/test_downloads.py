"""Exercise licensed downloads through real session authentication and the HTTP handlers."""

# pylint: disable=redefined-outer-name
import hashlib
import json
import shutil
import socket
import subprocess
import time
import uuid
from datetime import timedelta
from functools import partial
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import pytest
import requests
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, Storage
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from events.factories import EventPresenterFactory, TagFactory, UserFactory, VideoAssetFactory
from events.middleware import download_errors
from events.models import DownloadAttempt, DownloadLicense, MediaRendition, TransferClaim, VideoAsset
from events.services.eligibility import change_asset
from events.tasks import prune_download_attempts, prune_transfer_claims, reconcile_licences
from events.tests.test_mobile import OBJECT, catalog  # pylint: disable=unused-import
from events.tests.test_video_stream import CONTENT, body
from users.models import REVIEWERS, DeviceSession, MobileAppConfig, User, UserProfile
from users.tasks import expire_stale_sessions
from users.tests.test_mobile import LOGIN, REVIEW, attempt, post, race

pytestmark = pytest.mark.django_db
ROOT = "/api/v1/me/downloads/"
OPTIONS = OBJECT + "download-options/"
PROXY_TIMEOUT = (5, 30)
VTT = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello\n"


@pytest.fixture
def library(catalog, monkeypatch, tmp_path):
    """A certified original and a real WebVTT track on an enabled device."""
    client, asset = catalog
    config = MobileAppConfig(platform="ios")
    config.flags["downloads"] = True
    config.save()
    monkeypatch.setattr(
        VideoAsset.captions_file.field, "storage", FileSystemStorage(location=tmp_path / "captions")
    )
    (tmp_path / "captions").mkdir()
    (tmp_path / "captions" / "en.vtt").write_bytes(VTT)
    asset = change_asset(asset.pk, captions_file="en.vtt")
    rendition = MediaRendition.objects.create(
        video_asset=asset,
        media_version=asset.media_version,
        height=480,
        label="original",
        kind="mp4",
        bitrate_kbps=1000,
        status="READY",
        size_bytes=len(CONTENT),
        sha256=hashlib.sha256(CONTENT).hexdigest(),
    )
    data = {"transfer_id": str(uuid.uuid4()), "event_id": asset.event_id, "rendition_id": rendition.pk}
    return client, asset, data


def issue(library):
    """Send a native reservation."""
    client, _, data = library
    return client.post(ROOT, data, format="json")


def item(data):
    """Only the durable identifiers and snapshot timestamp return for validation."""
    return {
        "license_id": data["license_id"],
        "event_id": data["event"]["id"],
        "media_version": data["media_version"],
        "modified": data["event"]["modified"],
    }


def validate(client, entry):
    """Validate a single stored transfer."""
    return client.post(ROOT + "validate/", {"licenses": [entry]}, format="json").json()["results"][0]


def cellular(url, offset=0):
    """Each transport dispatch uses a new native reservation."""
    return f"{url}&attempt={uuid.uuid4()}&offset={offset}"


def test_options_and_replay(library, settings):
    """Exact sizes, account-free snapshot, fresh grants and stable server identity."""
    client, asset, data = library
    settings.PUBLIC_API_ORIGIN = "https://portal.example.org"
    EventPresenterFactory(event=asset.event)
    asset.event.tags.add(TagFactory(name="Tech"))
    options = client.get(OPTIONS).json()
    assert options["downloadable"] and options["streamable"] and options["reason"] is None
    assert options["renditions"] == [
        {
            "label": "original",
            "height": 480,
            "id": data["rendition_id"],
            "size_bytes": len(CONTENT),
            "caption_bytes": len(VTT),
        }
    ]
    response = issue(library)
    assert response.status_code == 201
    first = response.json()
    assert first["offline_valid_until"] == options["offline_valid_until_preview"]
    assert first["revision"] == 1 and "etag" not in first
    assert first["event"]["tags_detail"][0]["name"] == "Tech"
    assert "email" not in first["event"]["presenters"][0] and "video_file" not in first["event"]
    assert first["sha256"] == hashlib.sha256(CONTENT).hexdigest()
    assert first["captions"][0]["sha256"] == hashlib.sha256(VTT).hexdigest()
    assert first["url"].startswith(settings.PUBLIC_API_ORIGIN + ROOT)
    retry = issue(library)
    assert retry.status_code == 200 and retry.json()["license_id"] == first["license_id"]
    assert retry.json()["url"] != first["url"]
    assert DownloadLicense.objects.count() == TransferClaim.objects.count() == 1
    data["rendition_id"] += 1
    conflict = issue(library)
    assert conflict.status_code == 409 and conflict.json()["code"] == "idempotency_conflict"


def test_unavailable(library):
    """Only active versions from a playable source can be advertised."""
    client, asset, _ = library
    asset.renditions.update(status="PROCESSING")
    assert client.get(OPTIONS).json()["reason"] == "variants_pending"
    assert issue(library).status_code == 404
    change_asset(asset.pk, playable_on_mobile=False)
    assert client.get(OPTIONS).json()["reason"] == "not_supported"
    change_asset(asset.pk, status="PROCESSING")
    assert client.get(OPTIONS).json()["reason"] == "processing"
    asset.event.status = "ARCHIVED"
    asset.event.save()
    assert client.get(OPTIONS).status_code == issue(library).status_code == 404
    assert not TransferClaim.objects.exists()


def test_failed_issue_rolls_back(library, settings):
    """Errors in signing cannot strand an issuing claim."""
    settings.MEDIA_GRANT_KEYS = {}
    assert issue(library).status_code == 503
    assert not TransferClaim.objects.exists() and not DownloadLicense.objects.exists()


def test_disabled(library):
    """An installation cannot opt into a disabled feature by spoofing another platform."""
    client, _, _ = library
    MobileAppConfig.objects.all().delete()
    assert client.get(OPTIONS, HTTP_X_PLATFORM="android").json()["reason"] == "disabled"
    assert issue(library).status_code == 403
    assert not TransferClaim.objects.exists()


def test_mobile_only_and_limits(library):
    """Reject web, absent, mixed and inactive credentials before changing any transfer."""
    client, _, data = library
    web = APIClient()
    web.credentials(HTTP_AUTHORIZATION="Bearer " + str(RefreshToken.for_user(UserFactory()).access_token))
    for other in (web, APIClient()):
        assert other.get(OPTIONS).status_code == 401
        assert other.post(ROOT, data, format="json").status_code == 401
        assert other.post(ROOT + "validate/", {}, format="json").status_code == 401
        assert other.delete(ROOT + f"{uuid.uuid4()}/").status_code == 401
    assert client.get(OPTIONS + "?dt=bad").status_code == 401
    assert client.post(ROOT, {}, format="json").status_code == 400
    assert client.post(ROOT + "validate/", {"licenses": []}, format="json").json()["results"] == []
    entry = item(issue(library).json())
    assert client.post(ROOT + "validate/", {"licenses": [entry] * 201}, format="json").status_code == 400
    DeviceSession.objects.update(revoked_at=timezone.now())
    assert client.get(OPTIONS).status_code == issue(library).status_code == 401


@pytest.mark.parametrize("first", [True, False])
def test_abort_both_orders(library, first):
    """Tombstones survive repeated DELETE, including a lost acknowledgement."""
    client, _, data = library
    abort = ROOT + "by-transfer/" + data["transfer_id"] + "/"
    if not first:
        assert issue(library).status_code == 201
    assert client.delete(abort).status_code == client.delete(abort).status_code == 204
    response = issue(library)
    assert response.status_code == 410 and response.json()["code"] == "transfer_cancelled"
    assert TransferClaim.objects.get().state == "cancelled"
    assert DownloadLicense.objects.count() == int(not first)
    if not first:
        assert DownloadLicense.objects.get().revision == 2


def test_renew_delete_and_stale_grants(library):
    """Deletion invalidates the file and its sidecars without waiting for reconciliation."""
    client, _, _ = library
    data = issue(library).json()
    resource = ROOT + data["license_id"] + "/"
    renewed = client.post(resource + "renew-url/").json()
    assert renewed["url"] != data["url"] and renewed["captions"][0]["url"] != data["captions"][0]["url"]
    assert client.delete(resource).status_code == client.delete(resource).status_code == 204
    assert client.post(resource + "renew-url/").status_code == 410
    for url in [data["url"], renewed["captions"][0]["url"]]:
        stale = APIClient().get(cellular(url))
        assert stale.status_code == 410 and stale.json()["code"] == "license_revoked"
    assert not DownloadAttempt.objects.exists()
    assert issue(library).json()["code"] == "license_revoked"
    assert validate(client, item(data))["reason"] == "deleted"
    assert DownloadLicense.objects.get().revision == 2


def test_validation_revisions(library):
    """Only a changed snapshot or deadline advances a successful validation."""
    client, asset, _ = library
    entry = item(issue(library).json())
    assert validate(client, entry)["revision"] == 1
    DownloadLicense.objects.update(offline_valid_until=timezone.now() + timedelta(days=1))
    for _ in range(2):
        result = validate(client, entry)
        assert result["revision"] == 2 and result["status"] == "valid"
    DownloadLicense.objects.update(offline_valid_until=timezone.now() - timedelta(seconds=1))
    assert issue(library).status_code == 410
    restored = validate(client, entry)
    assert restored["status"] == "renewed" and restored["revision"] == 3
    asset.event.title = "Updated"
    asset.event.save()
    for _ in range(2):
        result = validate(client, entry)
        assert result["status"] == "updated" and result["event"]["title"] == "Updated" and result["revision"] == 4
    entry["modified"] = result["event"]["modified"]
    assert validate(client, entry)["status"] == "valid"
    unknown = validate(client, {**entry, "license_id": str(uuid.uuid4())})
    assert unknown["revision"] == 0 and unknown["status"] == "revoked" and unknown["reason"] == "unknown"


@pytest.mark.parametrize("action", ["deleted", "detached", "unpublished", "media_changed", "not_supported"])
def test_ineligible_never_revives(library, action):
    """Detaching and reattaching or republishing never revives stale grants."""
    client, asset, _ = library
    data = issue(library).json()
    if action == "deleted":
        asset.delete()
    elif action == "detached":
        change_asset(asset.pk, event_id=None)
        change_asset(asset.pk, event_id=asset.event_id, playable_on_mobile=True)
    elif action == "unpublished":
        asset.event.status = "ARCHIVED"
        asset.event.save()
        asset.event.status = "PUBLISHED"
        asset.event.save()
    elif action == "media_changed":
        change_asset(asset.pk, captions_file=None)
    else:
        change_asset(asset.pk, playable_on_mobile=False)
    row = DownloadLicense.objects.get()
    assert row.revoke_reason == action and row.revision == 2
    if action == "deleted":
        assert row.video_asset is None and row.event_id == data["event"]["id"]
        assert MediaRendition.objects.get().status == "RETIRED"
    assert APIClient().get(data["url"]).status_code == 410
    assert client.post(ROOT + data["license_id"] + "/renew-url/").status_code == 410
    for _ in range(2):
        result = validate(client, item(data))
        assert result["status"] == ("media_changed" if action == "media_changed" else "revoked")
        assert result["revision"] == 2
        if action == "not_supported":
            assert result["reason"] == "unpublished"


def test_reconciliation(library):
    """The sweep never validates on the client's behalf."""
    client, asset, _ = library
    data = issue(library).json()
    old = DownloadLicense.objects.get().validated_visibility_version
    change_asset(asset.pk, title="New recording")
    assert APIClient().head(data["url"]).status_code == 200
    VideoAssetFactory(event=asset.event).delete()
    assert APIClient().get(data["url"]).status_code == 401
    assert reconcile_licences() == 0
    assert DownloadLicense.objects.get().validated_visibility_version == old
    validate(client, item(data))
    assert DownloadLicense.objects.get().validated_visibility_version > old
    asset.renditions.update(status="FAILED")
    assert reconcile_licences() == 0
    assert reconcile_licences(full=True) == 1
    assert reconcile_licences(full=True) == 0 and DownloadLicense.objects.get().revision == 3


def test_deactivated_without_signal(library):
    """Bulk deactivation denies access immediately and closes all families during reconciliation."""
    data = issue(library).json()
    User.objects.filter(pk=DeviceSession.objects.get().user_id).update(is_active=False)
    assert APIClient().get(data["url"]).status_code == 410
    reconcile_licences()
    assert (
        DeviceSession.objects.get().revoked_at
        and DownloadLicense.objects.get().revoke_reason == "account_inactive"
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mode", ["django", "xaccel"])
def test_download_attempts(library, settings, mode):
    """A lost response still spends the attempt. Both objects enforce the same guard."""
    settings.MEDIA_SERVE_MODE = mode
    data = issue(library).json()
    receiver = APIClient()
    for url, content, directory in [
        (data["url"], CONTENT, "videos"),
        (data["captions"][0]["url"], VTT, "captions"),
    ]:
        check_object(mode, receiver, url, content, directory)


def check_object(mode, receiver, url, content, directory):
    """Simulate a disconnect before reading even the response headers."""
    headers = {"HTTP_X_ACCEL_CAPABLE": "1"}
    assert receiver.options(url).status_code == 204
    head = receiver.head(url)
    assert head.status_code == 200 and head["Content-Disposition"] == "attachment"
    etag = head["ETag"]
    request = cellular(url)
    first = receiver.get(request, **headers)
    first.close()
    assert first.status_code == 200
    spent = receiver.get(request, **headers)
    assert spent.status_code == 409 and not spent.content and "X-Accel-Redirect" not in spent
    continuation = cellular(url, 3)
    valid = receiver.get(continuation, HTTP_RANGE="bytes=3-", HTTP_IF_MATCH=etag, **headers)
    if mode == "django":
        assert valid.status_code == 206 and body(valid) == content[3:]
        assert valid["Content-Range"] == f"bytes 3-{len(content) - 1}/{len(content)}"
    else:
        assert valid["X-Accel-Redirect"].startswith(f"/_protected/media_cors/{directory}/")
    assert receiver.get(continuation, HTTP_RANGE="bytes=3-", HTTP_IF_MATCH=etag).status_code == 409
    check_conditions(receiver, url, content, etag)


def check_conditions(receiver, url, content, etag):
    """An unsatisfied condition never contributes media bytes to staging."""
    wrong = receiver.get(cellular(url, 3), HTTP_RANGE="bytes=3-", HTTP_IF_MATCH='"old"')
    assert wrong.status_code == 412 and not wrong.content
    end = receiver.get(cellular(url, len(content)), HTTP_RANGE=f"bytes={len(content)}-", HTTP_IF_MATCH=etag)
    assert end.status_code == 416 and not end.content
    assert body(receiver.get(url, HTTP_RANGE="bytes=3-", HTTP_IF_RANGE='"old"')) == content


def test_invalid_admission(library, settings):
    """No malformed, stripped or broadened continuation may reach the accelerator."""
    settings.MEDIA_SERVE_MODE = "xaccel"
    data = issue(library).json()
    url = data["url"]
    receiver = APIClient()
    continuation = cellular(url, 4)
    bad = [
        (url + "&offset=1", {}),
        (url + "&attempt=a", {}),
        (url + "&attempt=bad&offset=0", {}),
        (cellular(url) + "&attempt=x", {}),
        (cellular(url) + "&offset=0", {}),
        (cellular(url, -1), {}),
        (cellular(url, "9" * 512), {}),
        (continuation, {}),
        (continuation, {"HTTP_RANGE": "bytes=4-"}),
        (continuation, {"HTTP_RANGE": "bytes=4-", "HTTP_IF_MATCH": "*"}),
        (continuation, {"HTTP_RANGE": "bytes=4-", "HTTP_IF_MATCH": 'W/"x"'}),
        (continuation, {"HTTP_RANGE": "bytes=4-", "HTTP_IF_MATCH": '"x"', "HTTP_IF_RANGE": '"x"'}),
    ]
    for header in ("bytes=0-", "bytes=4-5", "bytes=4-,bytes=4-", "bytes=4-5,7-8", "bytes=2-", "bytes=-1"):
        bad.append((continuation, {"HTTP_RANGE": header, "HTTP_IF_MATCH": '"x"'}))
    for path, headers in bad:
        response = receiver.get(path, HTTP_X_ACCEL_CAPABLE="1", **headers)
        assert response.status_code == 400 and len(response.content) <= 4096 and "X-Accel-Redirect" not in response
    assert not DownloadAttempt.objects.exists()


def test_binding_and_expiry(library):
    """The issuer, selector, purpose and active family all matter, including for sidecars."""
    client, _, _ = library
    data = issue(library).json()
    receiver = APIClient()
    url = data["url"]
    cue = data["captions"][0]["url"]
    assert client.get(url).status_code == 401
    assert receiver.get(url.replace(data["license_id"], str(uuid.uuid4()))).status_code == 401
    assert receiver.get(cue.replace("en.vtt", "fr.vtt")).status_code == 401
    assert receiver.get(cue.split("?")[0] + "?" + urlsplit(url).query).status_code == 401
    for suffix in ("&st=x", "&dt=x", "bad", "&unknown=1"):
        assert receiver.get(url + suffix).status_code == 401
    with patch("events.grants.timezone.now", return_value=parse_datetime(data["url_expires_at"])):
        expired = receiver.get(cellular(url))
        assert expired.status_code == 401 and expired.json()["code"] == "download_token_expired"
    assert not DownloadAttempt.objects.exists()
    DeviceSession.objects.update(revoked_at=timezone.now())
    assert receiver.get(url).status_code == receiver.get(cue).status_code == 410


def test_cross_session(library):
    """Another family on the same account cannot even distinguish an existing licence."""
    data = issue(library).json()
    pair = post(LOGIN, attempt()).json()
    other = APIClient()
    other.credentials(HTTP_AUTHORIZATION="Bearer " + pair["access"], HTTP_X_DEVICE_ID=pair["device"]["device_id"])
    assert validate(other, item(data))["revision"] == 0
    assert other.delete(ROOT + data["license_id"] + "/").status_code == 204
    assert other.post(ROOT + data["license_id"] + "/renew-url/").status_code == 410
    assert body(APIClient().get(data["url"])) == CONTENT


def test_receipt_retention(library):
    """A day after grant expiry and 31 days after cancellation are strict lower bounds."""
    data = issue(library).json()
    assert body(APIClient().get(cellular(data["url"]))) == CONTENT
    now = timezone.now()
    claim = TransferClaim.objects.get()
    expiry = DownloadAttempt.objects.get().expires_at
    assert expiry == parse_datetime(data["url_expires_at"])
    with patch("events.tasks.timezone.now", return_value=expiry + timedelta(days=1)):
        prune_download_attempts()
        assert DownloadAttempt.objects.exists()
    with patch("events.tasks.timezone.now", return_value=claim.updated_at + timedelta(days=31)):
        prune_transfer_claims()
        assert TransferClaim.objects.exists()
    with patch("events.tasks.timezone.now", return_value=now + timedelta(days=32)):
        prune_transfer_claims()
        prune_download_attempts()
    assert not TransferClaim.objects.exists() and not DownloadAttempt.objects.exists()
    assert issue(library).status_code == 200


@pytest.mark.django_db(transaction=True)
def test_concurrent_transfers(library):
    """Concurrent issue, duplicate attempts, validation and cancel serialize in PostgreSQL."""
    client, _, data = library
    replies = race(lambda: issue(library), lambda: issue(library))
    assert sorted(reply.status_code for reply in replies) == [200, 201]
    first = replies[0].json()
    url = cellular(first["url"])

    def read():
        response = APIClient().get(url)
        return response.status_code, body(response) if response.streaming else response.content

    assert sorted(race(read, read)) == [(200, CONTENT), (409, b"")]
    url = cellular(first["captions"][0]["url"])
    assert sorted(race(read, read)) == [(200, VTT), (409, b"")]
    resource = ROOT + first["license_id"] + "/"
    result, deleted = race(lambda: validate(client, item(first)), lambda: client.delete(resource))
    assert deleted.status_code == 204 and result["status"] in ("valid", "revoked")
    assert validate(client, item(first))["reason"] == "deleted"
    data["transfer_id"] = str(uuid.uuid4())
    abort = ROOT + "by-transfer/" + data["transfer_id"] + "/"
    issued, cancelled = race(lambda: issue(library), lambda: client.delete(abort))
    assert cancelled.status_code == 204 and issued.status_code in (201, 410)
    assert issue(library).json()["code"] == "transfer_cancelled"
    assert not DownloadLicense.objects.filter(deleted_at=None).exists()


@pytest.mark.django_db(transaction=True)
def test_reviewer_capacity(library, settings):
    """Two calls at 19 and an expired renewal must share the account-wide lock."""
    client, asset, data = library
    settings.REVIEW_ENVIRONMENT = True
    family = DeviceSession.objects.get()
    family.user.groups.add(Group.objects.create(name=REVIEWERS))
    family.kind = "reviewer"
    family.expires_hard_at = timezone.now() + timedelta(hours=2)
    family.save()
    UserProfile.objects.filter(user=family.user).update(reviewer_expires_at=family.expires_hard_at)
    asset.event.review_only = True
    asset.event.save()
    response = issue(library).json()
    assert parse_datetime(response["offline_valid_until"]) == family.expires_hard_at
    assert parse_datetime(response["url_expires_at"]) <= family.expires_hard_at
    DownloadLicense.objects.update(offline_valid_until=timezone.now() - timedelta(days=1))

    def fresh():
        return client.post(ROOT, {**data, "transfer_id": str(uuid.uuid4())}, format="json")

    for _ in range(19):
        assert fresh().status_code == 201
    replies = race(fresh, fresh)
    assert sorted(reply.status_code for reply in replies) == [201, 403]
    assert next(reply for reply in replies if reply.status_code == 403).json()["code"] == "reviewer_cap_reached"
    assert TransferClaim.objects.count() == DownloadLicense.objects.count() == 21
    result = validate(client, item(response))
    assert result["status"] == "expired" and result["reason"] == "reviewer_cap_reached" and result["revision"] == 1
    latest = DownloadLicense.objects.latest("issued_at")
    assert client.delete(ROOT + str(latest.pk) + "/").status_code == 204
    assert validate(client, item(response))["status"] == "renewed"


@pytest.fixture
def proxy(live_server, tmp_path, unused_tcp_port):
    """Use a real local nginx so assertions cover its static, range and conditional response filters."""
    (tmp_path / "logs").mkdir()
    config = tmp_path / "nginx.conf"
    config.write_text(
        f"""
daemon off;
pid logs/nginx.pid;
error_log /dev/null;
events {{}}
http {{
    access_log off;
    max_ranges 1;
    client_body_temp_path client_body;
    proxy_temp_path proxy;
    fastcgi_temp_path fastcgi;
    uwsgi_temp_path uwsgi;
    scgi_temp_path scgi;
    server {{
        listen 127.0.0.1:{unused_tcp_port};
        location / {{
            proxy_next_upstream off;
            proxy_set_header X-Accel-Capable 1;
            proxy_set_header Host localhost;
            proxy_pass {live_server.url.replace("localhost", "127.0.0.1")};
        }}
        location /_protected/media_cors/hls/ {{
            internal;
            alias {tmp_path}/hls/;
            add_header X-Test-HLS-Accelerated 1 always;
            types {{ video/mp4 mp4; video/iso.segment m4s; text/vtt vtt; }}
            add_header Access-Control-Allow-Origin "*" always;
            add_header Access-Control-Expose-Headers "Content-Length, Content-Range, Accept-Ranges" always;
            add_header Cache-Control "private, no-store" always;
        }}
        location /_protected/media_cors/videos/ {{
            internal;
            alias {tmp_path}/video_file/;
            add_header Cache-Control "private, no-store" always;
        }}
        location /_protected/media_cors/renditions/ {{
            internal;
            alias {tmp_path}/renditions/;
            add_header Cache-Control "private, no-store" always;
        }}
        location /_protected/media_cors/captions/ {{
            internal;
            alias {tmp_path}/captions/;
            add_header Cache-Control "private, no-store" always;
        }}
    }}
}}
""",
        encoding="utf-8",
    )
    base = f"http://127.0.0.1:{unused_tcp_port}"
    with subprocess.Popen(["nginx", "-e", "stderr", "-p", str(tmp_path), "-c", str(config)]) as process:
        try:
            for _ in range(100):
                try:
                    requests.get(base + "/_protected/media_cors/videos/test", timeout=2)
                    break
                except requests.ConnectionError:
                    time.sleep(0.02)
            yield base
        finally:
            process.terminate()


@pytest.fixture
def unused_tcp_port():
    """Bind a temporary loopback port for a private proxy."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@pytest.mark.skipif(not shutil.which("nginx"), reason="Requires nginx on PATH")
@pytest.mark.django_db(transaction=True)
def test_proxy_range_and_switch(library, proxy, settings, monkeypatch, tmp_path):
    """Changing serving layer forces 412 in either direction, with no media or retry on duplicates."""
    settings.MEDIA_SERVE_MODE = "xaccel"
    data = issue(library).json()
    _, asset, reservation = library
    storage = FileSystemStorage(location=tmp_path / "renditions")
    monkeypatch.setattr(MediaRendition.file.field, "storage", storage)
    copy = CONTENT[::-1]
    storage.save("proxy.mp4", ContentFile(copy))
    rendition = asset.renditions.get()
    rendition.pk = None
    rendition.label, rendition.file, rendition.sha256 = "540p", "proxy.mp4", hashlib.sha256(copy).hexdigest()
    rendition.save()
    reservation.update(rendition_id=rendition.pk, transfer_id=str(uuid.uuid4()))
    encoded = issue(library).json()
    for remote, content in [(data["url"], CONTENT), (data["captions"][0]["url"], VTT), (encoded["url"], copy)]:
        check_proxy_object(remote.replace(settings.PUBLIC_API_ORIGIN, proxy), content, settings)


def check_proxy_object(url, content, settings):
    """Both serving modes must reject the other's validator without returning any media."""
    first = requests.get(cellular(url), timeout=PROXY_TIMEOUT)
    assert first.status_code == 200 and first.content == content
    assert first.headers["Content-Disposition"] == "attachment"
    headers = {"Range": "bytes=4-", "If-Match": first.headers["ETag"]}
    fresh = cellular(url, 4)

    fetch = partial(requests.get, fresh, headers=headers, timeout=PROXY_TIMEOUT)

    replies = sorted(race(fetch, fetch), key=lambda response: response.status_code)
    assert replies[0].status_code == 206 and replies[0].content == content[4:]
    assert replies[1].status_code == 409 and not replies[1].content
    for mode in ("django", "xaccel"):
        settings.MEDIA_SERVE_MODE = mode
        mismatch = requests.get(cellular(url, 4), headers=headers, timeout=PROXY_TIMEOUT)
        assert (
            mismatch.status_code == 412
            and len(mismatch.content) <= 4096
            and content[4:] not in mismatch.content
        )
        headers["If-Match"] = requests.head(url, timeout=PROXY_TIMEOUT).headers["ETag"]


def test_encoded_file_and_short_tail(library, settings, monkeypatch, tmp_path):
    """A capped 206 followed by a sub-4 KiB tail reconstructs exactly the selected copy."""
    _, asset, _ = library
    storage = FileSystemStorage(location=tmp_path / "renditions")
    monkeypatch.setattr(MediaRendition.file.field, "storage", storage)
    limit = 8 * 1024 * 1024
    content = b"x" * limit + b"tail"
    storage.save("copy.mp4", ContentFile(content))
    asset.renditions.update(
        file="copy.mp4", label="540p", size_bytes=len(content), sha256=hashlib.sha256(content).hexdigest()
    )
    descriptor = issue(library).json()
    receiver = APIClient()
    url = descriptor["url"]
    first = receiver.get(cellular(url), HTTP_RANGE="bytes=0-")
    assert first.status_code == 206 and int(first["Content-Length"]) == limit
    tail = receiver.get(cellular(url, limit), HTTP_RANGE=f"bytes={limit}-", HTTP_IF_MATCH=first["ETag"])
    assert tail.status_code == 206 and int(tail["Content-Length"]) == 4
    assert hashlib.sha256(body(first) + body(tail)).hexdigest() == descriptor["sha256"]
    settings.MEDIA_SERVE_MODE = "xaccel"
    response = receiver.get(cellular(url), HTTP_X_ACCEL_CAPABLE="1")
    assert response["X-Accel-Redirect"] == "/_protected/media_cors/renditions/copy.mp4"


def test_policy_and_throttle(library):
    """The configured term may be shorter than grace. Both are evaluated on the server."""
    client, _, data = library
    config = MobileAppConfig.objects.get()
    config.download_policy.update(license_ttl_days=1)
    config.save()
    now = timezone.now()
    with patch("events.services.downloads.timezone.now", return_value=now):
        assert parse_datetime(client.get(OPTIONS).json()["offline_valid_until_preview"]) == now + timedelta(days=1)
    with patch("events.v1.downloads.IssueThrottle.get_rate", return_value="1/hour"):
        assert issue(library).status_code == 201
        response = client.post(ROOT, {**data, "transfer_id": str(uuid.uuid4())}, format="json")
        assert response.status_code == 429 and response.json()["code"] == "throttled"
    assert TransferClaim.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_error_budget_and_no_redirect(rf):
    """An unexpected oversized error is replaced even outside DRF."""
    request = rf.get(ROOT + str(uuid.uuid4()) + "/file/")
    for status in (302, 401, 410, 500, 502, 503, 504):
        oversized = HttpResponse(b"x" * 4097, status=status)
        response = download_errors(lambda _, value=oversized: value)(request)
        assert response.status_code >= 400 and len(response.content) <= 4096
        assert response["Cache-Control"] == "private, no-store"


@pytest.mark.parametrize("beat", [False, True])
def test_abandoned_reviewer_slots(library, settings, beat):
    """An expired installation never prevents a reviewer signing into another phone and downloading."""
    _, asset, data = library
    settings.REVIEW_ENVIRONMENT = True
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    family = DeviceSession.objects.get()
    user = family.user
    user.groups.add(Group.objects.create(name=REVIEWERS))
    user.set_password("reviewer-test")
    user.save()
    UserProfile.objects.filter(user=user).update(reviewer_expires_at=timezone.now() + timedelta(days=30))
    family.kind = "reviewer"
    family.expires_hard_at = timezone.now() + timedelta(days=1)
    family.save()
    asset.event.review_only = True
    asset.event.save()
    assert issue(library).status_code == 201
    seed = DownloadLicense.objects.get()
    others = []
    for _ in range(19):
        others.append(
            DownloadLicense(
                transfer_id=uuid.uuid4(),
                user=user,
                session=family,
                video_asset=asset,
                event_id=asset.event_id,
                association_id=asset.association_id,
                rendition_id=seed.rendition_id,
                media_version=asset.media_version,
                offline_valid_until=seed.offline_valid_until,
                validated_visibility_version=seed.validated_visibility_version,
            )
        )
    DownloadLicense.objects.bulk_create(others)
    DeviceSession.objects.update(expires_hard_at=timezone.now(), refresh_expires_at=timezone.now())
    if beat:
        expire_stale_sessions()
    pair = post(REVIEW, attempt(email=user.email, password="reviewer-test")).json()
    new = APIClient()
    new.credentials(HTTP_AUTHORIZATION="Bearer " + pair["access"], HTTP_X_DEVICE_ID=pair["device"]["device_id"])
    assert new.post(ROOT, data, format="json").status_code == 201


@pytest.mark.parametrize("mode", ["django", "xaccel"])
def test_cosmetic_edits_and_stale_grant(library, settings, mode):
    """Keep active transfers and streams working. Renew a stale epoch without discarding bytes."""
    settings.MEDIA_SERVE_MODE = mode
    client, asset, _ = library
    data = issue(library).json()
    stream = client.get(OBJECT + "playback/").json()["stream"]["url"]
    receiver = APIClient()
    urls = [data["url"], data["captions"][0]["url"]]
    for field, value in [("title", "Correction"), ("thumbnail", "new.jpg"), ("duration", 123), ("file_size", 5)]:
        setattr(asset, field, value)
        asset.save(update_fields=[field])
        for url in [stream, *urls]:
            response = receiver.get(url, HTTP_X_ACCEL_CAPABLE="1", HTTP_RANGE="bytes=3-")
            if mode == "xaccel":
                assert "X-Accel-Redirect" in response
            else:
                assert response.status_code == 206 and body(response)
    assert validate(client, item(data))["status"] == "updated"
    VideoAssetFactory(event=asset.event).delete()
    for url in urls:
        stale = receiver.get(url)
        assert stale.status_code == 401 and stale.json()["code"] == "download_token_expired"
    renewed = client.post(ROOT + data["license_id"] + "/renew-url/")
    assert renewed.status_code == 200
    for url in [renewed.json()["url"], renewed.json()["captions"][0]["url"]]:
        response = receiver.get(url, HTTP_X_ACCEL_CAPABLE="1")
        assert response.status_code == 200
        if mode == "django":
            assert body(response)


def test_client_version_and_reattestation(library):
    """Client state cannot revoke a live row. An exhausted grace window requires authentication."""
    client, _, _ = library
    entry = item(issue(library).json())
    entry["media_version"] += 1
    assert validate(client, entry)["status"] == "valid"
    DeviceSession.objects.update(last_attested_at=timezone.now() - timedelta(days=31))
    response = client.post(ROOT + "validate/", {"licenses": [entry]}, format="json")
    assert response.status_code == 401 and response.json()["code"] == "reattest_required"
    row = DownloadLicense.objects.get()
    assert not row.revoked_at and row.revision == 1


def test_caption_checksum_uses_storage_once(library, monkeypatch):
    """Issue and renewal read a non-filesystem track only once and sign distinct URLs."""
    client, _, _ = library
    storage = Mock(spec=Storage)
    storage.exists.return_value = True
    storage.size.return_value = len(VTT)
    storage.open.return_value = ContentFile(VTT)
    monkeypatch.setattr(VideoAsset.captions_file.field, "storage", storage)
    issued = issue(library).json()
    refreshed = client.post(ROOT + issued["license_id"] + "/renew-url/").json()
    storage.open.assert_called_once_with("en.vtt", "rb")
    storage.path.assert_not_called()
    assert issued["captions"][0]["url"] != refreshed["captions"][0]["url"]
    assert refreshed["captions"][0]["sha256"] == hashlib.sha256(VTT).hexdigest()


@pytest.mark.django_db(transaction=True)
def test_slashless_file_and_preserved_codes(rf):
    """CommonMiddleware must never send native transfers to a redirect target."""
    path = ROOT + str(uuid.uuid4()) + "/file?dt=invalid"
    response = APIClient().get(path)
    assert response.status_code >= 400 and len(response.content) <= 4096
    for status, code in [(401, "download_token_expired"), (410, "license_revoked")]:
        large = JsonResponse({"detail": "x" * 5000, "code": code}, status=status)
        stream = StreamingHttpResponse([large.content], status=status, content_type=large["Content-Type"])
        for original in (large, stream):
            bounded = download_errors(lambda _, value=original: value)(rf.get(path))
            assert bounded.status_code == status and len(bounded.content) <= 4096
            assert json.loads(bounded.content)["code"] == code


def test_validate_full_page_has_bounded_queries(library, django_assert_max_num_queries):
    """A 200-item page batches snapshots and writes and checks each distinct file once."""
    client, asset, _ = library
    seed = item(issue(library).json())
    template = DownloadLicense.objects.get()
    rows = []
    for _ in range(199):
        row = DownloadLicense(
            session_id=template.session_id, user_id=template.user_id, transfer_id=uuid.uuid4(),
            video_asset=asset, event_id=asset.event_id, association_id=asset.association_id,
            rendition_id=template.rendition_id, media_version=asset.media_version,
            offline_valid_until=template.offline_valid_until, validated_visibility_version=1,
        )
        rows.append(row)
    DownloadLicense.objects.bulk_create(rows)
    items = [seed] + [{**seed, "license_id": str(row.pk)} for row in rows]
    change_asset(asset.pk, title="Corrected title")
    with django_assert_max_num_queries(20), patch("events.services.downloads.available", return_value=True) as check:
        response = client.post(ROOT + "validate/", {"licenses": items}, format="json")
    check.assert_called_once()
    results = response.json()["results"]
    assert [entry["license_id"] for entry in results] == [entry["license_id"] for entry in items]
    assert all(entry["status"] == "updated" and entry["event"]["id"] == asset.event_id for entry in results)
    assert DownloadLicense.objects.filter(revision=2).count() == 200
