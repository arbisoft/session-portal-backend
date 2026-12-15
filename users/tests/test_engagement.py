# pylint: disable=redefined-outer-name,unused-import
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from django.db import connections, transaction
from django.utils import timezone

from events.factories import PlaylistFactory, TagFactory
from events.slugs import rename_event
from users import inbox
from users.models import Notification, NotificationPreference, UserInboxState
from users.tests.engagement import ME, mobile, publish, uid
from users.tests.test_mobile import race

pytestmark = pytest.mark.django_db(transaction=True)
PREFS = ME + "notification-settings/"
FOLLOWS = ME + "follows/"
INBOX = ME + "notifications/"
READ = INBOX + "read/"


def test_follow(mobile):
    """Verify receipt namespace, all target kinds, revision ordering and deletion."""
    phone = mobile()
    event, tag, playlist = publish(), TagFactory(), PlaylistFactory()
    event.tags.add(tag)
    event.playlists.add(playlist)
    event.presenters.add(event.creator)
    client = phone.client
    for kind, obj in [("tag", tag), ("playlist", playlist), ("presenter", event.creator)]:
        url = f"{FOLLOWS}{kind}/{obj.pk}/"
        body = {"mutation_id": uid(), "base_revision": 0, "following": True}
        first = client.put(url, body, format="json")
        assert first.data["revision"] == 1
        changed = dict(body, following=False)
        assert client.put(url, changed, format="json").data["code"] == "idempotency_conflict"
        stale = client.put(url, dict(changed, mutation_id=uid()), format="json")
        assert stale.data["code"] == "revision_conflict" and stale.data["following"]
        updated = client.put(url, dict(changed, mutation_id=uid(), base_revision=1), format="json")
        assert updated.data["revision"] == 2
        assert client.put(url, body, format="json").data == first.data
    rows = client.get(FOLLOWS).data
    assert len(rows) == 3 and not any(row["following"] for row in rows)
    event.presenters.clear()
    assert client.put(url, dict(body, mutation_id=uid()), format="json").data["code"] == "follow_target_not_found"
    assert len(client.get(FOLLOWS).data) == 2


