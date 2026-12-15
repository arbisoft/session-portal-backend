from datetime import time

from django.db import transaction
from django.utils import timezone

from events.models import Playlist, Tag
from events.visibility import visible_events_for
from users.devices import replay
from users.errors import MobileError
from users.identity import advisory_lock
from users.models import FollowFloor, FollowState, MutationReceipt, NotificationPreference, User
from users.push.quiet import reschedule
from users.sessions import fingerprint

FIELDS = ("new_sessions", "followed", "show_previews", "quiet_hours")
TARGETS = {"tag": Tag, "playlist": Playlist, "presenter": User}


def preferences(user):
    """Default without a write for accounts that never edited a setting."""
    return NotificationPreference.objects.filter(user=user).first() or NotificationPreference(user=user)


def settings_data(prefs):
    """Serialize the account's complete preferences including revision zero."""
    quiet = None
    if prefs.quiet_start is not None:
        quiet = {"start": prefs.quiet_start.strftime("%H:%M"), "end": prefs.quiet_end.strftime("%H:%M")}
    return {
        "new_sessions": prefs.new_sessions,
        "followed": prefs.followed,
        "show_previews": prefs.show_previews,
        "quiet_hours": quiet,
        "field_revisions": {field: prefs.field_revisions.get(field, 0) for field in FIELDS},
    }


def target_names(user, kind, ids):
    """Resolve names only within the caller's visible mobile catalog."""
    if not ids:
        return {}
    events = visible_events_for(user, client="mobile")
    model = TARGETS[kind]
    if model is User:
        people = (
            model.objects.filter(pk__in=ids, events_presented__in=events)
            .only("id", "first_name", "last_name")
            .distinct()
        )
        return {person.pk: person.get_full_name() or "Presenter" for person in people}
    return dict(model.objects.filter(pk__in=ids, events__in=events).values_list("pk", "name"))


def follows(user):
    """List subscriptions and recent tombstones without per-row taxonomy queries."""
    rows = list(user.follows.order_by("target_type", "target_id"))
    names = {
        kind: target_names(user, kind, [row.target_id for row in rows if row.target_type == kind])
        for kind in TARGETS
    }
    return [
        {
            "type": row.target_type,
            "id": row.target_id,
            "name": names[row.target_type][row.target_id],
            "following": row.following,
            "revision": row.revision,
        }
        for row in rows
        if row.target_id in names[row.target_type]
    ]


def change_follow(user, target, data):
    """Recover compacted revision floors before comparing the next intent."""
    kind, pk = target
    if kind not in TARGETS or not 0 < pk < 2**63:
        raise MobileError("follow_target_not_found", 404)
    key = {"user": user, "target_type": kind, "target_id": pk}
    state = FollowState.objects.select_for_update().filter(**key).first()
    if (data["following"] or not state) and pk not in target_names(user, kind, [pk]):
        raise MobileError("follow_target_not_found", 404)
    if not state:
        floor = FollowFloor.objects.filter(**key).first()
        state = FollowState(**key, following=False, revision=floor.revision if floor else 0)
    if data["base_revision"] != state.revision:
        raise MobileError("revision_conflict", 409, following=state.following, revision=state.revision)
    state.following = data["following"]
    state.revision += 1
    state.save()
    FollowFloor.objects.filter(**key).delete()
    return {"following": state.following, "revision": state.revision}


def change_preference(user, field, data):
    """Advance only the dirty field, keeping other devices' unrelated edits."""
    prefs = preferences(user)
    revision = prefs.field_revisions.get(field, 0)
    if data["base_revision"] != revision:
        raise MobileError(
            "revision_conflict", 409, field=field, value=settings_data(prefs)[field], revision=revision
        )
    value = data["value"]
    if field == "quiet_hours":
        prefs.quiet_start = time.fromisoformat(value["start"]) if value else None
        prefs.quiet_end = time.fromisoformat(value["end"]) if value else None
    else:
        setattr(prefs, field, value)
    prefs.field_revisions[field] = revision + 1
    prefs.save()
    if field == "quiet_hours":
        reschedule(prefs, timezone.now(), user=user)
    return {"field": field, "value": value, "revision": revision + 1}


@transaction.atomic
def mutate(user, data, target=None):
    """Serialize the receipt namespace as well as the desired-state update."""
    scope = "follow" if target else "prefs"
    label = f"{target[0]}:{target[1]}" if target else data["field"]
    key = {"user": user, "scope": scope, "mutation_id": data["mutation_id"]}
    advisory_lock(scope, user.pk)
    request_hash = fingerprint(target=label, **data)
    receipt = MutationReceipt.objects.filter(**key).first()
    if receipt:
        return replay(receipt, request_hash)
    result = change_follow(user, target, data) if target else change_preference(user, label, data)
    result["mutation_id"] = str(data["mutation_id"])
    MutationReceipt.objects.create(**key, target_key=label, request_hash=request_hash, response_json=result)
    return result
