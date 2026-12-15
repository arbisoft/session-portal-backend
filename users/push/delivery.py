"""Claim, prepare and settle a delivery without holding database locks over provider I/O."""

import logging
import random
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from time import monotonic

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Count, Exists, F, OuterRef, Q
from django.utils import timezone

from events.visibility import playable_events, published_events
from users.inbox import unread
from users.models import (
    REVIEWERS,
    DeviceSession,
    MobileAppConfig,
    Notification,
    NotificationPreference,
    PushDelivery,
    User,
    UserDevice,
)
from users.push import providers
from users.push.publication import enabled, matched_follows
from users.push.quiet import quiet_end
from users.sessions import clear_token, digest
from users.tokens import family_error

logger = logging.getLogger("asp_api")
State = PushDelivery.State
LIMIT = 5
FCM_BATCH = 500
APNS_CONCURRENCY = 16


def finish(row, state, error=""):
    """Retire the current lease before making a result visible."""
    row.claim = row.lease_until = None
    row.state = state
    row.last_error = error
    row.save()
    if state == State.FAILED:
        logger.error("Push failure delivery=%s category=%s", row.pk, error)


@transaction.atomic
def claim_due() -> list[PushDelivery]:
    """Lease the oldest provider's next batch. Each lease is identified by (row ID, batch UUID)."""
    now = timezone.now()
    due = Q(state=State.PENDING, deliver_after__lte=now, next_attempt_at__lte=now)
    due |= Q(state=State.FAILED, last_error__in=providers.CONFIGURATION, next_attempt_at__lte=now, attempts__lt=LIMIT)
    abandoned = Q(state=State.SENDING, lease_until__lte=now)
    queue = PushDelivery.objects.select_for_update(skip_locked=True).filter(due | abandoned).order_by(
        "next_attempt_at", "pk"
    )
    first = queue.first()
    if not first:
        return []
    size = FCM_BATCH if first.provider == "fcm" else APNS_CONCURRENCY
    batch = list(queue.filter(provider=first.provider)[:size])
    lease = uuid.uuid4()
    exhausted = []
    claimed_ids = []
    for row in batch:
        if row.attempts >= LIMIT:
            row.claim = None
            exhausted.append(row.pk)
        else:
            row.claim = lease
            claimed_ids.append(row.pk)
    if exhausted:
        PushDelivery.objects.filter(pk__in=exhausted).update(
            claim=None, lease_until=None, state=State.FAILED, last_error="attempt_limit"
        )
        for pk in exhausted:
            logger.error("Push failure delivery=%s category=%s", pk, "attempt_limit")
    if claimed_ids:
        PushDelivery.objects.filter(pk__in=claimed_ids).update(
            claim=lease, state=State.SENDING, sending_started_at=now, lease_until=now + timedelta(minutes=5),
            attempts=F("attempts") + 1,
        )
    return batch


def locked_claims(claims: list[PushDelivery]) -> list[PushDelivery]:
    """Lock installations, then families, then matching leases in stable order before each phase."""
    devices = UserDevice.objects.select_for_update().order_by("pk").in_bulk([row.device_id for row in claims])
    families = (
        DeviceSession.objects.select_for_update(of=("self",)).order_by("pk")
        .select_related("user__notificationpreference")
        .annotate(reviewer=Exists(User.objects.filter(pk=OuterRef("user_id"), groups__name=REVIEWERS)))
        .in_bulk([row.session_id for row in claims])
    )
    visible = playable_events(published_events(), "mobile")
    rows = (
        PushDelivery.objects.select_for_update(of=("self",)).order_by("pk")
        .filter(state=State.SENDING, claim=claims[0].claim)
        .select_related("notification__dispatch")
        .annotate(visible=Exists(visible.filter(pk=OuterRef("notification__event_id"))))
        .in_bulk([row.pk for row in claims])
    )
    locked = []
    for claim in claims:
        row, family, device = rows.get(claim.pk), families.get(claim.session_id), devices.get(claim.device_id)
        if not row or not family or not device or row.claim != claim.claim:
            continue
        if (row.device_id, row.session_id, row.user_id, family.device_id) != (
            device.pk, family.pk, family.user_id, device.pk
        ):
            continue
        family.device = device
        row.session, row.device = family, device
        locked.append(row)
    return locked


def preference_for(row: PushDelivery) -> NotificationPreference:
    """Use the latest account preferences fetched with the locked family."""
    return getattr(row.session.user, "notificationpreference", None) or NotificationPreference()


@dataclass(frozen=True)
class PrepareContext:
    """Batch-scoped lookups shared across locked rows in a single prepare transaction."""

    locked_platforms: set[str]
    unread_counts: dict[int, int]
    matched_users: dict[int, set[int]]


