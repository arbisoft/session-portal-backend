"""Version-bound resume data shared by playback, continue watching and the outbox."""

from django.db import transaction
from django.db.models import OuterRef, Prefetch
from django.utils import timezone

from events.models import ProgressMutationReceipt, WatchProgress, WatchProgressSession
from events.visibility import cards, client_for, playable_assets, visible_events_for
from users.errors import MobileError
from users.identity import advisory_lock
from users.models import MobileAppConfig
from users.sessions import fingerprint


def enabled(request):
    """Read the collection gate directly, including when a cached app config is stale."""
    configs = MobileAppConfig.objects.filter(flags__continue_watching=True)
    if family := getattr(request, "family", None):
        configs = configs.filter(platform=family.device.platform)
    return configs.exists()


def snapshot(row):
    """Use identical timestamp and version representations on reads and replays."""
    return {
        "event_id": row.event_id,
        "asset_id": row.asset_id,
        "media_version": row.media_version,
        "position_s": row.position_s,
        "duration_s": row.duration_s,
        "revision": row.revision,
        "origin_platform": row.origin_platform,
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
    visible = visible_events_for(request.user, client=client)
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
    event = visible_events_for(request.user, client=client).select_for_update().filter(pk=data["event_id"]).first()
    if not event:
        raise MobileError("not_found", 404)
    asset = playable_assets(client).select_for_update().filter(event=event).first()
    if not asset or (asset.pk, asset.media_version) != (data["asset_id"], data["media_version"]):
        raise MobileError("media_changed", 409)
    return asset


def advance(row, data):
    """A seek cannot erase completion. A restart first leaves a tombstone."""
    position = data["position_s"]
    finished = position * 100 >= row.duration_s * 95 or row.duration_s - position <= 30
    invalid_restart = data["restart"] and (position >= 30 or finished)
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
    elif finished:
        row.completed_at = now
    elif position >= 30 and row.completed_at and row.reset_at and row.reset_at > row.completed_at:
        row.completed_at = None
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
    asset = lock_asset(request, data)
    digest = fingerprint(**data)
    receipt = ProgressMutationReceipt.objects.filter(user=user, mutation_id=mutation).first()
    if receipt:
        if receipt.request_hash != digest:
            raise MobileError("idempotency_conflict", 409)
        return receipt.response_json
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
    session.save()
    response = {**snapshot(row), "mutation_id": str(mutation)}
    ProgressMutationReceipt.objects.create(
        user=user, mutation_id=mutation, request_hash=digest, response_json=response
    )
    return response
