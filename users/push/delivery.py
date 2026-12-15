"""Claim, prepare and settle a delivery without holding database locks over provider I/O."""

import logging
import random
import uuid
from contextlib import contextmanager
from datetime import timedelta

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone

from events.visibility import visible_events_for
from users.inbox import unread
from users.models import REVIEWERS, DeviceSession, MobileAppConfig, PushDelivery, UserDevice
from users.push import providers
from users.push.publication import enabled, matched_follows
from users.push.quiet import quiet_end
from users.sessions import clear_token, digest
from users.subscriptions import preferences
from users.tokens import family_error

logger = logging.getLogger("asp_api")
State = PushDelivery.State
LIMIT = 5


def finish(row, state, error=""):
    """Retire the current lease before making a result visible."""
    row.claim = row.lease_until = None
    row.state = state
    row.last_error = error
    row.save()
    if state == State.FAILED:
        logger.error("Push failure delivery=%s category=%s", row.pk, error)


def claim_due():
    """Claim one item at a time to keep provider time outside every transaction."""
    now = timezone.now()
    due = Q(state=State.PENDING, deliver_after__lte=now, next_attempt_at__lte=now)
    due |= Q(state=State.FAILED, last_error__in=providers.CONFIGURATION, next_attempt_at__lte=now, attempts__lt=LIMIT)
    abandoned = Q(state=State.SENDING, lease_until__lte=now)
    with transaction.atomic():
        row = (
            PushDelivery.objects.select_for_update(skip_locked=True)
            .filter(due | abandoned)
            .order_by("next_attempt_at", "pk")
            .first()
        )
        if not row:
            return None
        if row.attempts >= LIMIT:
            finish(row, State.FAILED, "attempt_limit")
            return row
        row.claim = uuid.uuid4()
        row.state = State.SENDING
        row.sending_started_at = now
        row.lease_until = now + timedelta(minutes=5)
        row.attempts += 1
        row.save()
        return row


def locked_claim(claim):
    """Reacquire installation and family before the lease to match registration lock order."""
    device = UserDevice.objects.select_for_update().filter(pk=claim.device_id).first()
    family = DeviceSession.objects.select_for_update().filter(pk=claim.session_id).first()
    row = (
        PushDelivery.objects.select_for_update().filter(pk=claim.pk, state=State.SENDING, claim=claim.claim).first()
    )
    if not row or not family or not device:
        return None
    if (
        row.device_id != device.pk
        or row.session_id != family.pk
        or row.user_id != family.user_id
        or family.device_id != device.pk
    ):
        return None
    family.device = device
    row.session, row.device = family, device
    return row


def allowed(row, prefs, now):
    """Re-evaluate every account, content, subscription and OS permission barrier."""
    family, device, notice = row.session, row.device, row.notification
    if not enabled() or family_error(family, now) or family.user.groups.filter(name=REVIEWERS).exists():
        return False
    if (
        device.push_quarantined
        or not device.notifications_enabled
        or not device.push_token
        or device.push_provider not in ("apns", "fcm")
    ):
        return False
    if (
        notice.user_id != family.user_id
        or not visible_events_for(family.user, client="mobile").filter(pk=notice.event_id).exists()
    ):
        return False
    if not notice.dispatch_id:
        return family.user.is_staff and notice.type == "new_session"
    if notice.dispatch.review_only != settings.REVIEW_ENVIRONMENT:
        return False
    return prefs.new_sessions or (
        prefs.followed
        and matched_follows(notice.dispatch.targets).filter(user_id=family.user_id).exists()
    )


@transaction.atomic
def prepare(claim):
    """Retarget only within the claimed family, or release the lease if quiet hours moved."""
    row = locked_claim(claim)
    if not row:
        return None
    now = timezone.now()
    prefs = preferences(row.session.user)
    if not allowed(row, prefs, now):
        finish(row, State.SKIPPED)
        return None
    device = row.device
    row.deliver_after = quiet_end(prefs, device.timezone, now)
    if row.deliver_after > now:
        row.attempts -= 1
        finish(row, State.PENDING)
        return None
    row.token_generation, row.token_hash = device.token_generation, digest(device.push_token)
    row.provider = device.push_provider
    row.save(update_fields=["token_generation", "token_hash", "provider", "deliver_after"])
    badge = None
    if (
        prefs.show_previews
        and row.session.preview_pubkey
        and not MobileAppConfig.objects.filter(platform=device.platform, flags__app_lock_required=True).exists()
    ):
        badge = unread(row.session.user) + device.local_unread
    return providers.alert(device, row.session, row.notification, badge)


def retry(row, now, error):
    """Bound retries including uncertain outcomes after a worker crash."""
    if row.attempts >= LIMIT:
        finish(row, State.FAILED, "attempt_limit")
        return
    row.next_attempt_at = now + timedelta(seconds=random.uniform(30, 60) * 2 ** (row.attempts - 1))
    finish(row, State.PENDING, error)


@transaction.atomic
def settle(claim, message, result):
    """Discard stale outcomes so a previous registration cannot prune its replacement."""
    row = locked_claim(claim)
    if not row:
        return
    device = row.device
    now = timezone.now()
    if family_error(row.session, now):
        finish(row, State.SKIPPED)
        return
    old = (row.provider, row.token_hash, row.token_generation, message.environment)
    current = (
        device.push_provider,
        digest(device.push_token or ""),
        device.token_generation,
        device.apns_environment,
    )
    if old != current or device.push_token != message.token:
        if allowed(row, preferences(row.session.user), now):
            retry(row, now, "registration_changed")
        else:
            finish(row, State.SKIPPED)
        return
    outcome, error = result
    if outcome == providers.RETRY:
        retry(row, now, error)
        return
    if error in providers.CONFIGURATION:
        row.next_attempt_at = now + timedelta(minutes=1)
    if error == "apns_quarantined":
        device.push_quarantined = True
        device.save(update_fields=["push_quarantined"])
    if outcome == providers.INVALID:
        clear_token(device, now)
    if outcome == providers.ACCEPTED:
        row.sent_at = now
    finish(row, outcome, error)


@contextmanager
def isolate(claim: PushDelivery):
    """Roll back a broken step before retiring only the lease this worker still owns."""
    try:
        yield
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("Unexpected push failure delivery=%s", claim.pk)
        try:
            with transaction.atomic():
                PushDelivery.objects.filter(pk=claim.pk, claim=claim.claim, state=State.SENDING).update(
                    state=State.FAILED, last_error="unexpected", lease_until=None, claim=None
                )
        except DatabaseError:
            logger.exception("Unable to retire push lease delivery=%s", claim.pk)


def send_due(provider=None, limit=100):
    """Drain a bounded number of due claims; expired leases are eligible on the next sweep."""
    if not enabled():
        return
    now = timezone.now()
    stale = now - timedelta(minutes=15)
    if PushDelivery.objects.filter(
        Q(state=State.PENDING, deliver_after__lte=stale, next_attempt_at__lte=stale)
        | Q(state=State.SENDING, sending_started_at__lte=stale)
    ).exists():
        logger.error("Push backlog overdue by fifteen minutes")
    for _ in range(limit):
        claim = claim_due()
        if claim is None:
            break
        if claim.claim:
            with isolate(claim):
                message = prepare(claim)
                if message:
                    result = (provider or providers.transport()).send(message)
                    settle(claim, message, result)
                    if result[1] in providers.CONFIGURATION:
                        logger.error("Stopping push delivery after deployment failure category=%s", result[1])
                        return
