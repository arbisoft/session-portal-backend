"""Serialize eligibility changes and invalidate credentials before committing."""

import logging
import uuid
from datetime import datetime, timedelta
from functools import partial
from operator import attrgetter

from django.conf import settings
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from events.models import Event, HlsPackage, MediaRendition, PublicationCandidate, VideoAsset
from events.queries import ProtectedFieldMutationError
from events.services.captions import converted_name
from events.services.hls import enabled as hls_enabled
from events.services.hls import published
from events.services.hls_lifecycle import retire
from events.services.licenses import revoke_licenses
from events.slugs import writable

logger = logging.getLogger("asp_api")
MAX_MEDIA_ATTEMPTS = 3


def queue_current(event):
    """Historical recordings remain lazy, including during normalization backfills."""
    if not event.publication_suppressed and event.status == Event.EventStatus.PUBLISHED and hls_enabled():
        transaction.on_commit(partial(published, event.pk), robust=True)


def publication_targets(event):
    """Freeze the original audience before later taxonomy edits or republication."""
    names = {
        "tag": {str(row.pk): row.name for row in sorted(event.tags.all(), key=attrgetter("pk"))},
        "playlist": {str(row.pk): row.name for row in sorted(event.playlists.all(), key=attrgetter("pk"))},
        "presenter": {
            str(row.pk): row.get_full_name() or "Presenter"
            for row in sorted(event.presenters.all(), key=attrgetter("pk"))
        },
    }
    return {
        "review_only": event.review_only,
        "names": names,
        **{kind: list(map(int, values)) for kind, values in names.items()},
    }


def touch(event):
    """Advance the visibility epoch and enqueue only the first eligible publication."""
    event.visibility_version += 1
    if (
        not event.first_eligible_at
        and event.status == Event.EventStatus.PUBLISHED
        and event.videos.filter(status="READY", playable_on_mobile=True)
        .exclude(video_file="")
        .exclude(video_file=None)
        .exists()
    ):
        event.first_eligible_at = timezone.now()
        if not event.publication_suppressed:
            PublicationCandidate.objects.get_or_create(event=event, defaults={"targets": publication_targets(event)})
            queue_current(event)
    models.Model.save(event, update_fields=["visibility_version", "first_eligible_at", "modified"])


def save_event(event, args, kwargs):
    """Lock existing metadata and invalidate access when its audience changes."""
    old = Event.objects.select_for_update().get(pk=event.pk)
    if old.slug != event.slug:
        raise ProtectedFieldMutationError("Use rename_event to change a slug")
    if old.title != event.title:
        writable()
    event.visibility_version = old.visibility_version
    event.first_eligible_at = old.first_eligible_at
    event.publication_suppressed = old.publication_suppressed
    models.Model.save(event, *args, **kwargs)
    if old.status != event.status or old.review_only != event.review_only:
        event.refresh_from_db()
        if event.status != "PUBLISHED" or old.review_only != event.review_only:
            revoke_licenses(timezone.now(), "unpublished", event_id=event.pk)
            retire(HlsPackage.objects.filter(asset__event_id=event.pk))
        touch(event)


def convert_attachment(asset, changes):
    """Keep conversion inside the same media epoch as attachment replacement."""
    if "captions_file" in changes:
        changes["captions_source"] = None
    if (caption := changes.get("captions_file")) and str(caption).lower().endswith(".srt"):
        asset.captions_file = caption
        changes["captions_file"] = converted_name(asset.pk, asset.captions_file)
        changes["captions_source"] = asset.captions_file.name


def convert_new_attachment(asset):
    """New assets need a storage key and primary key before converting the first attachment."""
    if asset.captions_file and asset.captions_file.name.lower().endswith(".srt"):
        asset.captions_source = asset.captions_file.name
        asset.captions_file = converted_name(asset.pk, asset.captions_file)
        models.Model.save(asset, update_fields=["captions_file", "captions_source"])


def touch_associations(events, asset):
    """Invalidate both sides of a move and schedule the newly playable recording."""
    for event in events:
        if event.first_eligible_at and event.pk == asset.event_id and asset.playable_on_mobile:
            queue_current(event)
        touch(event)


def retire_renditions(assets, *, keep_version: int | None = None) -> None:
    """Retire in the revocation transaction and unlink only owned copies after commit."""
    rows = MediaRendition.objects.filter(video_asset__in=assets).exclude(status="RETIRED")
    if keep_version is not None:
        rows = rows.exclude(media_version=keep_version)
    if rows.update(status="RETIRED", modified=timezone.now()):
        transaction.on_commit(clean_retired, robust=True)


def clean_retired() -> None:
    """Keep failed removals discoverable by the sweep."""
    rows = (
        MediaRendition.objects.filter(status="RETIRED")
        .exclude(file="")
        .exclude(file=None)
        .only("pk", "label", "file")
    )
    for row in rows.iterator():
        if row.label != "original":
            row.file.storage.delete(row.file.name)
        rows.filter(pk=row.pk).update(file="")


