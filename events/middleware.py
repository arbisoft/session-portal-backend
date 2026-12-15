"""Bound failed transfer responses even when errors arise outside DRF."""

import re

from django.http import HttpResponse, JsonResponse

DOWNLOAD_OBJECT = re.compile(r"^/api/v1/(?:me/downloads/[^/]+/file/|events/videoasset/[^/]+/captions/[^/]+)$")


def download_errors(get_response):
    """Enforce the per-attempt error budget and never redirect native media requests."""

    def middleware(request):
        response = get_response(request)
        if not DOWNLOAD_OBJECT.fullmatch(request.path_info):
            return response
        if response.status_code in (409, 412):
            response = HttpResponse(status=response.status_code)
        elif 300 <= response.status_code < 400 or (
            response.status_code >= 400 and (response.streaming or len(response.content) > 4096)
        ):
            status = response.status_code if response.status_code >= 400 else 503
            response.close()
            response = JsonResponse({"detail": "Download failed.", "code": "invalid"}, status=status)
        response["Cache-Control"] = "private, no-store"
        return response

    return middleware
