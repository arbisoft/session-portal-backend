import json
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from google.auth import exceptions

from django.core.cache import cache
from django.utils import timezone

from users.errors import MobileError
from users.identity import ISSUER, resolve_google, verify_google_proof
from users.models import GoogleIdentity, User


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.mark.parametrize(
    "iat,exp,valid",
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
def test_signed_google_boundaries(settings, monkeypatch, signing_key, iat, exp, valid):
    now = datetime(2026, 12, 15, tzinfo=UTC)
    monkeypatch.setattr("google.auth._helpers.utcnow", lambda: now.replace(tzinfo=None))
    settings.GOOGLE_OAUTH_CLIENT_IDS = ["web"]
    public = signing_key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    cache.set("google:oauth-certificates", json.dumps({"fixture": public.decode()}).encode())
    token = jwt.encode(
        dict(
            iss="accounts.google.com",
            sub="1234",
            email="test@arbisoft.com",
            hd="arbisoft.com",
            aud="web",
            email_verified=True,
            iat=now + timedelta(seconds=iat),
            exp=now + timedelta(seconds=exp),
        ),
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
    def fail(*args, **kwargs):
        raise exceptions.TransportError

    monkeypatch.setattr("users.identity.CertificateRequest.__call__", fail)
    with pytest.raises(MobileError) as failure:
        verify_google_proof("token", timezone.now())
    assert failure.value.status_code == 503


@pytest.mark.django_db
def test_legacy_seed_and_recycling():
    user = User.objects.create_user(username="person@example.org_123", email="person@example.org")
    original = dict(email=user.email, sub="123")
    with pytest.raises(MobileError):
        resolve_google(original)
    assert resolve_google(original, seed_user_id=user.pk) == user
    assert resolve_google(dict(original, email="new@example.org")) == user
    with pytest.raises(MobileError):
        resolve_google(dict(original, sub="999"))
    assert GoogleIdentity.objects.count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("privileged", [True, False])
def test_quarantine(privileged):
    user = User.objects.create_user(
        username="person@example.org_123",
        email="person@example.org",
        is_staff=privileged,
        date_joined=timezone.now() - timedelta(days=1 if privileged else 91),
    )
    with pytest.raises(MobileError):
        resolve_google(dict(email=user.email, sub="123"), seed_user_id=user.pk)
    assert not GoogleIdentity.objects.exists()


def test_logging_filters():
    import logging

    from arbisoft_sessions_portal.privacy import SafeLog, before_breadcrumb, before_send

    sentinel = "private-sentinel"
    event = dict(
        request={"query_string": "st=" + sentinel, "data": {"installation_secret": sentinel}},
        breadcrumbs={"values": [{"message": sentinel}]},
        message=sentinel,
        exception={"values": [{"type": "ValueError", "value": sentinel}]},
    )
    assert sentinel not in json.dumps(before_send(event))
    assert before_breadcrumb(event, None) is None
    record = logging.LogRecord("django.request", 40, "", 1, "GET /?search=%s", (sentinel,), None)
    assert SafeLog().filter(record)
    assert sentinel not in record.getMessage()