def invalidate_media(asset: VideoAsset, changes: dict, moved: bool) -> None:
    """Revoke old rights and retain complete MP4s only when the source and association are unchanged."""
    if moved:
        revoke_licenses(timezone.now(), "detached", video_asset_id=asset.pk)
        asset.association_id = uuid.uuid4()
        if changes["event_id"] is None:
            asset.playable_on_mobile = False
    if "video_file" in changes or "captions_file" in changes:
        revoke_licenses(timezone.now(), "media_changed", video_asset_id=asset.pk)
    elif changes.get("playable_on_mobile") is False or changes.get("status", "READY") != "READY":
        revoke_licenses(timezone.now(), "not_supported", video_asset_id=asset.pk)
    if (moved and changes["event_id"] is not None) or "video_file" in changes or "captions_file" in changes:
        if not moved and "video_file" not in changes:
            # Pin the immutable ladder through delayed admission, retries and successive caption edits.
            HlsPackage.objects.filter(asset=asset).exclude(inventory={}).filter(
                Q(media_version=asset.media_version, status="READY") | Q(reuse_for_version=asset.media_version)
            ).update(reuse_for_version=asset.media_version + 1)
            asset.renditions.filter(kind="mp4", media_version=asset.media_version, status="READY").update(
                media_version=asset.media_version + 1, modified=timezone.now()
            )
        asset.media_version += 1
        retire_renditions([asset], keep_version=asset.media_version)


