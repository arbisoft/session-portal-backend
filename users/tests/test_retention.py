# pylint: disable=redefined-outer-name,unused-import
import hashlib
import uuid
from datetime import timedelta

import pytest

from django.core.files.storage import FileSystemStorage
from django.utils import timezone

from events.factories import TagFactory
from events.models import DownloadLicense, MediaRendition, ViewReceipt
from events.tasks import reconcile_licences
from users.models import (
    DeviceRegistrationReceipt,
    DeviceRevokeReceipt,
    DeviceSession,
    FollowState,
    MutationReceipt,
    Notification,
    PushTokenOwnership,
    PushTokenTombstone,
    ReattestProofUse,
    UserDevice,
)
from users.tasks import expire_stale_sessions, prune_credentials, prune_engagement
from users.tests.engagement import ME, mobile, publish, uid
from users.tests.test_engagement import notify

pytestmark = pytest.mark.django_db


def test_pruning_preserves_fences(mobile):
    """Run every sweep between a confirmation and an intervening ownership change."""
    first, second, third = mobile(), mobile(), mobile()
    first.put()
    second.put()
    _, delayed = first.confirm()
    old = timezone.now() - timedelta(days=181)
    PushTokenTombstone.objects.update(migrated_at=old)
    user = first.family.user
    ViewReceipt.objects.create(user=user, operation_id=uid(), event_id=123, view_count=2)
    DeviceRevokeReceipt.objects.create(user=user, operation_id=uid(), expected_session_ids=[], response_json={})
    notify(user, publish())
    for model in (ViewReceipt, DeviceRevokeReceipt, DeviceRegistrationReceipt, Notification):
        model.objects.update(created_at=old)
    prune_credentials()
    prune_engagement()
    expire_stale_sessions()
    assert ReattestProofUse.objects.count() == PushTokenTombstone.objects.count() == 1
    assert PushTokenOwnership.objects.get().assignment_seq == 2
    assert not any(
        model.objects.exists()
        for model in (ViewReceipt, DeviceRevokeReceipt, DeviceRegistrationReceipt, Notification)
    )
    third.put()
    assert first.put(delayed).data["code"] == "token_ownership_conflict"
    ReattestProofUse.objects.update(retain_until=old)
    prune_credentials()
    assert not ReattestProofUse.objects.exists() and PushTokenOwnership.objects.get().assignment_seq == 3


def test_follow_floor(mobile):
    """A missing tombstone cannot resurrect an old revision-zero write."""
    phone, tag, event = mobile(), TagFactory(), publish()
    event.tags.add(tag)
    url = f"{ME}follows/tag/{tag.pk}/"
    data = {"mutation_id": uid(), "following": False, "base_revision": 0}
    assert phone.client.put(url, data, format="json").data["revision"] == 1
    old = timezone.now() - timedelta(days=91)
    FollowState.objects.update(updated_at=old)
    MutationReceipt.objects.update(created_at=old)
    prune_credentials()
    prune_engagement()
    assert not FollowState.objects.exists() and not MutationReceipt.objects.exists()
    data.update(mutation_id=uid(), following=True)
    result = phone.client.put(url, data, format="json")
    assert result.data["code"] == "revision_conflict" and result.data["revision"] == 1
    data.update(mutation_id=uid(), base_revision=1)
    assert phone.client.put(url, data, format="json").data["revision"] == 2


def test_stale_device(mobile):
    """A still-live installation survives until both activity clocks are stale."""
    phone = mobile()
    phone.put()
    old = timezone.now() - timedelta(days=91)
    UserDevice.objects.update(last_seen_at=old)
    prune_engagement()
    assert phone.device.push_token
    DeviceSession.objects.update(last_seen_at=old)
    prune_engagement()
    assert not phone.device.push_token and phone.family.revoked_at
    assert PushTokenOwnership.objects.get().assignment_seq == 2


def test_reconcile(mobile, tmp_path, monkeypatch):
    """Do not renew an epoch during reconciliation or revive a revoked licence."""
    phone, event = mobile(), publish()
    asset = event.videos.get()
    monkeypatch.setattr(MediaRendition.file.field, "storage", FileSystemStorage(location=tmp_path))
    content = b"encoded"
    (tmp_path / "360p.mp4").write_bytes(content)
    rendition = MediaRendition.objects.create(
        file="360p.mp4",
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        video_asset=asset,
        media_version=asset.media_version,
        kind="mp4",
        label="360p",
        height=360,
        bitrate_kbps=500,
        status="READY",
    )
    licence = DownloadLicense.objects.create(
        session=phone.family,
        transfer_id=uuid.uuid4(),
        user=phone.family.user,
        event_id=event.pk,
        video_asset=asset,
        rendition=rendition,
        association_id=asset.association_id,
        media_version=asset.media_version,
        offline_valid_until=timezone.now() + timedelta(days=10),
        validated_visibility_version=event.visibility_version - 1,
    )
    assert reconcile_licences() == 0
    rendition.status = "RETIRED"
    rendition.save()
    assert reconcile_licences() == 1 and reconcile_licences(full=True) == 0
    licence.refresh_from_db()
    assert licence.revoked_at and licence.revision == 2
