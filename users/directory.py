"""Collect the entire Workspace customer before applying any account denial."""

import logging
from datetime import timedelta
from typing import Protocol

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from users.identity import ISSUER, advisory_lock
from users.models import DeviceSession, DirectoryRun, GoogleIdentity, User, UserDevice
from users.sessions import revoke_user_sessions

logger = logging.getLogger("asp_api")
ENDPOINT = "https://admin.googleapis.com/admin/directory/v1/users"
SCOPE = "https://www.googleapis.com/auth/admin.directory.user.readonly"


class Uncertain(Exception):
    """An incomplete or contradictory run must not affect credentials."""


class UnconfirmedDeletion(Uncertain):
    """Carry only portal IDs out of the rolled-back snapshot transaction."""

    def __init__(self, user_ids: list[int]):
        super().__init__("unconfirmed_deletion")
        self.user_ids = sorted(user_ids)


class DirectoryClient(Protocol):  # pylint: disable=too-few-public-methods
    """One page from the customer-wide live or deleted collection."""

    def page(self, *, customer: str, deleted: bool, token: str | None) -> dict:
        """Return a Directory users.list response."""


class GoogleDirectory:  # pylint: disable=too-few-public-methods
    """A delegated read-only service account, with no credentials in messages or task arguments."""

    def __init__(self):
        if not settings.DIRECTORY_CREDENTIALS_FILE or not settings.DIRECTORY_ADMIN:
            raise Uncertain("configuration")
        credentials = Credentials.from_service_account_file(
            settings.DIRECTORY_CREDENTIALS_FILE, scopes=[SCOPE], subject=settings.DIRECTORY_ADMIN
        )
        self.session = AuthorizedSession(credentials)

    def page(self, *, customer, deleted, token):
        """Fetch all domains of the configured customer, never just a primary email domain."""
        fields = "id,customerId,deletionTime" if deleted else "id,customerId,suspended,archived"
        params = {
            "customer": customer,
            "showDeleted": str(deleted).lower(),
            "maxResults": 500,
            "projection": "full",
            "fields": f"kind,nextPageToken,users({fields})",
        }
        if token:
            params["pageToken"] = token
        response = self.session.get(ENDPOINT, params=params, timeout=20, allow_redirects=False)
        if response.status_code != 200:
            raise Uncertain(f"provider_{response.status_code}")
        return response.json()


def status_of(row, deleted):
    """Require positive provider evidence, never infer deletion from an empty search or 404."""
    if deleted:
        when = parse_datetime(row.get("deletionTime", ""))
        if not when or timezone.is_naive(when) or when > timezone.now():
            raise Uncertain("invalid_deletion")
        return "deleted"
    if not isinstance(row.get("suspended"), bool) or not isinstance(row.get("archived"), bool):
        raise Uncertain("incomplete_status")
    if row["archived"]:
        return "archived"
    return "suspended" if row["suspended"] else "active"


def collect(client: DirectoryClient, customer, *, deleted=False):
    """Reject partial pages, repeated subjects, cross-tenant data and cyclic pagination."""
    result = {}
    seen = set()
    token = None
    while True:
        page = client.page(customer=customer, deleted=deleted, token=token)
        if not isinstance(page, dict) or page.get("kind") != "admin#directory#users" or "error" in page:
            raise Uncertain("invalid_page")
        rows = page.get("users", [])
        if deleted and token is None and rows == [] and "nextPageToken" not in page:
            return {}
        if not isinstance(rows, list) or not rows:
            raise Uncertain("empty_page")
        for row in rows:
            subject = row.get("id")
            if not isinstance(subject, str) or not subject.strip() or subject in result:
                raise Uncertain("invalid_subject")
            if row.get("customerId") != customer:
                raise Uncertain("wrong_tenant")
            result[subject] = status_of(row, deleted)
        if "nextPageToken" not in page:
            return result
        token = page["nextPageToken"]
        if not isinstance(token, str) or not token.strip() or token in seen:
            raise Uncertain("invalid_pagination")
        seen.add(token)


def completed(customer):
    """Only a committed snapshot may move the health watermark or serve as a baseline."""
    return DirectoryRun.objects.filter(customer=customer, status="complete").order_by("-started_at", "-pk")


def age_seconds():
    """Use start time so a slow snapshot cannot make stale information look fresh."""
    last = completed(settings.DIRECTORY_CUSTOMER).only("started_at").first()
    return int((timezone.now() - last.started_at).total_seconds()) if last else None


