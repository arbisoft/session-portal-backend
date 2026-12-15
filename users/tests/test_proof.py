# pylint: disable=redefined-outer-name
import json
import logging
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from google.auth import exceptions

from django.core.cache import cache
from django.utils import timezone

from arbisoft_sessions_portal.privacy import SafeLog, before_breadcrumb, before_send
from users.errors import MobileError
from users.identity import ISSUER, resolve_google, verify_google_proof
from users.models import GoogleIdentity, User


@pytest.fixture(scope="module")
def signing_key():
    """Sign test proofs locally without contacting Google."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.mark.parametrize(
    "boundary",
    [
        (2, 60, True),
        (30, 60, True),
        (31, 60, False),
        (-10, 0, True),
        (-10, -1, False),
        (-300, 60, True),
        (-301, 60, False),
    ],
)
def test_signed_google_boundaries(settings, monkeypatch, signing_key, boundary):
    """Exercise skew and freshness limits with real signatures."""
    iat, exp, valid = boundary
    now = datetime(2026, 12, 15, tzinfo=UTC)
    monkeypatch.setattr("google.auth._helpers.utcnow", lambda: now.replace(tzinfo=None))
    settings.GOOGLE_OAUTH_CLIENT_IDS = ["web"]
    public = signing_key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    cache.set("google:oauth-certificates", json.dumps({"fixture": public.decode()}).encode())
    token = jwt.encode(
        {
            "iss": "accounts.google.com",
            "sub": "1234",
            "email": "test@arbisoft.com",
            "hd": "arbisoft.com",
            "aud": "web",
            "email_verified": True,
            "iat": now + timedelta(seconds=iat),
            "exp": now + timedelta(seconds=exp),
        },
        signing_key,
        algorithm="RS256",
        headers={"kid": "fixture"},
    )
    if valid:
        assert verify_google_proof(token, now)["iss"] == ISSUER
    else:
        with pytest.raises(MobileError) as failure:
            verify_google_proof(token, now)
        assert failure.value.get_codes() == "google_token_invalid"


def test_unavailable(monkeypatch):
    """Distinguish certificate service outages from invalid proofs."""

    def fail(*args, **kwargs):
        raise exceptions.TransportError

    monkeypatch.setattr("users.identity.CertificateRequest.__call__", fail)
    with pytest.raises(MobileError) as failure:
        verify_google_proof("token", timezone.now())
    assert failure.value.status_code == 503


@pytest.mark.django_db
def test_legacy_seed_and_recycling():
    """Prevent a recycled email address from inheriting an existing identity."""
    user = User.objects.create_user(username="person@example.org_123", email="person@example.org")
    original = {"email": user.email, "sub": "123"}
    with pytest.raises(MobileError):
        resolve_google(original)
    assert resolve_google(original, seed_user_id=user.pk) == user
    assert resolve_google(dict(original, email="new@example.org")) == user
    with pytest.raises(MobileError):
        resolve_google(dict(original, sub="999"))
    assert GoogleIdentity.objects.count() == 1


def test_logging_filters():
    """Strip credentials and search text from errors and breadcrumbs."""

    sentinel = "private-sentinel"
    event = {
        "request": {"query_string": "st=" + sentinel, "data": {"installation_secret": sentinel}},
        "breadcrumbs": {"values": [{"message": sentinel}]},
        "message": sentinel,
        "exception": {"values": [{"type": "ValueError", "value": sentinel}]},
    }
    assert sentinel not in json.dumps(before_send(event))
    assert before_breadcrumb(event, None) is None
    record = logging.LogRecord("django.request", 40, "", 1, "GET /?search=%s", (sentinel,), None)
    assert SafeLog().filter(record)
    assert sentinel not in record.getMessage()


def test_sanitized_application_traceback():
    """Preserve frames across handlers without exception text, source lines or locals."""
    sentinel = "private-sentinel"

    def failing_operation():
        raise ValueError(sentinel)

    with pytest.raises(ValueError) as failure:
        failing_operation()
    info = (failure.type, failure.value, failure.value.__traceback__)
    record = logging.LogRecord("asp_api", logging.ERROR, "", 1, "Operation failed", (), info)
    record.exc_text = "cached raw exception " + sentinel
    for _ in range(2):
        SafeLog().filter(record)
        rendered = logging.Formatter().format(record)
        assert "failing_operation:" in rendered and "test_sanitized_application_traceback:" in rendered
        assert sentinel not in rendered and "ValueError" not in rendered
        assert record.exc_info is None
