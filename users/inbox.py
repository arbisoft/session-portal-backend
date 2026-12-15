from django.core import signing
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from events.visibility import visible_events_for
from users.errors import MobileError
from users.models import DeviceSession, Notification, UserInboxState
from users.tokens import family_error

PAGE = 20


def visible_rows(user, client="mobile"):
    """Apply the catalog resolver before pagination, reads and badges."""
    eligible = visible_events_for(user, client=client)
    return user.notifications.filter(Q(type="system", event=None) | Q(event__in=eligible))


def unread(user, client="mobile"):
    """Count only accessible unread items."""
    return visible_rows(user, client).filter(read_at=None).count()


def lock_inboxes(ids):
    """Create missing allocators and acquire all recipient locks in the same order."""
    ordered = sorted(set(ids))
    UserInboxState.objects.bulk_create([UserInboxState(user_id=pk) for pk in ordered], ignore_conflicts=True)
    return {
        state.pk: state
        for state in UserInboxState.objects.select_for_update().filter(pk__in=ordered).order_by("pk")
    }


@transaction.atomic
def insert_notifications(items):
    """Allocate one sequence per recipient using database time after acquiring the locks."""
    if not items:
        return
    by_user = {item.user_id: item for item in items}
    if len(by_user) != len(items):
        raise ValueError("Only one notification per recipient in a dispatch batch")
    lock_inboxes(by_user)
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE inbox_userinboxstate
            SET last_seq = last_seq + 1, last_display_at = GREATEST(last_display_at, clock_timestamp())
            WHERE user_id = ANY(%s) RETURNING user_id, last_seq, last_display_at
        """,
            [list(by_user)],
        )
        for user_id, seq, display in cursor.fetchall():
            by_user[user_id].user_seq = seq
            by_user[user_id].display_at = display
    Notification.objects.bulk_create(items)


def serialize(item, *, detail=False):
    """Resolve the canonical path at read time instead of trusting stored slugs."""
    slug = item.event.slug if item.event_id else None
    path = f"/videos/{slug}" if slug else None
    result = {
        "id": item.pk,
        "user_seq": item.user_seq,
        "type": item.type,
        "event_id": item.event_id,
        "event_slug": slug,
        "title": item.title,
        "body": item.body,
        "read_at": item.read_at,
    }
    if detail:
        return dict(result, path=path)
    return dict(result, data={**item.data, "path": path}, created_at=item.created_at, display_at=item.display_at)


def lookup(user, pk):
    """Distinguish a withdrawn destination from a foreign or forgotten notification."""
    item = visible_rows(user).select_related("event").filter(pk=pk).first()
    if item:
        return serialize(item, detail=True)
    if not user.notifications.filter(pk=pk).exists():
        raise MobileError("not_found", 404)
    return {"id": pk, "path": None}


@transaction.atomic(durable=True)
def page(caller, cursor):
    """Materialize identity, visible rows, count and watermarks in a single PostgreSQL snapshot."""
    with connection.cursor() as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    family = (
        DeviceSession.objects.select_related("device", "user")
        .filter(pk=caller.pk, user_id=caller.user_id, device_id=caller.device_id)
        .first()
    )
    error = family_error(family, timezone.now()) if family else "token_invalid"
    if error:
        raise MobileError(error)
    user = family.user
    rows = visible_rows(user).select_related("event").order_by("-user_seq")
    salt = f"inbox.{user.pk}"
    if cursor:
        try:
            rows = rows.filter(user_seq__lt=signing.loads(cursor, salt=salt))
        except signing.BadSignature as exc:
            raise MobileError("invalid", 400) from exc
    items = list(rows[: PAGE + 1])
    state = UserInboxState.objects.filter(user=user).first() or UserInboxState()
    return {
        "results": [serialize(item) for item in items[:PAGE]],
        "next": signing.dumps(items[PAGE - 1].user_seq, salt=salt) if len(items) > PAGE else None,
        "unread_count": unread(user),
        "head_seq": state.last_seq,
        "read_through_seq": state.read_through_seq,
    }


@transaction.atomic
def mark_read(user, data):
    """Clamp bulk reads to the captured head, and never advance a watermark for ID reads."""
    state = lock_inboxes([user.pk])[user.pk]
    if "ids" in data:
        rows = visible_rows(user).filter(pk__in=data["ids"])
    else:
        state.read_through_seq = max(state.read_through_seq, min(data["read_through_seq"], state.last_seq))
        state.save(update_fields=["read_through_seq"])
        rows = user.notifications.filter(user_seq__lte=state.read_through_seq)
    marked = list(rows.filter(read_at=None).order_by("user_seq").values_list("pk", flat=True))
    Notification.objects.filter(pk__in=marked).update(read_at=timezone.now())
    return {"marked_ids": marked, "read_through_seq": state.read_through_seq, "unread_count": unread(user)}
