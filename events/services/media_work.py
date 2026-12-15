"""Durable dispatch, retry and settlement for the single media queue."""

import logging
from datetime import datetime, timedelta
from functools import partial

from django.conf import settings
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from events.models import VideoAsset

logger = logging.getLogger("asp_api")
MAX_ATTEMPTS = 3


def request_media_work(asset: VideoAsset, kind: str, *, replace: bool = False) -> None:
    """A backfill can restart failed work but never reset a pending request's retry budget."""
    requested = f"{kind}_requested_at"
    if getattr(asset, requested) and not replace:
        return
    now = timezone.now()
    fields = {
        requested: now,
        f"{kind}_attempts": 0,
        f"{kind}_dispatched_at": None,
        f"{kind}_status": "PENDING",
    }
    for field, value in fields.items():
        setattr(asset, field, value)
    models.Model.save(asset, update_fields=fields)
    transaction.on_commit(partial(dispatch, asset.pk, kind, now), robust=True)


def due(kind: str, now: datetime):
    """Allow the broker's entire visibility window for queued and running work."""
    lease = timedelta(seconds=settings.CELERY_BROKER_TRANSPORT_OPTIONS["visibility_timeout"])
    return VideoAsset.objects.filter(**{f"{kind}_requested_at__lte": now}).filter(
        Q(**{f"{kind}_dispatched_at": None}) | Q(**{f"{kind}_dispatched_at__lte": now - lease})
    )


def dispatch(pk: int, kind: str, requested: datetime) -> None:
    """Reserve a single send atomically, releasing it on a known broker failure."""
    from events.tasks import (  # pylint: disable=import-outside-toplevel,cyclic-import
        generate_renditions,
        generate_thumbnails,
    )

    now = timezone.now()
    key = {"pk": pk, f"{kind}_requested_at": requested}
    marker = {f"{kind}_dispatched_at": now}
    if not due(kind, now).filter(**key).update(**marker):
        return
    try:
        if kind == "rendition":
            version = VideoAsset.objects.values_list("media_version", flat=True).get(pk=pk)
            generate_renditions.delay(pk, version, requested.isoformat())
        else:
            generate_thumbnails.delay(pk, requested.isoformat())
    except Exception:
        VideoAsset.objects.filter(**key, **marker).update(**{f"{kind}_dispatched_at": None})
        logger.exception("Media dispatch failed kind=%s asset=%s", kind, pk)
        raise


def recover(kind: str) -> None:
    """Recheck the request timestamp in dispatch if another sweep or worker races us."""
    rows = due(kind, timezone.now())
    if kind == "rendition":
        rows = rows.filter(status="READY", playable_on_mobile=True)
    else:
        rows = rows.exclude(thumbnail="").exclude(thumbnail=None)
    for pk, requested in rows.values_list("pk", f"{kind}_requested_at").iterator():
        dispatch(pk, kind, requested)


def matching(asset: VideoAsset, kind: str):
    """A delayed worker cannot settle a replacement or a newer attempt."""
    fields = [f"{kind}_requested_at", f"{kind}_attempts"]
    return VideoAsset.objects.filter(pk=asset.pk, **{field: getattr(asset, field) for field in fields})


def start(asset: VideoAsset, kind: str) -> bool:
    """Count actual executions under the file lock, including interrupted workers."""
    field = f"{kind}_attempts"
    attempts = getattr(asset, field)
    if attempts >= MAX_ATTEMPTS:
        finish(asset, kind, False)
        return False
    if not matching(asset, kind).update(**{field: attempts + 1, f"{kind}_status": "PROCESSING"}):
        return False
    setattr(asset, field, attempts + 1)
    return True


def finish(asset: VideoAsset, kind: str, success: bool) -> None:
    """Beat picks up retries after one and two hours. Exhaustion requires manual backfill."""
    attempts = getattr(asset, f"{kind}_attempts")
    status = "READY" if success else "FAILED"
    requested = None
    if not success and attempts < MAX_ATTEMPTS:
        status = "PENDING"
        requested = timezone.now() + timedelta(hours=2 ** (attempts - 1))
    changes = {f"{kind}_requested_at": requested, f"{kind}_status": status}
    if requested:
        changes[f"{kind}_dispatched_at"] = None
    if matching(asset, kind).update(**changes) and status == "FAILED":
        if kind == "rendition":
            asset.renditions.filter(
                media_version=asset.media_version, kind="mp4", status="PROCESSING"
            ).update(status="FAILED", modified=timezone.now())
        logger.error("Media work exhausted kind=%s asset=%s attempts=%s", kind, asset.pk, attempts)
