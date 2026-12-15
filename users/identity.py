import logging
import uuid
from datetime import timedelta
from types import SimpleNamespace

import jwt
from google.auth import exceptions
from google.auth.transport.requests import Request
from google.oauth2 import id_token

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.utils import timezone

from users.errors import MobileError
from users.models import GoogleIdentity, User, UserProfile

ISSUER = "https://accounts.google.com"
logger = logging.getLogger("asp_api")


def advisory_lock(namespace, value):
    """Serialize competing operations on a logical key until commit."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))", [namespace, str(value)])


class CertificateRequest(Request):  # pylint: disable=too-few-public-methods
    """Cache only public Google certificates, never a token verification result."""

    def __call__(self, url, method="GET", body=None, headers=None, timeout=5, **kwargs):
        key = "google:oauth-certificates"
        data = cache.get(key)
        if data is None:
            response = super().__call__(url, method=method, body=body, headers=headers, timeout=timeout, **kwargs)
            if response.status != 200:
                raise exceptions.TransportError("Certificate service unavailable")
            data = response.data
            cache.set(key, data, 300)
        return SimpleNamespace(data=data, status=200)


def verify_google_proof(token, now):
    """Validate a recent Google ID token and canonicalize the issuer."""
    try:
        claims = id_token.verify_oauth2_token(token, CertificateRequest(), audience=None, clock_skew_in_seconds=30)
        timestamp = int(now.timestamp())
        validate_email(claims["email"])
        if not (
            claims["iss"] in (ISSUER, "accounts.google.com")
            and claims["aud"] in settings.GOOGLE_OAUTH_CLIENT_IDS
            and claims["email_verified"] is True
            and isinstance(claims["sub"], str)
            and 0 < len(claims["sub"]) <= 255
            and timestamp <= claims["exp"]
            and timestamp - 300 <= claims["iat"] <= timestamp + 30
        ):
            raise ValueError
    except exceptions.TransportError as exc:
        raise MobileError("google_unavailable", 503) from exc
    except (
        exceptions.GoogleAuthError,
        jwt.PyJWTError,
        ValidationError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as exc:
        raise MobileError("google_token_invalid", 400) from exc
    if settings.ALLOW_ONLY_INTERNAL_USERS and claims.get("hd") not in settings.ALLOWED_GOOGLE_HD:
        raise MobileError("domain_not_allowed", 403)
    return {**claims, "iss": ISSUER}


def conflict():
    """Reject competing claims without exposing personal information."""
    logger.error("Google identity conflict requires audited reconciliation")
    raise MobileError("identity_conflict", 409)


def seed_issue(user, sub):
    """Use legacy usernames only as historical evidence during import."""
    if user.last_login and user.last_login < timezone.now() - timedelta(days=90):
        return "dormant"
    if user.username.lower().startswith(user.email.lower() + "_") and not user.username.endswith("_" + sub):
        return "legacy_mismatch"
    if User.objects.filter(username__endswith="_" + sub).exclude(pk=user.pk).exists():
        return "legacy_collision"
    return None


def first_link(claims, matches, seed_user_id, legacy_web, release):
    """Allow the legacy web flow to adopt an unbound account after Google authentication."""
    sub, email = claims["sub"], claims["email"]
    if seed_user_id is not None:
        user = User.objects.select_for_update().get(pk=seed_user_id)
        if user.email.lower() != email or matches.exclude(pk=user.pk).exists():
            conflict()
        if not release and (issue := seed_issue(user, sub)):
            raise MobileError(issue, 400)
    elif matches.exists():
        if not legacy_web:
            conflict()
        user = User.objects.select_for_update().filter(email__iexact=email).order_by("pk").first()
        if not user or matches.filter(google_identity__isnull=False).exists():
            conflict()
    else:
        user = User.objects.create_user(
            username=f"google_{uuid.uuid4().hex}",
            email=email,
            first_name=claims.get("given_name", "")[:150],
            last_name=claims.get("family_name", "")[:150],
        )
    GoogleIdentity.objects.create(user=user, iss=ISSUER, sub=sub, email_at_link=email)
    return user


@transaction.atomic
def resolve_google(claims, *, seed_user_id=None, legacy_web=False, release=False):
    """Serialize verified links and retain ownership of previously linked addresses."""
    sub = claims["sub"]
    email = claims["email"].strip().lower()
    if not sub or len(sub) > 255 or not email or len(email) > 254:
        raise MobileError("google_token_invalid", 400)
    advisory_lock("google-sub", sub)
    advisory_lock("google-email", email)
    identity = GoogleIdentity.objects.select_for_update().filter(iss=ISSUER, sub=sub).first()
    matches = User.objects.filter(Q(email__iexact=email) | Q(google_identity__email_at_link__iexact=email))
    try:
        if identity:
            user = User.objects.select_for_update().get(pk=identity.user_id)
            if seed_user_id not in (None, user.pk) or (seed_user_id and user.email.lower() != email):
                conflict()
            if user.email.lower() != email:
                if matches.exclude(pk=user.pk).exists():
                    conflict()
                user.email = email
                user.save(update_fields=["email"])
        else:
            user = first_link({**claims, "email": email}, matches, seed_user_id, legacy_web, release)
    except IntegrityError:
        conflict()
    if not user.is_active:
        raise MobileError("account_inactive", 403)
    if claims.get("picture"):
        UserProfile.objects.update_or_create(user=user, defaults={"avatar_url": claims["picture"][:2048]})
    return user