def build_prepare_context(rows: list[PushDelivery]) -> PrepareContext:
    """Load platform lock policy, follow matches and unread totals once per delivery batch."""
    locked = set(MobileAppConfig.objects.filter(flags__app_lock_required=True).values_list("platform", flat=True))
    dispatch_users: dict[int, tuple[dict, set[int]]] = {}
    badge_users: set[int] = set()
    for row in rows:
        prefs = preference_for(row)
        notice = row.notification
        if notice.dispatch_id and not prefs.new_sessions and prefs.followed:
            dispatch_users.setdefault(notice.dispatch_id, (notice.dispatch.targets, set()))[1].add(
                row.session.user_id
            )
        if prefs.show_previews and row.session.preview_pubkey and row.device.platform not in locked:
            badge_users.add(row.session.user_id)
    matched: dict[int, set[int]] = {}
    for dispatch_id, (targets, user_ids) in dispatch_users.items():
        matched[dispatch_id] = set(
            matched_follows(targets).filter(user_id__in=user_ids).values_list("user_id", flat=True)
        )
    counts: dict[int, int] = {}
    if badge_users:
        visible = playable_events(published_events(), "mobile")
        counts = dict(
            Notification.objects.filter(user_id__in=badge_users, read_at=None)
            .filter(Q(type="system", event=None) | Q(event__in=visible))
            .values("user_id")
            .annotate(total=Count("pk"))
            .values_list("user_id", "total")
        )
    return PrepareContext(locked_platforms=locked, unread_counts=counts, matched_users=matched)


def _matches_follow(row, matched_users) -> bool:
    """Check whether the recipient follows any frozen target for this dispatch."""
    notice = row.notification
    if matched_users is not None and notice.dispatch_id in matched_users:
        return row.session.user_id in matched_users[notice.dispatch_id]
    return matched_follows(notice.dispatch.targets).filter(user_id=row.session.user_id).exists()


def allowed(row, prefs, now, *, matched_users=None):
    """Re-evaluate every account, content, subscription and OS permission barrier."""
    family, device, notice = row.session, row.device, row.notification
    if not enabled() or family_error(family, now) or family.reviewer:
        return False
    if (
        device.push_quarantined
        or not device.notifications_enabled
        or not device.push_token
        or device.push_provider not in ("apns", "fcm")
    ):
        return False
    if notice.user_id != family.user_id or not row.visible:
        return False
    if not notice.dispatch_id:
        return family.user.is_staff and notice.type == "new_session"
    if notice.dispatch.review_only != settings.REVIEW_ENVIRONMENT:
        return False
    return prefs.new_sessions or (prefs.followed and _matches_follow(row, matched_users))


def prepare(row: PushDelivery, context: PrepareContext | None = None) -> providers.Message | None:
    """Retarget only within the locked family, or release the lease if quiet hours moved."""
    now = timezone.now()
    prefs = preference_for(row)
    matched = context.matched_users if context else None
    if not allowed(row, prefs, now, matched_users=matched):
        finish(row, State.SKIPPED)
        return None
    device = row.device
    row.deliver_after = quiet_end(prefs, device.timezone, now)
    if row.deliver_after > now:
        row.attempts -= 1
        finish(row, State.PENDING)
        return None
    destination = device.token_generation, digest(device.push_token), device.push_provider
    if (row.token_generation, row.token_hash, row.provider) != destination:
        row.token_generation, row.token_hash, row.provider = destination
        row.save(update_fields=["token_generation", "token_hash", "provider", "deliver_after"])
    badge = None
    locked = (
        device.platform in context.locked_platforms
        if context is not None
        else MobileAppConfig.objects.filter(platform=device.platform, flags__app_lock_required=True).exists()
    )
    if prefs.show_previews and row.session.preview_pubkey and not locked:
        total = context.unread_counts.get(row.session.user_id, 0) if context is not None else unread(row.session.user)
        badge = total + device.local_unread
    return providers.alert(device, row.session, row.notification, badge)


def retry(row, now, error):
    """Bound retries including uncertain outcomes after a worker crash."""
    if row.attempts >= LIMIT:
        finish(row, State.FAILED, "attempt_limit")
        return
    row.next_attempt_at = now + timedelta(seconds=random.uniform(30, 60) * 2 ** (row.attempts - 1))
    finish(row, State.PENDING, error)


def settle(row: PushDelivery, message: providers.Message, result: tuple[str, str]) -> bool:
    """Return True only for fenced acceptances that can share a single UPDATE."""
    device = row.device
    now = timezone.now()
    if family_error(row.session, now):
        finish(row, State.SKIPPED)
        return False
    old = (row.provider, row.token_hash, row.token_generation, message.environment)
    current = (
        device.push_provider,
        digest(device.push_token or ""),
        device.token_generation,
        device.apns_environment,
    )
    if old != current or device.push_token != message.token:
        if allowed(row, preference_for(row), now):
            retry(row, now, "registration_changed")
        else:
            finish(row, State.SKIPPED)
        return False
    outcome, error = result
    if outcome == providers.RETRY:
        retry(row, now, error)
        return False
    if error in providers.CONFIGURATION:
        row.next_attempt_at = now + timedelta(minutes=1)
    if error == "apns_quarantined":
        device.push_quarantined = True
        device.save(update_fields=["push_quarantined"])
    if outcome == providers.INVALID:
        clear_token(device, now)
    if outcome == providers.ACCEPTED:
        return True
    finish(row, outcome, error)
    return False


