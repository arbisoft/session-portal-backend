"""Version-bound resume data shared by playback, continue watching and the outbox."""

from django.conf import settings
from django.db import connection, transaction
from django.db.models import OuterRef, Prefetch
from django.utils import timezone

from events.models import ProgressMutationReceipt, WatchProgress, WatchProgressSession
from events.visibility import cards, client_for, playable_assets, scoped_events, visible_events_for
from users.errors import MobileError
from users.identity import advisory_lock
from users.models import MobileAppConfig
from users.sessions import fingerprint


def enabled(request):
    """Read the collection gate directly, including when a cached app config is stale."""
    if settings.REVIEW_ENVIRONMENT or not settings.PROGRESS_COLLECTION_ENABLED:
        return False
    family = getattr(request, "family", None)
    return not family or MobileAppConfig.objects.filter(
        platform=family.device.platform, flags__continue_watching=True
    ).exists()


def snapshot(row):
    """Use identical timestamp and version representations on reads and replays."""
    return {
        "event_id": row.event_id,
        "asset_id": row.asset_id,
        "media_version": row.media_version,
        "position_s": row.position_s,
        "duration_s": row.duration_s,
        "revision": row.revision,
        "origin_platform": row.origin_platform or None,
        "server_received_at": row.server_received_at.isoformat() if row.server_received_at else None,
        "completed": bool(row.completed_at),
    }


def resume(request, asset):
    """Omit the entire optional group until the user has saved a position."""
    if not enabled(request):
        return {}
    row = WatchProgress.objects.filter(
        user=request.user, event_id=asset.event_id, asset_id=asset.pk, media_version=asset.media_version
    ).first()
    if not row:
        return {}
    state = snapshot(row)
    return {
        "resume_position_s": state["position_s"],
        "revision": state["revision"],
        "origin_platform": state["origin_platform"],
        "server_received_at": state["server_received_at"],
    }


def in_progress(request):
    """Filter the current playable association before paginating."""
    client = client_for(request)
    visible = visible_events_for(request.user, client=client, request=request)
    current = playable_assets(client).filter(event_id=OuterRef("event_id"))
    return (
        WatchProgress.objects.filter(
            user=request.user,
            event__in=visible,
            completed_at=None,
            position_s__gte=30,
            asset_id=current.values("pk")[:1],
            media_version=current.values("media_version")[:1],
        )
        .prefetch_related(Prefetch("event", queryset=cards(visible, client)))
        .order_by("-server_received_at", "-pk")
    )


def lock_asset(request, data):
    """Use the same event then asset lock order as media replacement."""
    client = client_for(request)
    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM events_event WHERE id = %s FOR SHARE", [data["event_id"]])
        if not cursor.fetchone():
            raise MobileError("not_found", 404)
        cursor.execute(
            "SELECT id FROM events_videoasset WHERE event_id = %s AND id = %s FOR SHARE",
            [data["event_id"], data["asset_id"]],
        )
        locked = cursor.fetchone()
    event = scoped_events(request.user, client=client, request=request).filter(pk=data["event_id"]).only("pk").first()
    asset = playable_assets(client).filter(event_id=event.pk).first() if event else None
    if not event or not asset:
        raise MobileError("not_found", 404)
    if not locked or (asset.pk, asset.media_version) != (data["asset_id"], data["media_version"]):
        raise MobileError("media_changed", 409)
    return asset


def advance(row, data):
    """Only an explicit checkpoint across the restart threshold clears completion."""
    position = data["position_s"]
    finished = position * 100 >= row.duration_s * 95 or row.duration_s - position <= 30
    invalid_restart = data["restart"] and (position < 30 or finished)
    if (
        data["duration_s"] != row.duration_s
        or position > row.duration_s
        or data["completed"] != finished
        or invalid_restart
    ):
        raise MobileError("invalid", 400)
    now = timezone.now()
    if data["restart"]:
        row.reset_at = now
        row.completed_at = None
    elif finished:
        row.completed_at = now
    row.position_s = position
    row.revision += 1
    row.play_session_id = data["play_session_id"]
    row.origin_platform = data["origin_platform"]
    row.save()


@transaction.atomic
def record(request, data):
    """Serialize across devices even for a first write or a reused UUID on a different asset."""
    user = request.user
    mutation = data["mutation_id"]
    advisory_lock("progress", user.pk)
    digest = fingerprint(**data)
    receipt = ProgressMutationReceipt.objects.filter(user=user, mutation_id=mutation).first()
    if receipt:
        if receipt.request_hash != digest:
            raise MobileError("idempotency_conflict", 409)
        return receipt.response_json
    asset = lock_asset(request, data)
    scope = {"user": user, "asset_id": asset.pk, "media_version": asset.media_version}
    row = WatchProgress.objects.select_for_update().filter(**scope, event_id=asset.event_id).first()
    if not row:
        row = WatchProgress(**scope, event_id=asset.event_id, duration_s=asset.duration, position_s=0)
    session, _ = WatchProgressSession.objects.select_for_update().get_or_create(
        **scope, play_session_id=data["play_session_id"]
    )
    if data["sequence"] <= session.highest_sequence or data["base_revision"] != row.revision:
        raise MobileError("revision_conflict", 409, canonical=snapshot(row))
    advance(row, data)
    session.highest_sequence = data["sequence"]
    session.save(update_fields=["highest_sequence", "updated_at"])
    response = {**snapshot(row), "mutation_id": str(mutation)}
    ProgressMutationReceipt.objects.create(
        user=user, mutation_id=mutation, request_hash=digest, response_json=response
    )
    return response
