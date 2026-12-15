from rest_framework.exceptions import APIException


class MobileError(APIException):
    """A stable, client-actionable failure with no credential data."""

    def __init__(self, code, status=401, **extra):
        self.status_code = status
        super().__init__(code.replace("_", " ").capitalize() + ".", code)
        self.extra = extra


def api_error(exc, context):
    """Preserve legacy error payloads and expose stable codes to mobile callers."""
    from rest_framework.views import exception_handler  # pylint: disable=import-outside-toplevel

    response = exception_handler(exc, context)
    if response is None:
        return None
    if isinstance(exc, MobileError):
        response.data = {"detail": str(exc.detail), "code": exc.get_codes(), **exc.extra}
        if "retry_after" in exc.extra:
            response["Retry-After"] = str(exc.extra["retry_after"])
    elif getattr(context["view"], "mobile_api", False):
        if isinstance(response.data, dict) and "code" in response.data:
            response.data = {key: response.data[key] for key in ("detail", "code")}
            return response
        detail = getattr(exc, "detail", None)
        response.data = {
            "detail": str(detail) if isinstance(detail, str) else "Invalid request.",
            "code": getattr(detail, "code", "invalid"),
        }
    return response
