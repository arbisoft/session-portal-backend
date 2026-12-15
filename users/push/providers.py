"""Provider adapters return bounded outcome codes, never raw credential-bearing exceptions."""

import json
import time
import warnings
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Protocol

import firebase_admin
import httpx
import jwt
from firebase_admin import credentials, exceptions, messaging
from google.auth.exceptions import GoogleAuthError

from django.conf import settings

from users.push.preview import routing_bytes, seal

FALLBACK = {"title": "New session available", "body": "Open Sessions to see what's new"}
ROUTE = ("v", "origin_id", "session_id", "notification_id", "event_id", "type")
ACCEPTED, INVALID, FAILED, RETRY = "accepted", "invalid_token", "failed", "retry"


CONFIGURATION = {"apns_configuration", "fcm_configuration"}
APNS_CONFIG_REASONS = {
    "BadTopic", "TopicDisallowed", "DeviceTokenNotForTopic", "MissingTopic", "BadCertificate",
    "BadCertificateEnvironment", "InvalidProviderToken", "ExpiredProviderToken", "MissingProviderToken",
    "Forbidden", "TooManyProviderTokenUpdates",
}


@dataclass(frozen=True, repr=False)
class Message:
    """Keep sensitive provider data local to a single send."""

    provider: str
    token: str
    environment: str
    data: dict

    @property
    def revoke(self):
        """Revoke payloads are never visible alerts."""
        return self.data["type"] == "revoke"


class Provider(Protocol):
    """Boundary for live transports and deterministic test doubles."""

    def send_fcm(self, messages: list[Message]) -> list[tuple[str, str]]:
        """Return one result per registration, preserving request order."""

    def send(self, message: Message) -> tuple[str, str]:
        """Return outcome and sanitized error category."""


def alert(device, family, notice, badge):
    """Create a provider-independent payload, encrypting previews only on explicit opt-in."""
    route = ("1", settings.ORIGIN_ID, str(family.pk), str(notice.pk), str(notice.event_id), notice.type)
    routing_bytes(route)
    data = dict(zip(ROUTE, route))
    if badge is not None and family.preview_pubkey:
        data["pv"] = seal(
            family.preview_pubkey,
            family.preview_kid,
            route,
            {"title": notice.title, "body": notice.body, "badge": badge},
        )
    return Message(device.push_provider, device.push_token, device.apns_environment, data)


def fcm_message(message):
    """The mobile client registers FCM registration tokens, not Firebase installation IDs."""
    data = message.data.copy()
    collapse = None
    if not message.revoke:
        collapse = "ns-" + data["event_id"]
        data.update(
            channel_id="followed" if data["type"] == "followed_match" else "new_sessions",
            tag=collapse,
            fallback_title=FALLBACK["title"],
            fallback_body=FALLBACK["body"],
        )
        if "pv" in data:
            data["pv"] = json.dumps(data["pv"], separators=(",", ":"))
            if len(json.dumps(data).encode()) > 4096:
                del data["pv"]
    android = messaging.AndroidConfig(priority="high", collapse_key=collapse)
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore", r"^Message\.token is deprecated\. Use Message\.fid instead\.$", DeprecationWarning
        )
        return messaging.Message(token=message.token, data=data, android=android)


def fcm_outcome(error):
    """Only an explicit unregistered response authorizes pruning."""
    if error is None:
        return ACCEPTED, ""
    if isinstance(error, messaging.UnregisteredError):
        return INVALID, "unregistered"
    if isinstance(
        error,
        (
            exceptions.UnavailableError,
            exceptions.InternalError,
            exceptions.ResourceExhaustedError,
            exceptions.DeadlineExceededError,
        ),
    ):
        return RETRY, "fcm_transient"
    if isinstance(error, (exceptions.UnauthenticatedError, exceptions.PermissionDeniedError, GoogleAuthError)):
        return FAILED, "fcm_configuration"
    return FAILED, "invalid_argument" if isinstance(error, exceptions.InvalidArgumentError) else "fcm_rejected"


@lru_cache(maxsize=1)
def firebase_app():
    """Never fall back to ambient application default credentials."""
    credential = credentials.Certificate(settings.FCM_SERVICE_ACCOUNT_FILE)
    return firebase_admin.initialize_app(credential, {"httpTimeout": 10}, name="sessions-push")


