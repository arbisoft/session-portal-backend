"""Exercise real transactions against deterministic Workspace pages."""

# pylint: disable=redefined-outer-name
import uuid
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from celery.exceptions import Retry

from django.core.cache import cache
from django.utils import timezone

from events.factories import UserFactory
from events.models import DownloadLicense
from users.directory import ENDPOINT, SCOPE, GoogleDirectory, Uncertain, age_seconds, synchronize
from users.models import DeviceSession, DirectoryRun, GoogleIdentity, UserDevice
from users.sessions import revoke_user_sessions
from users.tasks import monitor_directory, sync_directory
from users.tests.test_mobile import LOGIN, attempt, post, proof

pytestmark = pytest.mark.django_db
TENANT = "C00001"


def member(subject, **fields):
    """Use immutable IDs, deliberately without an email."""
    return {"id": subject, "customerId": TENANT, "archived": False, "suspended": False, **fields}


def page(*rows, **fields):
    """Build the provider's partial-response envelope."""
    return {"kind": "admin#directory#users", "users": list(rows), **fields}


class FakeDirectory:  # pylint: disable=too-few-public-methods
    """Keep the deleted lookup independent of the live collection."""

    def __init__(self, live, deleted=None):
        self.pages = {False: iter(live), True: iter(deleted or [])}
        self.calls = []

    def page(self, *, customer, deleted, token):
        """Record each requested token, including retries."""
        self.calls.append((customer, deleted, token))
        result = next(self.pages[deleted])
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture(autouse=True)
def tenant(settings):
    """Set the provider boundary explicitly, with no production credentials."""
    cache.clear()
    settings.DIRECTORY_ENABLED = True
    settings.DIRECTORY_CUSTOMER = TENANT
    settings.DIRECTORY_MIN_POPULATION = 1
    settings.DIRECTORY_MAX_DISABLE = 5


@pytest.fixture
def account(monkeypatch):
    """Open two families and an offline licence for the same verified subject."""
    monkeypatch.setattr("users.v1.mobile.verify_google_proof", proof)
    for _ in range(2):
        assert post(LOGIN, attempt()).status_code == 200
    family = DeviceSession.objects.first()
    UserDevice.objects.filter(pk=family.device_id).update(push_token="held")
    DownloadLicense.objects.create(
        session=family,
        user=family.user,
        transfer_id=uuid.uuid4(),
        event_id=1,
        association_id=uuid.uuid4(),
        media_version=1,
        validated_visibility_version=1,
        offline_valid_until=timezone.now() + timedelta(days=7),
    )
    return family.user


@pytest.mark.parametrize("status", ["suspended", "archived", "deleted"])
def test_offboarding(account, status):
    """Only the matching immutable subject loses every live credential."""
    other = UserFactory(email=account.email)
    live = [page(member("two"), nextPageToken="next"), page(member("three"))]
    deleted = []
    if status == "deleted":
        deleted = [
            page(member("other", deletionTime="2020-01-01T00:00:00Z"), nextPageToken="more"),
            page(member("one", deletionTime="2020-01-01T00:00:00Z")),
        ]
    else:
        live[-1]["users"].append(member("one", **{status: True}))
    client = FakeDirectory(live, deleted)
    assert synchronize(client) == 1
    assert client.calls[:2] == [(TENANT, False, None), (TENANT, False, "next")]
    if deleted:
        assert client.calls[2:] == [(TENANT, True, None), (TENANT, True, "more")]
    account.refresh_from_db()
    other.refresh_from_db()
    assert not account.is_active and other.is_active
    assert DirectoryRun.objects.get().snapshot["one"] == status
    assert DeviceSession.objects.filter(revoke_reason="account_inactive").count() == 2
    assert not UserDevice.objects.exclude(active_session=None, push_token=None).exists()
    assert DownloadLicense.objects.get().revision == 2
    assert post(LOGIN, attempt()).data["code"] == "account_inactive"
    assert age_seconds() < 60


