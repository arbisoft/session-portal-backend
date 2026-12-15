"""Build complete sets of signed poster sizes without exposing a partial image."""

import hashlib
import os
import tempfile
from pathlib import Path

from PIL import Image, ImageOps

from django.core.cache import cache

from events.models import VideoAsset

WIDTHS = (320, 640, 1280)
FORMATS = {"webp": "WEBP", "jpg": "JPEG"}


def variant_name(asset: VideoAsset, width: int, extension: str) -> str:
    """An immutable poster key also changes on thumbnail-only edits."""
    key = hashlib.sha256(asset.thumbnail.name.encode()).hexdigest()
    return f"{asset.pk}/{key}/{width}.{extension}"


def generate(asset: VideoAsset) -> None:
    """Publish each complete image by rename, with the primary WebP last."""
    field = asset.thumbnail
    if all(field.storage.exists(variant_name(asset, width, ext)) for width in WIDTHS for ext in FORMATS):
        return
    directory = Path(field.storage.path(variant_name(asset, 640, "webp"))).parent
    directory.mkdir(parents=True, exist_ok=True)
    with Image.open(field.path) as image, tempfile.TemporaryDirectory(dir=directory) as work:
        image = ImageOps.exif_transpose(image).convert("RGB")
        for width in WIDTHS:
            height = max(1, round(image.height * width / image.width))
            if height > width * 10:
                raise ValueError("Invalid poster aspect ratio")
            resized = image.resize((width, height), Image.Resampling.LANCZOS)
            for extension, encoding in FORMATS.items():
                resized.save(Path(work) / f"{width}.{extension}", encoding, quality=85)
        for path in sorted(Path(work).iterdir(), key=lambda item: item.name == "640.webp"):
            os.replace(path, directory / path.name)
    cache.set(f"thumb-ready:{variant_name(asset, 640, 'webp')}", True, 86400)
