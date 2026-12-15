"""Build signed descriptors for an immutable offline WebVTT track."""

import hashlib

from rest_framework.request import Request

from django.conf import settings
from django.core.cache import cache

from events.grants import issue
from events.models import DownloadLicense
from events.services.downloads import caption_field
from users.errors import MobileError


def download_captions(request: Request, row: DownloadLicense) -> list[dict]:
    """Share content checksums across renewals, never signed URLs or authorization decisions."""
    if request.family.pk != row.session_id or request.user.pk != row.user_id:
        raise MobileError("license_revoked", 410)
    asset = row.video_asset
    field = caption_field(asset)
    if not field:
        return []
    key = f"caption-sha256:{asset.pk}:{asset.media_version}"
    checksum = cache.get(key)
    if not checksum:
        with field.storage.open(field.name, "rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        cache.set(key, checksum, 86400)
    cue, _ = issue(request, asset, "download_caption", "captions/en.vtt", license_row=row)
    return [{
        "lang": "en",
        "label": "English",
        "size_bytes": field.size,
        "sha256": checksum,
        "url": settings.PUBLIC_API_ORIGIN + cue,
    }]