@pytest.mark.parametrize(
    "live,deleted",
    [
        ([page(member("one", suspended=True), nextPageToken="a"), TimeoutError()], []),
        ([page(member("one"), nextPageToken="a"), page(member("two"), nextPageToken="a")], []),
        ([page(member("one"), member("one"))], []),
        ([page(member("one", customerId="another"))], []),
        ([page(member("one", suspended=None))], []),
        ([page(member("one"), nextPageToken="")], []),
        ([page()], []),
        ([{"error": {"code": 429}}], []),
        ([page(member("two"))], [page(member("one"))]),
        ([page(member("two"))], [page(member("three", deletionTime="2020-01-01T00:00:00Z"))]),
        (
            [page(member("two"))],
            [page(member("one", deletionTime="2020-01-01T00:00:00Z"), nextPageToken="x"), TimeoutError()],
        ),
    ],
)
def test_quarantine(account, live, deleted):
    """A partial snapshot or uncertain lookup never advances health or changes account state."""
    with patch("users.directory.logger.error") as alert, pytest.raises(Uncertain):
        synchronize(FakeDirectory(live, deleted))
    alert.assert_called_once()
    account.refresh_from_db()
    assert account.is_active and not DeviceSession.objects.exclude(revoked_at=None).exists()
    assert DownloadLicense.objects.get().revision == 1
    assert DirectoryRun.objects.get().status == "quarantined" and age_seconds() is None


def test_atomic_rollback(account):
    """Even a failure after revocation rolls back the whole offboarding transaction."""
    def fail(user_id):
        revoke_user_sessions(user_id)
        raise RuntimeError("provider detail")

    with patch("users.directory.revoke_user_sessions", fail), pytest.raises(Uncertain):
        synchronize(FakeDirectory([page(member("one", suspended=True))]))
    account.refresh_from_db()
    assert account.is_active and DeviceSession.objects.filter(revoked_at=None).count() == 2
    assert DownloadLicense.objects.get().revision == 1 and UserDevice.objects.filter(push_token="held").exists()
    assert DirectoryRun.objects.get().reason == "RuntimeError"


def test_volume_and_watermark(account):
    """Check both population drift and first-run disable volume."""
    identity = GoogleIdentity.objects.get()
    GoogleIdentity.objects.create(user=UserFactory(), sub="two", iss=identity.iss)
    with pytest.raises(Uncertain, match="disable_volume"):
        synchronize(FakeDirectory([page(member("one", suspended=True), member("two", archived=True))]))
    assert synchronize(FakeDirectory([page(member("one"), member("two"), member("three"), member("four"))])) == 0
    last = DirectoryRun.objects.get(status="complete")
    with pytest.raises(Uncertain, match="population_change"):
        synchronize(FakeDirectory([page(member("one", archived=True), member("two"))]))
    account.refresh_from_db()
    last.refresh_from_db()
    assert last.snapshot["one"] == "active" and account.is_active


def test_age_and_retry(settings):
    """Retry quota failure and alarm on absence, timeouts and stale success."""
    with (
        patch("users.directory.GoogleDirectory", return_value=FakeDirectory([Uncertain("provider_429")])),
        patch.object(sync_directory, "retry", side_effect=Retry()) as retry,
        pytest.raises(Retry),
    ):
        sync_directory.run()
    retry.assert_called_once()
    with patch("users.tasks.logger.error") as alert:
        monitor_directory()
        alert.assert_called_once()
        assert synchronize(FakeDirectory([page(member("active"))])) == 0
        monitor_directory()
        alert.assert_called_once()
        DirectoryRun.objects.create(customer=TENANT)
        DirectoryRun.objects.update(started_at=timezone.now() - timedelta(hours=25))
        with patch.object(sync_directory, "delay") as retry:
            monitor_directory()
            retry.assert_called_once()
        assert alert.call_count == 3
    settings.REVIEW_ENVIRONMENT = True
    assert sync_directory.run() is None
    settings.REVIEW_ENVIRONMENT = False
    settings.DIRECTORY_ENABLED = False
    assert sync_directory.run() is None


