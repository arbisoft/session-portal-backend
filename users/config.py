import re

from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.http import JsonResponse

from arbisoft_sessions_portal.celery import app
from users.directory import age_seconds
from users.errors import MobileError
from users.models import PLATFORMS, MobileAppConfig


class ConfigSerializer(serializers.ModelSerializer):
    """Include the network policy selected by the deployment."""

    network_mode = serializers.SerializerMethodField()

    class Meta:
        model = MobileAppConfig
        exclude = ["id", "platform"]

    def get_network_mode(self, _obj) -> str:
        """Only the isolated review service is public."""
        return "public" if settings.REVIEW_ENVIRONMENT else "vpn"


def app_config(platform):
    """Cache platform configuration separately for each environment."""
    if platform not in dict(PLATFORMS):
        raise MobileError("invalid", 400)
    key = f"app-config:{platform}:{settings.REVIEW_ENVIRONMENT}"
    data = cache.get(key)
    if data is None:
        config = MobileAppConfig.objects.filter(platform=platform).first() or MobileAppConfig(platform=platform)
        data = dict(ConfigSerializer(config).data)
        cache.set(key, data, 60)
    return data


class AppConfigView(GenericAPIView):
    """Provide the unauthenticated reachability and upgrade probe."""

    authentication_classes = []
    permission_classes = []
    http_method_names = ["get"]
    serializer_class = ConfigSerializer
    mobile_api = True

    @extend_schema(
        parameters=[
            OpenApiParameter("platform", str, required=True, enum=["ios", "android"]),
            OpenApiParameter("version", str),
        ]
    )
    def get(self, request):
        """Return the latest cached policy for this platform."""
        return Response(
            app_config(request.query_params.get("platform")), headers={"Cache-Control": "public, max-age=300"}
        )


def health(request):
    """Check the primary database, broker, cache and scheduler heartbeat."""
    if request.method != "GET" or settings.REVIEW_ENVIRONMENT:
        return JsonResponse({"detail": "Not found."}, status=404)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        cache.get("health-check")
        with app.connection_for_write(connect_timeout=2) as broker:
            broker.ensure_connection(max_retries=0)
        result = {"healthy": True, "beat": bool(cache.get("beat:heartbeat"))}
        if settings.DIRECTORY_ENABLED:
            age = age_seconds()
            result["directory_age_seconds"] = age
            result["healthy"] = age is not None and age <= 86400
    except Exception:  # pylint: disable=broad-exception-caught
        return JsonResponse({"healthy": False}, status=503)
    return JsonResponse(result, status=200 if result["healthy"] else 503)


def version_tuple(version):
    """Compare release components numerically."""
    if len(version) > 32 or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise MobileError("invalid", 400)
    return tuple(map(int, version.split(".")))


EXEMPT = {"/api/v1/app-config/", "/api/v1/users/logout/", "/api/v1/users/logout/revoke/"}
STAFF_ONLY = {
    "/api/v1/users/login",
    "/api/v1/users/login/email",
    "/api/v1/users/login/google-id-token/",
    "/api/v1/users/reattest/",
    "/api/v1/users/search/",
}


def mobile_policy(get_response):
    """Apply environment, maintenance and version gates before processing credentials."""

    def middleware(request):
        path = request.path_info
        if settings.REVIEW_ENVIRONMENT and (path in STAFF_ONLY or path.startswith("/media/")):
            return JsonResponse({"code": "not_found", "detail": "Not found."}, status=404)
        if (
            settings.EVENT_WRITES_FROZEN
            and request.method == "POST"
            and (path == "/api/v1/events/" or path.startswith("/admin/events/event/"))
        ):
            return JsonResponse(
                {"code": "maintenance", "detail": "Event writes are paused."},
                status=503,
                headers={"Retry-After": "60"},
            )
        version = request.headers.get("X-App-Version")
        if version is not None and path.startswith("/api/v1/") and path not in EXEMPT:
            try:
                config = app_config(request.headers.get("X-Platform"))
                if version_tuple(version) < version_tuple(config["min_supported_version"]):
                    raise MobileError("app_update_required", 426)
            except MobileError as exc:
                return JsonResponse({"detail": exc.detail, "code": exc.get_codes()}, status=exc.status_code)
        return get_response(request)

    return middleware
