import uuid
from datetime import timedelta

import pytest
from rest_framework.test import APIClient

from django.core.cache import cache
from django.utils import timezone

from events.factories import EventFactory, VideoAssetFactory
from events.services.eligibility import change_asset
from users.models import DeviceSession, UserDevice
from users.sessions import digest
from users.tests.test_mobile import LOGIN, attempt, credentials, post, proof

ME = "/api/v1/me/"
DEVICES = ME + "devices/"


@pytest.fixture
def mobile(monkeypatch):
    """Keep proof time deterministic and external identity providers offline."""
    cache.clear()
    monkeypatch.setattr("users.v1.mobile.verify_google_proof", proof)
    monkeypatch.setattr("users.rotation.verify_google_proof", recovery_proof)
    return Phone


def recovery_proof(token, now):
    """Allow ordered proof fixtures within the permitted future skew."""
    return proof(token, now + timedelta(seconds=int(token.split(":")[1])))


def uid():
    """Return a canonical operation ID."""
    return str(uuid.uuid4())


class Phone:
    """Exercise authenticated mobile HTTP requests, including replacement and recovery."""

    def __init__(self, name="one", platform="ios"):
        self.login = attempt(id_token=name, device={"device_id": uid(), "platform": platform})
        self.did = self.login["device"]["device_id"]
        self.url = DEVICES + self.did + "/"
        self.sign_in(name)

    def sign_in(self, name):
        """Start a new family without changing the installation secret."""
        self.login.update(id_token=name, login_attempt_id=uid(), login_seq=self.login["login_seq"] + 1)
        result = post(LOGIN, self.login)
        assert result.status_code == 200, result.data
        self.pair = result.data
        self.sid = result.data["session_id"]
        self.client = APIClient()
        self.client.credentials(HTTP_X_DEVICE_ID=self.did, HTTP_AUTHORIZATION="Bearer " + self.pair["access"])

    @property
    def device(self):
        """Read persisted counters and credentials."""
        return UserDevice.objects.get(pk=self.did)

    @property
    def family(self):
        """Fetch fresh sign-in state."""
        return DeviceSession.objects.get(pk=self.sid)

    def intent(self, token="shared", **changes):
        """Construct a registration from the last authoritative snapshot."""
        snapshot = self.client.get(self.url).json()
        ios = self.login["device"]["platform"] == "ios"
        return {
            "operation_id": uid(),
            "session_id": self.sid,
            "push_token": token,
            "push_provider": "apns" if ios else "fcm",
            "apns_environment": "sandbox" if ios else "",
            "expected_registration_revision": snapshot["registration_revision"],
            "expected_token_generation": snapshot["token_generation"],
            "notifications_enabled": True,
            "app_version": "1.2.0",
            "os_version": "16",
            "timezone": "UTC",
            "locale": "en",
            "local_unread": 2,
            **changes,
        }

    def put(self, data=None):
        """Send the original or a freshly constructed registration."""
        return self.client.put(self.url, data or self.intent(), format="json")

    def confirm(self, seconds=3, token="shared"):
        """Return both halves of a foreground recovery without committing the PUT."""
        data = self.intent(token, recovery_id=uid())
        recovery = dict(
            operation_id=data["operation_id"], recovery_id=data["recovery_id"], token_hash=digest(token)
        )
        body = dict(
            credentials(self.login, self.pair),
            id_token=f"{self.login['id_token']}:{seconds}:{uid()}",
            push_recovery=recovery,
        )
        assert post("reattest/", body, self.did).status_code == 204
        return body, data


def publish(**kwargs):
    """Certify an attached source through the eligibility service."""
    event = EventFactory(**kwargs)
    asset = VideoAssetFactory(event=event, video_file="talk.mp4")
    change_asset(asset.pk, playable_on_mobile=True)
    event.refresh_from_db()
    return event
