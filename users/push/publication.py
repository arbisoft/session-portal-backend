from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from events.models import Event, PublicationCandidate
from events.services.eligibility import publication_targets
from events.visibility import playable_assets, visible_events_for
from users.devices import active_families
from users.models import (
    REVIEWERS,
    FollowState,
    Notification,
    NotificationDispatch,
    NotificationPreference,
    PushDelivery,
    User,
)
from users.push.quiet import quiet_end
from users.sessions import digest
from users.subscriptions import TARGETS, target_names

BATCH_SIZE = 100


def enabled():
    """Review deployments have inboxes but never transport work or credentials."""
    return (
        settings.PUSH_DELIVERY_ENABLED
        and not settings.REVIEW_ENVIRONMENT
        and settings.ORIGIN_ID in ("staff-prod", "staff-staging")
    )


def repair_publications():
    """Recover recent missing markers or interrupted dispatch creation, excluding suppressed history."""
    cutoff = timezone.now() - timedelta(days=7)
    PublicationCandidate.objects.filter(
        processed_at__isnull=False,
        event__first_eligible_at__gte=cutoff,
        event__publication_suppressed=False,
        event__review_only=settings.REVIEW_ENVIRONMENT,
        event__notificationdispatch__isnull=True,
    ).update(processed_at=None)
    missing = (
        Event.objects.filter(
            first_eligible_at__gte=cutoff,
            publication_suppressed=False,
            review_only=settings.REVIEW_ENVIRONMENT,
            notificationdispatch__isnull=True,
            publicationcandidate__isnull=True,
        )
        .prefetch_related("tags", "playlists", "presenters")
    )
    for event in missing:
        PublicationCandidate.objects.get_or_create(event=event, defaults={"targets": publication_targets(event)})


def eligible(event, review_only):
    """Recheck publication and certification before beginning either fan-out stage."""
    return (
        not event.publication_suppressed
        and event.review_only == review_only == settings.REVIEW_ENVIRONMENT
        and event.status == Event.EventStatus.PUBLISHED
        and playable_assets("mobile").filter(event=event).exists()
    )


@transaction.atomic
def start_dispatch(pk):
    """Acknowledge a candidate only together with its permanent publication decision."""
    candidate = (
        PublicationCandidate.objects.select_for_update(skip_locked=True)
        .select_related("event")
        .filter(pk=pk, processed_at=None)
        .first()
    )
    if not candidate:
        return
    event = candidate.event
    targets = candidate.targets or publication_targets(event)
    review = targets["review_only"]
    state = NotificationDispatch.State.PENDING if eligible(event, review) else NotificationDispatch.State.DONE
    NotificationDispatch.objects.get_or_create(
        event=event, kind="new_session", defaults={"targets": targets, "review_only": review, "state": state}
    )
    candidate.processed_at = timezone.now()
    candidate.save(update_fields=["processed_at"])


def matched_follows(targets):
    """Restrict matching to the frozen first-publication taxonomy."""
    matches = Q(pk__in=[])
    for kind in TARGETS:
        matches |= Q(target_type=kind, target_id__in=targets[kind])
    return FollowState.objects.filter(matches, following=True)


def recipients(dispatch):
    """Include accounts without preference rows and exclude the other deployment's principals."""
    users = User.objects.filter(is_active=True, pk__gt=dispatch.recipient_cursor)
    if dispatch.review_only:
        users = users.filter(
            groups__name=REVIEWERS,
            is_staff=False,
            is_superuser=False,
            profile__reviewer_expires_at__gt=timezone.now(),
        )
    else:
        users = users.exclude(groups__name=REVIEWERS)
    return (
        users.only("pk")
        .annotate(
            wants_all=Coalesce("notificationpreference__new_sessions", Value(True)),
            wants_matches=Coalesce("notificationpreference__followed", Value(True)),
            matches=Exists(matched_follows(dispatch.targets).filter(user_id=OuterRef("pk"))),
        )
        .filter(Q(wants_all=True) | Q(wants_matches=True, matches=True))
        .order_by("pk")
    )


def reasons_for(users, targets):
    """Choose one deterministic matching reason per recipient without exposing hidden target names."""
    followers = [user.pk for user in users if user.matches and user.wants_matches]
    if not followers:
        return {}
    matches = (
        matched_follows(targets)
        .filter(user_id__in=followers)
        .order_by("target_type", "target_id")
        .values_list("user_id", "target_type", "target_id")
    )
    names = targets.get("names")
    if names is None:
        names = {
            kind: {str(key): name for key, name in target_names(users[0], kind, targets[kind]).items()}
            for kind in TARGETS
        }
    reasons = {}
    for user_id, target_type, target_id in matches:
        name = names[target_type].get(str(target_id))
        if name:
            reasons.setdefault(user_id, {"type": target_type, "name": name})
    return reasons


