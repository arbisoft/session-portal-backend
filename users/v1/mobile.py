from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from django.conf import settings
from django.utils import timezone

from users.errors import MobileError
from users.identity import verify_google_proof
from users.review import authenticate_reviewer, check_backoff, prefix_key
from users.rotation import logout, use_refresh
from users.sessions import login
from users.throttles import LoginThrottle, RefreshThrottle, ReviewThrottle, RevokeThrottle
from users.tokens import read_refresh, request_refresh
from users.v1.serializers import (
    CurrentUserSerializer,
    GoogleLoginSerializer,
    LogoutSerializer,
    ReattestSerializer,
    RefreshSerializer,
    ReviewLoginSerializer,
    RevokeSerializer,
)


class PairSerializer(serializers.Serializer):
    """Return explicit expiry timestamps for both mobile tokens."""

    access = serializers.CharField()
    refresh = serializers.CharField()
    access_expires_at = serializers.DateTimeField()
    refresh_expires_at = serializers.DateTimeField()


class LoginProfileSerializer(CurrentUserSerializer):
    """Include the role selected for the new session."""

    role = serializers.CharField()

    class Meta(CurrentUserSerializer.Meta):
        fields = CurrentUserSerializer.Meta.fields + ("role",)


class LoginResponseSerializer(PairSerializer):
    """Return the family, offline revocation capability and registration snapshot."""

    session_id = serializers.UUIDField()
    revoke_credential = serializers.CharField()
    user = LoginProfileSerializer()
    device = inline_serializer(
        "RegistrationSnapshot",
        {
            "device_id": serializers.UUIDField(),
            "token_generation": serializers.IntegerField(),
            "registration_revision": serializers.IntegerField(),
        },
    )


class ProofView(GenericAPIView):
    """Accept credentials only in the request body and prohibit caching."""

    authentication_classes = []
    permission_classes = []
    http_method_names = ["post"]
    mobile_api = True

    def initial(self, request, *args, **kwargs):
        if "Authorization" in request.headers or {"st", "dt"}.intersection(request.query_params):
            raise MobileError("token_invalid")
        super().initial(request, *args, **kwargs)

    def validated(self, request):
        """Validate the endpoint payload and classify malformed ID tokens."""
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid() and "id_token" in serializer.errors:
            raise MobileError("google_token_invalid", 400)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def finalize_response(self, *args, **kwargs):
        response = super().finalize_response(*args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response


class GoogleLogin(ProofView):
    """Verify a staff Google identity before attempting installation binding."""

    serializer_class = GoogleLoginSerializer
    throttle_classes = [LoginThrottle]

    @extend_schema(responses=LoginResponseSerializer)
    def post(self, request):
        """Require a verified Google subject before looking up the installation."""
        if settings.REVIEW_ENVIRONMENT:
            raise MobileError("not_found", 404)
        data = self.validated(request)
        proof = verify_google_proof(data["id_token"], timezone.now())
        return Response(login(data, claims=proof))


class ReviewerLogin(ProofView):
    """Authenticate only on the isolated review deployment."""

    serializer_class = ReviewLoginSerializer
    throttle_classes = [ReviewThrottle]

    def check_throttles(self, request):
        if not settings.REVIEW_ENVIRONMENT:
            raise MobileError("not_found", 404)
        if isinstance(request.data, dict) and isinstance(request.data.get("email"), str):
            check_backoff(prefix_key(request, request.data["email"].strip()))
        super().check_throttles(request)

    @extend_schema(responses=LoginResponseSerializer)
    def post(self, request):
        """Check the password and account deadline before allocating a session."""
        data = self.validated(request)
        reviewer = authenticate_reviewer(request, data["email"], data["password"])
        return Response(login(data, reviewer=reviewer))


class Refresh(ProofView):
    """Rotate a mobile credential or replay the preceding rotation."""

    serializer_class = RefreshSerializer
    throttle_classes = [RefreshThrottle]

    def process(self, request, reattest=False):
        # A stale refresh must revoke its family even if the accompanying proof is malformed.
        """Commit any denial side effects before raising the API error."""
        payload = request_refresh(request)
        data = request.data if reattest else self.validated(request)
        result = use_refresh(payload, data, request.headers.get("X-Device-Id"), reattest=reattest)
        if isinstance(result, MobileError):
            raise result
        return Response(result, status=204 if reattest else 200)

    @extend_schema(responses=PairSerializer)
    def post(self, request):
        """Rotate once per refresh token and replay the result during grace."""
        return self.process(request)


class Reattest(Refresh):
    """Renew the proof of identity for an existing family."""

    serializer_class = ReattestSerializer

    @extend_schema(responses={204: None})
    def post(self, request):
        if settings.REVIEW_ENVIRONMENT:
            raise MobileError("not_found", 404)
        return self.process(request, True)


class Logout(ProofView):
    """Sign out with a refresh token even when the access token has expired."""

    serializer_class = LogoutSerializer

    @extend_schema(responses={204: None})
    def post(self, request):
        """Close a family using its signed refresh credential."""
        logout(payload=read_refresh(self.validated(request)["refresh"]))
        return Response(status=204)


class OfflineLogout(ProofView):
    """Complete deferred sign-out with a single-purpose capability."""

    serializer_class = RevokeSerializer
    throttle_classes = [RevokeThrottle]

    @extend_schema(responses={204: None})
    def post(self, request):
        """Use the revocation capability without granting account access."""
        logout(**self.validated(request))
        return Response(status=204)
