from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.generics import GenericAPIView

from users.errors import MobileError
from users.tokens import MobileJWTAuthentication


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

    authentication_classes = [MobileJWTAuthentication]
    mobile_api = True
    pagination_class = None
    filter_backends = []

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not getattr(request, "family", None):
            raise MobileError("token_invalid")

    def finalize_response(self, *args, **kwargs):
        response = super().finalize_response(*args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    def validated(self, request):
        """Validate the submitted mutation against its route schema."""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data
