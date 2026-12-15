from drf_spectacular.contrib.rest_framework_simplejwt import SimpleJWTScheme
from drf_spectacular.openapi import AutoSchema
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.generics import GenericAPIView

from users.errors import MobileError
from users.tokens import MobileJWTAuthentication


class PersonalAuthentication(MobileJWTAuthentication):
    """Forbid shared-route web tokens on mobile-only resources."""

    def authenticate(self, request):
        identity = super().authenticate(request)
        if not identity or not getattr(request, "family", None):
            raise MobileError("token_invalid")
        return identity


class PersonalAccessScheme(SimpleJWTScheme):
    """Describe the installation-bound credential separately from shared access."""

    target_class = "users.v1.personal.PersonalAuthentication"
    name = "mobileAccess"


class PersonalSchema(AutoSchema):
    """Include the generation guard on DELETE, which spectacular normally omits."""

    def _get_request_body(self, direction="request"):
        if self.method == "DELETE":
            schema = self.resolve_serializer(self.get_request_serializer(), direction).ref
            return {"required": True, "content": {"application/json": {"schema": schema}}}
        return super()._get_request_body(direction)


class ErrorSerializer(serializers.Serializer):
    """Stable machine-readable mobile denial."""

    code = serializers.CharField()
    detail = serializers.CharField()


@extend_schema(
    parameters=[
        OpenApiParameter("X-Device-Id", str, OpenApiParameter.HEADER, required=True),
        OpenApiParameter("X-App-Version", str, OpenApiParameter.HEADER),
        OpenApiParameter("X-Platform", str, OpenApiParameter.HEADER, enum=["ios", "android"]),
    ]
)
class PersonalView(GenericAPIView):
    """Limit account operations to mobile credentials with a live installation."""

    schema = PersonalSchema()
    authentication_classes = [PersonalAuthentication]
    mobile_api = True
    pagination_class = None
    filter_backends = []

    def finalize_response(self, *args, **kwargs):
        response = super().finalize_response(*args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    def validated(self, request):
        """Validate the submitted mutation against its route schema."""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data
