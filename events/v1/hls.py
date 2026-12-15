"""Authenticate the package tree and rewrite only generated, inventory-listed URIs."""

import re
from pathlib import Path
from types import SimpleNamespace

from drf_spectacular.utils import OpenApiTypes, extend_schema

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.http import HttpResponse

from events.grants import safe_name
from events.models import HlsPackage
from events.services.hls import MASTER, Status, enabled
from events.v1.download_serializers import DownloadErrorSerializer
from events.v1.playback import MediaView
from users.errors import MobileError
from users.models import UserDevice

PLAYLIST = "application/vnd.apple.mpegurl"
TYPES = {".mp4": "video/mp4", ".m4s": "video/iso.segment", ".vtt": "text/vtt"}


def storage_key(route, inventory):
    """Translate public object names without admitting unlisted files or alternate spellings."""
    if route == "master.m3u8":
        return route
    kind, name, *rest = route.split("/")
    variant = name.removesuffix(".m3u8")
    count = inventory.get(variant)
    if not count or (kind == "sub") != (variant == "en"):
        raise MobileError("not_found", 404)
    if not rest:
        return "sub/prog_index.m3u8" if variant == "en" else f"{variant}/index.m3u8"
    if rest[0] == "init.mp4":
        return f"{variant}/init.mp4"
    index = rest[0].split(".")[0]
    if len(index) > 10 or index != str(int(index)) or int(index) >= count:
        raise MobileError("not_found", 404)
    return f"sub/fileSequence{rest[0]}" if variant == "en" else f"{variant}/{rest[0]}"


def child_route(parent, name):
    """Map internal muxer names to the external route grammar, failing closed on drift."""
    if parent == "master.m3u8":
        if name == "sub/prog_index.m3u8":
            return "sub/en.m3u8"
        if match := re.fullmatch(r"([0-9]+)/index[.]m3u8", name):
            return f"v/{match[1]}.m3u8"
    elif parent == "sub/en.m3u8":
        if match := re.fullmatch(r"fileSequence([0-9]+[.]vtt)", name):
            return f"sub/en/{match[1]}"
    elif re.fullmatch(r"init[.]mp4|[0-9]+[.]m4s", name):
        return f"s/{Path(parent).stem}/{name}"
    raise MobileError("not_found", 404)


def rewrite(text, route, inventory, base, token):
    """Sign rendition links, init maps, segments and cue URIs with the same tree grant."""

    def signed(name):
        child = child_route(route, name)
        storage_key(child, inventory)
        return f"{base}{child}?st={token}"

    lines = []
    for line in text.splitlines():
        if line.startswith("#"):
            line = re.sub(r'URI="([^"]+)"', lambda match: f'URI="{signed(match[1])}"', line)
        elif line:
            line = signed(line)
        lines.append(line)
    return "\n".join(lines) + "\n"


@extend_schema(
    responses={
        (200, PLAYLIST): OpenApiTypes.STR,
        **{(status, mime): OpenApiTypes.BINARY for status in (200, 206) for mime in TYPES.values()},
        404: DownloadErrorSerializer,
        412: None,
        416: None,
    }
)
class HlsView(MediaView):
    """Recheck the family and epochs on every playlist, fragment and subtitle request."""

    directory = "hls"
    purpose = "hls"

    def selector(self, **kwargs):
        return MASTER

    def get(self, request, event_slug=None, **kwargs):
        """Use the BE-0 delivery path for bytes and rewrite playlists inside Django."""
        asset = request.granted_asset
        family_id = request.auth["session"]
        device = UserDevice.objects.filter(active_session_id=family_id).first() if family_id else None
        if not device or not asset.playable_on_mobile or not enabled(device):
            raise MobileError("not_found", 404)
        job = HlsPackage.objects.filter(asset=asset, media_version=asset.media_version, status=Status.READY).first()
        if not job:
            raise MobileError("not_found", 404)
        route = kwargs["object_name"]
        name = f"{asset.pk}/{asset.media_version}/{storage_key(route, job.inventory)}"
        storage = FileSystemStorage(location=Path(settings.MEDIA_ROOT) / self.directory)
        safe_name(storage, name)
        if not storage.exists(name):
            raise MobileError("not_found", 404)
        if route.endswith(".m3u8"):
            base = f"{settings.PUBLIC_API_ORIGIN}/api/v1/events/videoasset/{event_slug}/hls/"
            with storage.open(name, "r") as playlist:
                content = rewrite(playlist.read(), route, job.inventory, base, request.query_params["st"])
            return HttpResponse(content, content_type=PLAYLIST)
        response = self.deliver(request, SimpleNamespace(name=name, storage=storage), asset, self.directory)
        if response.status_code in (200, 206):
            response["Content-Type"] = TYPES[Path(name).suffix]
        return response