def targets(snapshot, links, previous):
    """Quarantine unusual population movement or excessive denial counts, even on the first run."""
    if len(snapshot) < settings.DIRECTORY_MIN_POPULATION:
        raise Uncertain("low_population")
    if previous and abs(len(snapshot) - previous.population) > max(1, previous.population // 10):
        raise Uncertain("population_change")
    affected = {sub: pk for sub, pk in links.items() if snapshot.get(sub) != "active"}
    if len(affected) > min(settings.DIRECTORY_MAX_DISABLE, max(1, len(links) // 10)):
        raise Uncertain("disable_volume")
    return affected


def linked_users():
    """Only immutable, verified Google identities are in scope."""
    return GoogleIdentity.objects.filter(iss=ISSUER, user__is_active=True)


def lock_accounts(affected):
    """Follow login's installation-first order. Abort on concurrent linking or a new device."""
    ids = list(affected.values())
    sessions = DeviceSession.objects.filter(user_id__in=ids, revoked_at=None)
    devices = UserDevice.objects.select_for_update().filter(pk__in=sessions.values("device_id")).order_by("pk")
    locked_devices = list(devices.values_list("pk", flat=True))
    list(sessions.select_for_update().order_by("pk"))
    links = linked_users().select_for_update(of=("self",)).filter(sub__in=affected).order_by("pk")
    if dict(links.values_list("sub", "user_id")) != affected:
        raise Uncertain("identity_changed")
    users = User.objects.select_for_update().filter(pk__in=ids, is_active=True).only("pk").order_by("pk")
    if len(list(users)) != len(ids) or sessions.exclude(device_id__in=locked_devices).exists():
        raise Uncertain("concurrent_login")
    # Bypass the normal post-save callback because revocation belongs inside this transaction.
    User.objects.filter(pk__in=ids).update(is_active=False)
    for user_id in sorted(ids):
        revoke_user_sessions(user_id)


@transaction.atomic
def apply_snapshot(run, snapshot, deleted, links):
    """Fence older concurrent runs and commit deactivation, revocation and the watermark together."""
    advisory_lock("directory", run.customer)
    run = DirectoryRun.objects.select_for_update().get(pk=run.pk)
    if run.status != "running":
        raise Uncertain("closed_run")
    previous = completed(run.customer).only("pk", "population", "started_at").first()
    if previous and previous.pk > run.pk:
        raise Uncertain("superseded")
    if run.started_at < timezone.now() - timedelta(hours=1):
        raise Uncertain("stale_run")
    if dict(linked_users().values_list("sub", "user_id")) != links:
        raise Uncertain("identity_changed")
    missing = links.keys() - snapshot.keys()
    unconfirmed = missing - deleted.keys()
    if unconfirmed:
        raise UnconfirmedDeletion([links[subject] for subject in unconfirmed])
    if snapshot.keys() & deleted.keys():
        raise Uncertain("contradictory_status")
    affected = targets(snapshot, links, previous)
    if affected:
        lock_accounts(affected)
    if previous:
        DirectoryRun.objects.filter(pk=previous.pk).update(snapshot={})
    run.population = len(snapshot)
    run.snapshot = {**snapshot, **dict.fromkeys(missing, "deleted")}
    run.status = "complete"
    run.finished_at = timezone.now()
    run.disabled = len(affected)
    run.save()
    return run.disabled


def synchronize(client: DirectoryClient | None = None):
    """Collect outside locks. A failed run stores a safe category, never a partial snapshot."""
    if settings.REVIEW_ENVIRONMENT or not settings.DIRECTORY_ENABLED:
        return None
    run = DirectoryRun.objects.create(customer=settings.DIRECTORY_CUSTOMER)
    try:
        if not run.customer or run.customer == "my_customer" or settings.DIRECTORY_MIN_POPULATION < 1:
            raise Uncertain("configuration")
        client = client or GoogleDirectory()
        links = dict(linked_users().values_list("sub", "user_id"))
        snapshot = collect(client, run.customer)
        deleted = collect(client, run.customer, deleted=True) if links.keys() - snapshot.keys() else {}
        return apply_snapshot(run, snapshot, deleted, links)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        reason = str(exc) if isinstance(exc, Uncertain) else type(exc).__name__
        unresolved = exc.user_ids if isinstance(exc, UnconfirmedDeletion) else []
        DirectoryRun.objects.filter(pk=run.pk, status="running").update(
            status="quarantined", reason=reason, finished_at=timezone.now(),
            unconfirmed_count=len(unresolved), unconfirmed_user_ids=unresolved,
        )
        logger.error("Directory run quarantined run=%s reason=%s", run.pk, reason)
        raise Uncertain(reason) from None
