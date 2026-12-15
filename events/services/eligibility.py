"""Serialize eligibility changes and invalidate credentials before committing."""

import uuid
from functools import partial

from django.db import models, transaction
from django.utils import timezone

from events.models import Event, HlsPackage, PublicationCandidate, VideoAsset
from events.queries import ProtectedFieldMutationError
from events.services.captions import converted_name
from events.services.hls import enabled as hls_enabled
from events.services.hls import published
from events.services.hls_lifecycle import retire
from events.services.licenses import revoke_licenses
from events.slugs import writable


def queue_current(event):
    """Historical recordings remain lazy, including during normalization backfills."""
    if not event.publication_suppressed and event.status == Event.EventStatus.PUBLISHED and hls_enabled():
        transaction.on_commit(partial(published, event.pk), robust=True)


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
            PublicationCandidate.objects.get_or_create(event=event)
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


def touch_associations(events, asset, replacement):
    """Invalidate both sides of a move and schedule the newly playable recording."""
    for event in events:
        if event.first_eligible_at and event.pk == asset.event_id and replacement:
            queue_current(event)
        touch(event)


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
    convert_attachment(asset, changes)
    moved = "event_id" in changes and changes["event_id"] != asset.event_id
    if moved:
        revoke_licenses(timezone.now(), "detached", video_asset_id=pk)
        asset.association_id = uuid.uuid4()
        if changes["event_id"] is None:
            asset.playable_on_mobile = False
    if "video_file" in changes or "captions_file" in changes:
        revoke_licenses(timezone.now(), "media_changed", video_asset_id=pk)
    elif changes.get("playable_on_mobile") is False or changes.get("status", "READY") != "READY":
        revoke_licenses(timezone.now(), "not_supported", video_asset_id=pk)
    if (moved and changes["event_id"] is not None) or "video_file" in changes or "captions_file" in changes:
        asset.media_version += 1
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
    packages = HlsPackage.objects.filter(asset_id=pk)
    retire(packages.exclude(media_version=asset.media_version) if asset.playable_on_mobile else packages)
    touch_associations(events, asset, moved or changes.get("status") == "READY" or "captions_file" in changes)
    return asset


@transaction.atomic
def delete_assets(queryset):
    """Revoke offline rights before clearing asset foreign keys."""
    ids = list(queryset.values_list("event_id", flat=True))
    events = list(Event.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    revoke_licenses(timezone.now(), "deleted", video_asset__in=queryset)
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
        if asset.captions_file and asset.captions_file.name.lower().endswith(".srt"):
            asset.captions_source = asset.captions_file.name
            asset.captions_file = converted_name(asset.pk, asset.captions_file)
            models.Model.save(asset, update_fields=["captions_file", "captions_source"])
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
