"""Bound failed transfer responses even when errors arise outside DRF."""

import json
import re

from django.http import JsonResponse

DOWNLOAD_OBJECT = re.compile(r"^/api/v1/(?:me/downloads/[^/]+/file/?|events/videoasset/[^/]+/captions/[^/]+)$")


def error_code(response) -> str:
    """Keep actionable JSON codes without buffering unbounded streams or reflecting arbitrary text."""
    data = getattr(response, "data", None)
    if data is None and "json" in response.get("Content-Type", ""):
        if response.streaming:
            if response.is_async:
                return "invalid"
            payload = bytearray()
            for chunk in response.streaming_content:
                if len(payload) + len(chunk) > 65536:
                    return "invalid"
                payload.extend(chunk)
        else:
            payload = response.content
        try:
            data = json.loads(payload)
        except (ValueError, RecursionError):
            return "invalid"
    code = data.get("code") if isinstance(data, dict) else None
    return code if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", code) else "invalid"


def download_errors(get_response):
    """Enforce the per-attempt error budget and never redirect native media requests."""

    def middleware(request):
        response = get_response(request)
        if not DOWNLOAD_OBJECT.fullmatch(request.path_info):
            return response
        if 300 <= response.status_code < 400 or (
            response.status_code >= 400 and (response.streaming or len(response.content) > 4096)
        ):
            status = response.status_code if response.status_code >= 400 else 503
            code = error_code(response)
            response.close()
            response = JsonResponse({"detail": "Download failed.", "code": code}, status=status)
        response["Cache-Control"] = "private, no-store"
        return response

    return middleware