def apns_payload(message):
    """APNs can render only the generic fallback, never a badge or staff text."""
    headers = {
        "apns-topic": settings.APNS_TOPIC,
        "apns-push-type": "background" if message.revoke else "alert",
        "apns-priority": "5" if message.revoke else "10",
    }
    if message.revoke:
        return headers, {"aps": {"content-available": 1}, **message.data}
    headers["apns-collapse-id"] = "ns-" + message.data["notification_id"]
    payload = {
        "aps": {"alert": FALLBACK, "sound": "default", "thread-id": message.data["type"], "mutable-content": 1},
        **message.data,
    }
    if len(json.dumps(payload).encode()) > 4096:
        payload.pop("pv", None)
    return headers, payload


def apns_outcome(response):
    """Only an individual destination failure warrants quarantine."""
    if response.status_code == 200:
        return ACCEPTED, ""
    try:
        reason = response.json().get("reason")
    except (ValueError, AttributeError):
        reason = None
    if response.status_code in (401, 403) or reason in APNS_CONFIG_REASONS:
        return FAILED, "apns_configuration"
    if response.status_code == 429 or response.status_code >= 500:
        return RETRY, "apns_transient"
    if response.status_code == 410 and reason == "Unregistered":
        return INVALID, "unregistered"
    if reason == "BadDeviceToken":
        return FAILED, "apns_quarantined"
    return FAILED, "apns_rejected"


class DirectProvider:
    """Reuse a bounded HTTP/2 client and refresh Apple's ES256 JWT after fifty minutes."""

    def __init__(self):
        self.client = httpx.Client(http2=True, timeout=10, trust_env=False)
        self.signing_lock = Lock()
        self.issued = 0
        self.bearer = None

    def authorize(self):
        """Read deployment-mounted key material only on a live APNs send."""
        now = int(time.time())
        if not self.bearer or not self.issued <= now < self.issued + 3000:
            if not all((settings.APNS_TOPIC, settings.APNS_TEAM_ID, settings.APNS_KEY_ID, settings.APNS_KEY_FILE)):
                raise ValueError("Missing APNs configuration")
            self.bearer = jwt.encode(
                {"iss": settings.APNS_TEAM_ID, "iat": now},
                Path(settings.APNS_KEY_FILE).read_bytes(),
                algorithm="ES256",
                headers={"kid": settings.APNS_KEY_ID},
            )
            self.issued = now
        return "bearer " + self.bearer

    @staticmethod
    def send_fcm(messages: list[Message]) -> list[tuple[str, str]]:
        """FCM returns responses in the same order as the individual data-only messages."""
        try:
            batch = messaging.send_each([fcm_message(message) for message in messages], app=firebase_app())
            return [fcm_outcome(response.exception) for response in batch.responses]
        except exceptions.FirebaseError as exc:
            return [fcm_outcome(exc)] * len(messages)
        except (OSError, ValueError, TypeError, GoogleAuthError):
            return [(FAILED, "fcm_configuration")] * len(messages)

    def send(self, message):
        """Do not propagate transport exceptions containing request URLs or payloads."""
        try:
            if message.provider == "fcm":
                return self.send_fcm([message])[0]
            if message.provider != "apns" or message.environment not in ("sandbox", "production"):
                return FAILED, "invalid_destination"
            host = "api.sandbox.push.apple.com" if message.environment == "sandbox" else "api.push.apple.com"
            headers, payload = apns_payload(message)
            with self.signing_lock:
                headers["authorization"] = self.authorize()
            response = self.client.post(f"https://{host}/3/device/{message.token}", json=payload, headers=headers)
            result = apns_outcome(response)
            if result[1] == "apns_configuration":
                with self.signing_lock:
                    self.bearer = None
            return result
        except (httpx.TransportError, TimeoutError, ConnectionError):
            return RETRY, "transport"
        except (OSError, ValueError, TypeError, jwt.PyJWTError, GoogleAuthError):
            return FAILED, f"{message.provider}_configuration"


@lru_cache(maxsize=1)
def transport() -> Provider:
    """Initialize HTTP clients lazily inside the worker process."""
    return DirectProvider()