@contextmanager
def isolate(claim: PushDelivery):
    """Roll back a broken step before retiring only the lease this worker still owns."""
    try:
        yield
    except Exception:  # pylint: disable=broad-exception-caught
        if transaction.get_connection().needs_rollback:
            raise
        logger.exception("Unexpected push failure delivery=%s", claim.pk)
        try:
            with transaction.atomic():
                PushDelivery.objects.filter(pk=claim.pk, claim=claim.claim, state=State.SENDING).update(
                    state=State.FAILED, last_error="unexpected", lease_until=None, claim=None
                )
        except DatabaseError:
            logger.exception("Unable to retire push lease delivery=%s", claim.pk)


def run_locked(claims: list[PushDelivery], step) -> list:
    """Retry a rolled-back batch one lease at a time to isolate database failures."""
    try:
        with transaction.atomic():
            return step(locked_claims(claims))
    except DatabaseError:
        logger.exception("Push batch transaction failed")
    results = []
    for claim in claims:
        with isolate(claim), transaction.atomic():
            results.extend(step(locked_claims([claim])))
    return results


def prepare_batch(rows: list[PushDelivery]) -> list:
    """Keep a failure in one envelope from blocking the other messages."""
    try:
        context = build_prepare_context(rows) if rows else None
    except DatabaseError:
        raise
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("Push batch lookups failed, preparing deliveries individually")
        context = None
    outgoing = []
    for row in rows:
        with isolate(row):
            message = prepare(row, context)
            if message:
                outgoing.append((row, message))
    return outgoing


def settle_batch(outgoing: list, results: list) -> None:
    """Apply each response independently. Token clears acquire ownership locks one transaction at a time."""
    responses = {row.pk: (message, result) for (row, message), result in zip(outgoing, results, strict=True)}

    lease = outgoing[0][0].claim

    def apply(rows):
        accepted = []
        for row in rows:
            with isolate(row):
                if settle(row, *responses[row.pk]):
                    accepted.append(row.pk)
        if accepted:
            PushDelivery.objects.filter(pk__in=accepted, state=State.SENDING, claim=lease).update(
                state=State.ACCEPTED, claim=None, lease_until=None, last_error="", sent_at=timezone.now()
            )
        return []

    regular = []
    for row, _ in outgoing:
        if responses[row.pk][1][0] == providers.INVALID:
            run_locked([row], apply)
        else:
            regular.append(row)
    if regular:
        run_locked(regular, apply)


def transmit(provider: providers.Provider, outgoing: list) -> list:
    """Share the HTTP/2 connection across bounded APNs sends. Only the main thread uses Django."""
    messages = [message for _, message in outgoing]
    unexpected = (providers.FAILED, "unexpected")
    if messages[0].provider == "fcm":
        try:
            results = provider.send_fcm(messages)
            if len(results) == len(messages):
                return results
            logger.error("Incomplete Firebase batch response")
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("Unexpected Firebase batch failure")
        return [unexpected] * len(messages)

    def send_one(message):
        try:
            return provider.send(message)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("Unexpected APNs delivery failure")
            return unexpected

    with ThreadPoolExecutor(max_workers=APNS_CONCURRENCY) as pool:
        return list(pool.map(send_one, messages))


def dispatch_batch(provider: providers.Provider, outgoing: list) -> bool:
    """Stop after any deployment error. Disregard destructive results from the affected batch."""
    results = transmit(provider, outgoing)
    failure = next((error for _, error in results if error in providers.CONFIGURATION), None)
    if failure:
        logger.error("Stopping push delivery after deployment failure category=%s", failure)
        results = [
            (providers.FAILED, failure) if outcome == providers.INVALID or error == "apns_quarantined"
            else (outcome, error)
            for outcome, error in results
        ]
    settle_batch(outgoing, results)
    return not failure


def send_due(provider=None, budget=45):
    """Start batches until the queue empties or the tick budget expires. Always settle in-flight work."""
    if not enabled():
        return
    deadline = monotonic() + budget
    stale = timezone.now() - timedelta(minutes=15)
    if PushDelivery.objects.filter(
        Q(state=State.PENDING, deliver_after__lte=stale, next_attempt_at__lte=stale)
        | Q(state=State.SENDING, sending_started_at__lte=stale)
    ).exists():
        logger.error("Push backlog overdue by fifteen minutes")
    while monotonic() < deadline:
        batch = claim_due()
        if not batch:
            return
        claims = [row for row in batch if row.claim]
        if not claims:
            continue
        outgoing = run_locked(claims, prepare_batch)
        if outgoing and not dispatch_batch(provider or providers.transport(), outgoing):
            return