def make_notice(user, event, dispatch=None, reason=None):
    """Construct a single inbox item even when both categories match."""
    data = {"event_id": event.pk, "path": f"/videos/{event.slug}"}
    if reason:
        data["reason"] = reason
    return Notification(
        user=user,
        dispatch=dispatch,
        event=event,
        type="followed_match" if reason else "new_session",
        title=event.title[:200],
        body=f"From {reason['name']}"[:300] if reason else "New session available",
        data=data,
    )


def recipient_batch(dispatch):
    """Persist a page and its cursor atomically."""
    users = list(recipients(dispatch)[:BATCH_SIZE])
    if users:
        reasons = reasons_for(users, dispatch.targets)
        notices = [make_notice(user, dispatch.event, dispatch, reasons.get(user.pk)) for user in users]
        Notification.objects.insert_sequenced(notices)
        dispatch.recipient_cursor = users[-1].pk
    if len(users) < BATCH_SIZE:
        dispatch.state = NotificationDispatch.State.RECIPIENTS if enabled() else NotificationDispatch.State.DONE


def schedule(notices):
    """Bind each pending delivery to an immutable family and a replaceable token generation."""
    if not notices or not enabled():
        return
    by_user = {row.user_id: row for row in notices}
    now = timezone.now()
    families = (
        active_families(now)
        .filter(
            user_id__in=by_user,
            kind="google",
            device__notifications_enabled=True,
            device__push_quarantined=False,
            device__push_token__isnull=False,
            device__push_provider__in=["fcm", "apns"],
        )
        .select_related("device", "user__notificationpreference")
    )
    deliveries = []
    for family in families:
        device = family.device
        prefs = getattr(family.user, "notificationpreference", None) or NotificationPreference()
        deliveries.append(
            PushDelivery(
                notification=by_user[family.user_id],
                user_id=family.user_id,
                session=family,
                device=device,
                provider=device.push_provider,
                token_hash=digest(device.push_token),
                token_generation=device.token_generation,
                deliver_after=quiet_end(prefs, device.timezone, now),
                next_attempt_at=now,
            )
        )
    PushDelivery.objects.bulk_create(deliveries, ignore_conflicts=True)


def delivery_batch(dispatch):
    """Keyset over the unique recipient list independently of the first scan."""
    notices = list(
        Notification.objects.filter(dispatch=dispatch, user_id__gt=dispatch.delivery_cursor)
        .only("pk", "user_id")
        .order_by("user_id")[:BATCH_SIZE]
    )
    schedule(notices)
    if notices:
        dispatch.delivery_cursor = notices[-1].user_id
    if len(notices) < BATCH_SIZE:
        dispatch.state = NotificationDispatch.State.DONE


@transaction.atomic
def resume(pk):
    """Run one durable stage batch, skipping work already held by another worker."""
    dispatch = (
        NotificationDispatch.objects.select_for_update(of=("self",), skip_locked=True)
        .select_related("event")
        .filter(pk=pk)
        .exclude(state=NotificationDispatch.State.DONE)
        .first()
    )
    if not dispatch:
        return False
    if not eligible(dispatch.event, dispatch.review_only):
        dispatch.state = NotificationDispatch.State.DONE
    elif dispatch.state == NotificationDispatch.State.PENDING:
        recipient_batch(dispatch)
    else:
        delivery_batch(dispatch)
    dispatch.save(update_fields=["state", "recipient_cursor", "delivery_cursor"])
    return dispatch.state != NotificationDispatch.State.DONE


def fan_out():
    """Start settled publications and resume a bounded number of batches per event per minute."""
    ready = PublicationCandidate.objects.filter(
        processed_at=None, created_at__lte=timezone.now() - timedelta(minutes=2)
    )
    for pk in ready.values_list("pk", flat=True).iterator():
        start_dispatch(pk)
    unfinished = NotificationDispatch.objects.exclude(state=NotificationDispatch.State.DONE)
    for pk in unfinished.values_list("pk", flat=True).iterator():
        for _ in range(10):
            if not resume(pk):
                break


@transaction.atomic
def send_test(user, event):
    """Exercise the real inbox and sender only for the requesting staff member."""
    if (
        not user.is_staff
        or settings.REVIEW_ENVIRONMENT
        or not visible_events_for(user, client="mobile").filter(pk=event.pk).exists()
    ):
        return False
    notice = make_notice(user, event)
    Notification.objects.insert_sequenced([notice])
    schedule([notice])
    return True