@transaction.atomic
def change_asset(pk, *, expected=None, **changes):
    """Compare the source again after long conversions and lock both sides of a move."""
    original = VideoAsset.objects.filter(pk=pk).values("event_id").first()
    if not original:
        return None
    ids = {original["event_id"], changes.get("event_id")} - {None}
    events = list(Event.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    asset = VideoAsset.objects.select_for_update().filter(pk=pk, **original).filter(**(expected or {})).first()
    if not asset:
        return None
    previous = (asset.status, asset.playable_on_mobile, asset.media_version)
    convert_attachment(asset, changes)
    moved = "event_id" in changes and changes["event_id"] != asset.event_id
    invalidate_media(asset, changes, moved)
    if "video_file" in changes or changes.get("status") == "PROCESSING":
        changes["conversion_started_at"] = None
    if "video_file" in changes and "playable_on_mobile" not in changes:
        asset.playable_on_mobile = False
    for field, value in changes.items():
        setattr(asset, field, value)
    if asset.status != "READY" or not asset.video_file:
        asset.playable_on_mobile = False
    models.Model.save(
        asset, update_fields={*changes, "modified", "association_id", "media_version", "playable_on_mobile"}
    )
    changed = moved or previous != (asset.status, asset.playable_on_mobile, asset.media_version)
    if asset.playable_on_mobile and changed:
        request_media_work(asset, "rendition", replace=True)
    if "thumbnail" in changes and asset.thumbnail:
        request_media_work(asset, "thumbnail", replace=True)
    if changed:
        packages = HlsPackage.objects.filter(asset_id=pk)
        retire(packages.exclude(media_version=asset.media_version) if asset.playable_on_mobile else packages)
        touch_associations(events, asset)
    else:
        for event in events:
            models.Model.save(event, update_fields=["modified"])
    return asset


@transaction.atomic
def delete_assets(queryset):
    """Revoke offline rights before clearing asset foreign keys."""
    ids = list(queryset.values_list("event_id", flat=True))
    events = list(Event.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    locked = list(queryset.select_for_update().order_by("pk"))
    queryset = VideoAsset.objects.filter(pk__in=[row.pk for row in locked])
    revoke_licenses(timezone.now(), "deleted", video_asset__in=queryset)
    retire_renditions(queryset)
    retire(HlsPackage.objects.filter(asset__in=queryset))
    result = models.QuerySet.delete(queryset)
    for event in events:
        touch(event)
    return result


@transaction.atomic
def save_asset(asset, args, kwargs):
    """Admin/model writes cannot certify a file or reset an epoch."""
    from events.tasks import queue_normalisation  # pylint: disable=import-outside-toplevel,cyclic-import

    new = asset._state.adding  # pylint: disable=protected-access
    old = None if new else VideoAsset.objects.get(pk=asset.pk)
    upload = bool(
        asset.video_file
        and (
            not asset.video_file._committed  # pylint: disable=protected-access
            or (old and old.video_file.name != asset.video_file.name)
        )
    )
    if upload:
        asset.status = "PROCESSING"
        asset.playable_on_mobile = False
    if new:
        if asset.playable_on_mobile:
            raise ProtectedFieldMutationError("Certify assets through audit or ingest_source")
        models.Model.save(asset, *args, **kwargs)
        if asset.thumbnail:
            request_media_work(asset, "thumbnail")
        convert_new_attachment(asset)
    else:
        fields = kwargs.get("update_fields")
        changes = {}
        for field in (
            "event_id",
            "title",
            "status",
            "video_file",
            "captions_file",
            "thumbnail",
            "duration",
            "file_size",
        ):
            if fields and field not in fields and (field != "event_id" or "event" not in fields):
                continue
            value = getattr(asset, field)
            if value != getattr(old, field) or not getattr(value, "_committed", True):
                changes[field] = value
        if upload:
            changes.update(status="PROCESSING", playable_on_mobile=False)
        if changes:
            if not change_asset(asset.pk, expected={"media_version": old.media_version}, **changes):
                raise ProtectedFieldMutationError("Stale asset")
            asset.refresh_from_db()
    if upload:
        queue_normalisation(asset.pk)


def start_conversion(pk: int) -> VideoAsset | None:
    """Start the clock once per source, without extending it on redelivery."""
    pending = VideoAsset.objects.filter(pk=pk, status="PROCESSING")
    asset = pending.first()
    if not asset or not asset.video_file:
        return None
    if asset.conversion_started_at is None:
        asset.conversion_started_at = timezone.now()
        unchanged = pending.filter(media_version=asset.media_version, conversion_started_at=None)
        if not unchanged.update(conversion_started_at=asset.conversion_started_at):
            return None
    return asset


def increment_view_count(asset):
    """Recheck both epochs after waiting for the operation lock, before recording a view."""
    locked = (
        VideoAsset.objects.select_for_update(of=("self",))
        .filter(
            pk=asset.pk,
            event_id=asset.event_id,
            event__visibility_version=asset.event.visibility_version,
            media_version=asset.media_version,
            association_id=asset.association_id,
        )
        .first()
    )
    if locked is None:
        return None
    locked.view_count += 1
    VideoAsset.objects.filter(pk=asset.pk).update(view_count=locked.view_count)
    return locked.view_count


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
    pk = asset.pk

    def send() -> None:
        """Django logs the callback's qualified name when a robust dispatch fails."""
        dispatch_media_work(pk, kind, now)

    transaction.on_commit(send, robust=True)


def due_media_work(kind: str, now: datetime):
    """Allow the broker's entire visibility window for queued and running work."""
    lease = timedelta(seconds=settings.CELERY_BROKER_TRANSPORT_OPTIONS["visibility_timeout"])
    return VideoAsset.objects.filter(**{f"{kind}_requested_at__lte": now}).filter(
        Q(**{f"{kind}_dispatched_at": None}) | Q(**{f"{kind}_dispatched_at__lte": now - lease})
    )


def dispatch_media_work(pk: int, kind: str, requested: datetime) -> None:
    """Reserve a single send atomically, releasing it on a known broker failure."""
    from events.tasks import (  # pylint: disable=import-outside-toplevel,cyclic-import
        generate_renditions,
        generate_thumbnails,
    )

    now = timezone.now()
    key = {"pk": pk, f"{kind}_requested_at": requested}
    marker = {f"{kind}_dispatched_at": now}
    if not due_media_work(kind, now).filter(**key).update(**marker):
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


def recover_media_requests(kind: str) -> None:
    """Recheck the request timestamp in dispatch if another sweep or worker races us."""
    rows = due_media_work(kind, timezone.now())
    if kind == "rendition":
        rows = rows.filter(status="READY", playable_on_mobile=True)
    else:
        rows = rows.exclude(thumbnail="").exclude(thumbnail=None)
    for pk, requested in rows.values_list("pk", f"{kind}_requested_at").iterator():
        dispatch_media_work(pk, kind, requested)


def matching_media_work(asset: VideoAsset, kind: str):
    """A delayed worker cannot settle a replacement or a newer attempt."""
    fields = [f"{kind}_requested_at", f"{kind}_attempts"]
    return VideoAsset.objects.filter(pk=asset.pk, **{field: getattr(asset, field) for field in fields})


def start_media_work(asset: VideoAsset, kind: str) -> bool:
    """Count actual executions under the file lock, including interrupted workers."""
    field = f"{kind}_attempts"
    attempts = getattr(asset, field)
    if attempts >= MAX_MEDIA_ATTEMPTS:
        finish_media_work(asset, kind, False)
        return False
    if not matching_media_work(asset, kind).update(**{field: attempts + 1, f"{kind}_status": "PROCESSING"}):
        return False
    setattr(asset, field, attempts + 1)
    return True


def finish_media_work(asset: VideoAsset, kind: str, success: bool) -> None:
    """Beat picks up retries after one and two hours. Exhaustion requires manual backfill."""
    attempts = getattr(asset, f"{kind}_attempts")
    status = "READY" if success else "FAILED"
    requested = None
    if not success and attempts < MAX_MEDIA_ATTEMPTS:
        status = "PENDING"
        requested = timezone.now() + timedelta(hours=2 ** (attempts - 1))
    changes = {f"{kind}_requested_at": requested, f"{kind}_status": status}
    if requested:
        changes[f"{kind}_dispatched_at"] = None
    if matching_media_work(asset, kind).update(**changes) and status == "FAILED":
        if kind == "rendition":
            asset.renditions.filter(
                media_version=asset.media_version, kind="mp4", status="PROCESSING"
            ).update(status="FAILED", modified=timezone.now())
        logger.error("Media work exhausted kind=%s asset=%s attempts=%s", kind, asset.pk, attempts)
