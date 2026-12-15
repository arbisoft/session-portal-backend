"""Best-effort background revocation, independent of durable alert delivery."""

import json
import logging
from functools import partial

from celery import shared_task
from cryptography.fernet import Fernet, InvalidToken

from django.conf import settings
from django.db import transaction

from users.push.providers import Message, transport

logger = logging.getLogger("asp_api")


def production():
    """Forbid revoke sends on staging and review even with misconfigured credentials."""
    return settings.PUSH_DELIVERY_ENABLED and not settings.REVIEW_ENVIRONMENT and settings.ORIGIN_ID == "staff-prod"


def enqueue_revoke(family):
    """Snapshot before clearing and keep raw tokens out of broker messages and logs."""
    device = family.device
    if (
        not production()
        or device.push_quarantined
        or not device.push_token
        or device.active_session_id != family.pk
    ):
        return
    snapshot = [device.push_provider, device.push_token, device.apns_environment, str(family.pk)]
    try:
        encrypted = Fernet(settings.MOBILE_REPLAY_KEY).encrypt(json.dumps(snapshot).encode()).decode()
    except (ValueError, TypeError):
        logger.error("Push revoke configuration failure")
        return
    transaction.on_commit(partial(send_revoke.apply_async, args=[encrypted], expires=300), robust=True)


@shared_task(ignore_result=True)
def send_revoke(encrypted):
    """Send the old immutable family ID only, with no badge, preview or event."""
    if not production():
        return
    try:
        provider, token, env, family_id = json.loads(Fernet(settings.MOBILE_REPLAY_KEY).decrypt(encrypted, ttl=300))
    except (InvalidToken, ValueError, TypeError):
        return
    data = {"v": "1", "origin_id": settings.ORIGIN_ID, "session_id": family_id, "type": "revoke"}
    transport().send(Message(provider, token, env, data))
