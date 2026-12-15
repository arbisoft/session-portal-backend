from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt
from drf_spectacular.contrib.rest_framework_simplejwt import SimpleJWTScheme
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.state import token_backend
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from django.conf import settings
from django.utils import timezone

from users.errors import MobileError
from users.models import REVIEWERS, DeviceSession


class MobileAccessToken(AccessToken):
    """Short-lived mobile bearer credential."""

    lifetime = timedelta(minutes=15)


class MobileRefreshToken(RefreshToken):
    """Sliding mobile credential with its own access lifetime."""

    lifetime = timedelta(days=30)
    access_token_class = MobileAccessToken


def as_time(stamp):
    """Convert a JWT epoch timestamp to an aware UTC value."""
    return datetime.fromtimestamp(stamp, UTC)


def mint_pair(family, now):
    """Mobile refresh tokens are tracked by JTI, never persisted as plaintext OutstandingTokens."""
    refresh = MobileRefreshToken()
    refresh.payload.update(
        iss=settings.MOBILE_JWT_ISSUER,
        cli="mobile",
        uid=family.user_id,
        fam=str(family.id),
        did=str(family.device_id),
    )
    access = refresh.access_token
    for token in (refresh, access):
        deadline = now + token.lifetime
        if family.expires_hard_at:
            deadline = min(deadline, family.expires_hard_at, family.user.profile.reviewer_expires_at)
        token["exp"] = int(deadline.timestamp())
    family.current_jti = refresh["jti"]
    family.refresh_expires_at = as_time(refresh["exp"])
    family.last_seen_at = now
    return {
        "access": str(access),
        "refresh": str(refresh),
        "access_expires_at": as_time(access["exp"]).isoformat(),
        "refresh_expires_at": family.refresh_expires_at.isoformat(),
    }


def valid_user_id(value):
    """Reject booleans, strings and out-of-range IDs before looking up a principal."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value < 2**63


def read_refresh(raw):
    """Authenticate the credential now. Decide expiry only after locking its family."""
    backend = token_backend
    try:
        payload = jwt.decode(
            raw,
            backend.get_verifying_key(raw),
            algorithms=[backend.algorithm],
            issuer=settings.MOBILE_JWT_ISSUER,
            audience=backend.audience,
            options={"verify_exp": False, "require": ["exp", "jti", "uid", "did", "fam", "iat"]},
        )
        if (
            payload.get("token_type") != "refresh"
            or payload.get("cli") != "mobile"
            or not isinstance(payload["exp"], int)
            or not valid_user_id(payload["uid"])
            or not isinstance(payload["jti"], str)
        ):
            raise ValueError
        UUID(payload["did"])
        UUID(payload["fam"])
        return payload
    except (jwt.PyJWTError, ValueError, TypeError, AttributeError) as exc:
        raise MobileError("token_invalid") from exc


def request_refresh(request):
    """Verify a refresh once, whether or not the family throttle runs."""
    if not hasattr(request, "verified_refresh"):
        raw = request.data.get("refresh") if isinstance(request.data, dict) else None
        request.verified_refresh = read_refresh(raw)
    return request.verified_refresh


def device_id(header):
    """Accept UUID casing differences and classify malformed headers as invalid credentials."""
    try:
        return UUID(header)
    except (TypeError, ValueError, AttributeError) as exc:
        raise MobileError("token_invalid") from exc


def reviewer_deadline(user, *, request=None):
    """Require current group membership and reject privileged accounts."""
    if request is not None:
        if not hasattr(request, "reviewer_deadlines"):
            request.reviewer_deadlines = {}
        if user.pk in request.reviewer_deadlines:
            return request.reviewer_deadlines[user.pk]
    if not user.is_active or user.is_staff or user.is_superuser or not user.groups.filter(name=REVIEWERS).exists():
        deadline = None
    else:
        deadline = getattr(getattr(user, "profile", None), "reviewer_expires_at", None)
    if request is not None:
        request.reviewer_deadlines[user.pk] = deadline
    return deadline


def family_error(family, now, *, request=None):
    """Classify confirmed denials before ordinary sliding expiry."""
    if family.revoked_at:
        return "session_replaced" if family.revoke_reason == "replaced" else "token_revoked"
    if not family.user.is_active or (family.kind == "reviewer") != settings.REVIEW_ENVIRONMENT:
        return "account_inactive"
    if family.kind == "reviewer":
        deadline = reviewer_deadline(family.user, request=request)
        if not deadline or deadline <= now or not family.expires_hard_at:
            return "session_expired_hard"
    if family.expires_hard_at and family.expires_hard_at <= now:
        return "session_expired_hard"
    if family.expired_at or family.refresh_expires_at <= now or family.device.active_session_id != family.id:
        return "token_invalid"
    return None


class WebJWTAuthentication(JWTAuthentication):
    """One signed access-token dispatcher. Unknown clients never fall through to web."""

    def authenticate(self, request):
        if "st" in request.query_params or "dt" in request.query_params:
            raise MobileError("token_invalid")
        return super().authenticate(request)

    def get_user(self, validated_token):
        if (
            "cli" in validated_token
            or settings.REVIEW_ENVIRONMENT
            or any(name in validated_token for name in ("uid", "fam", "did"))
            or validated_token.get("iss", settings.MOBILE_JWT_ISSUER) != settings.MOBILE_JWT_ISSUER
        ):
            raise MobileError("token_invalid")
        return super().get_user(validated_token)


class MobileJWTAuthentication(WebJWTAuthentication):
    """Require the active device binding for mobile access on shared routes."""

    def authenticate(self, request):
        if "st" in request.query_params or "dt" in request.query_params:
            raise MobileError("token_invalid")
        header = self.get_header(request)
        if not header:
            return None
        raw = self.get_raw_token(header)
        if not raw:
            raise MobileError("token_invalid")
        token = self.get_validated_token(raw)
        if "cli" not in token and not settings.REVIEW_ENVIRONMENT:
            return self.get_user(token), token
        if (
            token.get("cli") != "mobile"
            or token.get("iss") != settings.MOBILE_JWT_ISSUER
            or not valid_user_id(token.get("uid"))
            or "user_id" in token
            or token.get("did") != str(device_id(request.headers.get("X-Device-Id")))
        ):
            raise MobileError("token_invalid")
        try:
            family = DeviceSession.objects.select_related("device", "user", "user__profile").get(
                pk=UUID(token["fam"]), device_id=UUID(token["did"]), user_id=token["uid"]
            )
        except (DeviceSession.DoesNotExist, KeyError, TypeError, ValueError, AttributeError) as exc:
            raise MobileError("token_invalid") from exc
        error = family_error(family, timezone.now(), request=request)
        if error:
            raise MobileError(error)
        request.family = family
        return family.user, token


class AccessScheme(SimpleJWTScheme):
    """Document web-only bearer authentication."""

    target_class = "users.tokens.WebJWTAuthentication"


class SharedAccessScheme(SimpleJWTScheme):
    """Document routes accepting either access token class."""

    target_class = "users.tokens.MobileJWTAuthentication"
    name = "sharedAccess"


class GrantScheme(SimpleJWTScheme):
    """Document receiver grants and the optional web streaming credential."""

    target_class = "events.v1.playback.MediaAuthentication"
    name = "mediaGrant"

    def get_security_definition(self, auto_schema):
        return {"type": "apiKey", "in": "query", "name": "st"}

    def get_security_requirement(self, auto_schema):
        requirements = [{"mediaGrant": []}]
        if auto_schema.view.purpose == "stream":
            requirements.append({"jwtAuth": []})
        return requirements