def test_provider(settings):
    """Use delegated read-only access and reject quota responses without exposing their body."""
    settings.DIRECTORY_CREDENTIALS_FILE = "/run/private/directory.json"
    settings.DIRECTORY_ADMIN = "admin@example.org"
    with (
        patch("users.directory.Credentials.from_service_account_file") as credentials,
        patch("users.directory.AuthorizedSession") as session,
    ):
        provider = GoogleDirectory()
        credentials.assert_called_once_with(
            settings.DIRECTORY_CREDENTIALS_FILE, scopes=[SCOPE], subject=settings.DIRECTORY_ADMIN
        )
        get = session.return_value.get
        get.return_value = Mock(status_code=429)
        with pytest.raises(Uncertain, match="provider_429"):
            provider.page(customer=TENANT, deleted=True, token="next")
        assert get.call_args.args == (ENDPOINT,)
        params = get.call_args.kwargs["params"]
        assert params["showDeleted"] == "true" and params["customer"] == TENANT and params["pageToken"] == "next"


def test_freshness_endpoint(client):
    """A missing or over-age snapshot alerts independently of API liveness."""
    route = "/api/v1/health/"
    response = client.get(route)
    assert response.status_code == 200 and response.json()["directory_stale"]
    assert response.json()["directory_age_seconds"] is None
    synchronize(FakeDirectory([page(member("one"))]))
    healthy = client.get(route)
    assert healthy.status_code == 200 and healthy.json()["directory_age_seconds"] < 60
    DirectoryRun.objects.update(started_at=timezone.now() - timedelta(hours=25))
    stale = client.get(route)
    assert stale.status_code == 200 and stale.json()["healthy"] and stale.json()["directory_stale"]
    assert not healthy.json()["directory_stale"]


def test_superseded_snapshot(account):
    """A slower older response cannot undo a newer successful snapshot."""
    class SlowDirectory(FakeDirectory):  # pylint: disable=too-few-public-methods
        """Finish a newer sync during pagination."""

        def page(self, **kwargs):
            synchronize(FakeDirectory([page(member("one"))]))
            return super().page(**kwargs)

    with pytest.raises(Uncertain, match="superseded"):
        synchronize(SlowDirectory([page(member("one", suspended=True))]))
    account.refresh_from_db()
    assert account.is_active and DirectoryRun.objects.get(status="complete").snapshot == {"one": "active"}


@pytest.mark.parametrize("deleted", [page(), {"kind": "admin#directory#users"}])
def test_resolve_historical_deletion(account, deleted, django_capture_on_commit_callbacks):
    """Operator confirmation removes a long-deleted account from the next active link set."""
    other = UserFactory()
    GoogleIdentity.objects.create(user=other, sub="two", iss=GoogleIdentity.objects.get().iss)
    live = page(member("two", suspended=True))
    with pytest.raises(Uncertain, match="unconfirmed_deletion"):
        synchronize(FakeDirectory([live], [deleted]))
    run = DirectoryRun.objects.get()
    assert run.unconfirmed_count == 1 and run.unconfirmed_user_ids == [account.pk]
    assert run.snapshot == {} and age_seconds() is None
    other.refresh_from_db()
    assert other.is_active
    with django_capture_on_commit_callbacks(execute=True):
        account.is_active = False
        account.save(update_fields=["is_active"])
    assert not DeviceSession.objects.filter(user=account, revoked_at=None).exists()
    assert synchronize(FakeDirectory([live])) == 1
    other.refresh_from_db()
    assert not other.is_active and age_seconds() < 60


@pytest.mark.parametrize("minimum", [0, -1])
def test_explicit_minimum(settings, minimum):
    """Quarantine an unconfigured tenant before the provider is contacted."""
    settings.DIRECTORY_MIN_POPULATION = minimum
    client = FakeDirectory([])
    with pytest.raises(Uncertain, match="configuration"):
        synchronize(client)
    assert not client.calls and DirectoryRun.objects.get().status == "quarantined"