def test_preferences(mobile):
    """Merge independent fields and serialize competing devices without losing updates."""
    first, other = mobile(), mobile()
    default = first.client.get(PREFS).data
    assert default["new_sessions"] and not default["show_previews"] and not NotificationPreference.objects.exists()
    body = {"field": "new_sessions", "value": False, "base_revision": 0, "mutation_id": uid()}
    results = race(
        lambda: first.client.patch(PREFS, body, format="json"),
        lambda: other.client.patch(PREFS, dict(body, mutation_id=uid()), format="json"),
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    assert next(r for r in results if r.status_code == 409).data["value"] is False
    quiet = {
        "field": "quiet_hours",
        "value": {"start": "22:00", "end": "07:30"},
        "base_revision": 0,
        "mutation_id": uid(),
    }
    patch = first.client.patch
    assert patch(PREFS, quiet, format="json").data["revision"] == 1
    assert patch(PREFS, dict(quiet, value=None), format="json").data["code"] == "idempotency_conflict"
    assert other.client.get(PREFS).data["quiet_hours"] == quiet["value"]
    assert (
        patch(PREFS, dict(quiet, value=None, mutation_id=uid(), base_revision=1), format="json").status_code == 200
    )
    assert patch(PREFS, quiet, format="json").data["revision"] == 1
    assert not first.client.get(PREFS).data["quiet_hours"]
    for value in (True, {}, {"start": "24:00", "end": "13:30"}):
        assert patch(PREFS, dict(quiet, value=value), format="json").status_code == 400
    assert patch(PREFS, dict(body, value=1), format="json").status_code == 400


def notify(user, event):
    """Commit a single notification and return its database identity."""
    item = Notification(user=user, event=event, type="new_session", title=event.title)
    Notification.objects.insert_sequenced([item])
    return item


def test_inbox_paging_and_read(mobile):
    """Keep first-page boundaries across hidden heads, late commits and reordered reads."""
    phone, other = mobile(), mobile("two")
    client, user = phone.client, phone.family.user
    event, hidden = publish(), publish()
    assert client.get(INBOX).data["head_seq"] == 0
    rows = [notify(user, event) for _ in range(21)]
    invisible = notify(user, hidden)
    hidden.status = "ARCHIVED"
    hidden.save()
    first = client.get(INBOX).json()
    assert first["head_seq"] == 22 and first["unread_count"] == 21
    assert [item["user_seq"] for item in first["results"]] == list(range(21, 1, -1))
    late = notify(user, event)
    last = client.get(INBOX, {"cursor": first["next"]}).json()
    assert last["head_seq"] == 23 and last["next"] is None and last["results"][0]["id"] == str(rows[0].pk)
    assert other.client.get(INBOX, {"cursor": first["next"]}).status_code == 400
    result = client.post(READ, {"ids": [invisible.pk, rows[0].pk]}, format="json").json()
    assert result["marked_ids"] == [str(rows[0].pk)] and result["read_through_seq"] == 0
    for value in (first["head_seq"], 1, 22):
        result = client.post(READ, {"read_through_seq": value}, format="json").json()
        assert result["read_through_seq"] == 22 and result["unread_count"] == 1
    assert Notification.objects.get(read_at=None) == late
    assert client.post(READ, {"read_through_seq": 999}, format="json").data["read_through_seq"] == 23
    assert client.post(READ, {"ids": [], "read_through_seq": 0}, format="json").status_code == 400


def test_lookup(mobile):
    """Renames resolve canonically and hidden or deleted destinations are strictly redacted."""
    phone, other = mobile(), mobile("two")
    event = publish()
    item = notify(phone.family.user, event)
    url = f"{INBOX}{item.pk}/"
    assert other.client.get(url).data["code"] == "not_found"
    rename_event(event.pk, "Fresh Name")
    assert phone.client.get(url).json()["path"] == "/videos/fresh-name"
    event.refresh_from_db()
    event.status = "DRAFT"
    event.save()
    assert phone.client.get(url).json() == {"id": str(item.pk), "path": None}
    event.videos.all().delete()
    event.delete()
    assert phone.client.get(url).json() == {"id": str(item.pk), "path": None}
    item.refresh_from_db()
    assert item.read_at is None
    item.delete()
    assert phone.client.get(url).status_code == 404


def test_inbox_snapshot(mobile, monkeypatch):
    """A commit between results and watermarks cannot enter the open snapshot."""
    phone, event = mobile(), publish()
    user = phone.family.user
    notify(user, event)
    original = inbox.serialize

    def append():
        try:
            notify(user, event)
        finally:
            connections.close_all()

    def interleaved(item):
        with ThreadPoolExecutor(1) as pool:
            pool.submit(append).result(timeout=10)
        return original(item)

    monkeypatch.setattr(inbox, "serialize", interleaved)
    result = phone.client.get(INBOX).json()
    assert result["head_seq"] == result["unread_count"] == len(result["results"]) == 1
    assert UserInboxState.objects.get().last_seq == 2
    future = timezone.now() + timedelta(minutes=2)
    UserInboxState.objects.update(last_display_at=future)
    assert notify(user, event).display_at == future


def test_unfollow_archived_target(mobile):
    """Only a prior subscriber can remove a hidden target."""
    event, tag = publish(), TagFactory()
    event.tags.add(tag)
    client = mobile().client
    url = f"{FOLLOWS}tag/{tag.pk}/"
    body = {"mutation_id": uid(), "base_revision": 0, "following": True}
    assert client.put(url, body, format="json").status_code == 200
    event.status = "ARCHIVED"
    event.save()
    removal = dict(body, mutation_id=uid(), base_revision=1, following=False)
    assert mobile("two").client.put(url, removal, format="json").status_code == 404
    result = client.put(url, removal, format="json")
    assert result.data["revision"] == 2 and not result.data["following"]
    assert client.put(url, dict(body, mutation_id=uid(), base_revision=2), format="json").status_code == 404


def test_inbox_insert_commit_order(mobile, monkeypatch):
    """Start the outer transaction first, then let another connection allocate and commit first."""
    user, event = mobile().family.user, publish()

    def insert_first():
        try:
            return notify(user, event)
        finally:
            connections.close_all()

    manager = Notification.objects
    lock = manager.lock_inboxes
    committed = []

    def interleave(ids):
        monkeypatch.setattr(manager, "lock_inboxes", lock)
        with ThreadPoolExecutor(1) as pool:
            committed.append(pool.submit(insert_first).result(timeout=20))
        return lock(ids)

    monkeypatch.setattr(manager, "lock_inboxes", interleave)
    with transaction.atomic():
        assert not Notification.objects.filter(user=user).exists()
        second = notify(user, event)
    first = committed[0]
    assert [first.user_seq, second.user_seq] == [1, 2]
    assert first.display_at <= second.display_at
    assert UserInboxState.objects.get(user=user).last_seq == 2
