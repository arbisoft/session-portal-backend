import os
from datetime import timedelta

import pytest

from django.utils import timezone

from events.tests.test_migration_roundtrip import migrate


@pytest.mark.skipif(os.getenv("TEST_USE_MIGRATIONS") != "1", reason="Requires the real migration chain")
@pytest.mark.django_db(transaction=True)
def test_populated_inbox_roundtrip():
    """Round-trip both apps from BE-0 with existing notifications and platform policies."""
    migrate("events", "0023")
    old = migrate("users", "0003")
    try:
        owner = old.get_model("auth", "User").objects.create(username="inbox-migration")
        notices = old.get_model("users", "Notification")
        now = timezone.now()
        for seq in (1, 2, 3):
            row = notices.objects.create(user_id=owner.pk, type="system", title=str(seq), display_at=now, user_seq=seq)
            notices.objects.filter(pk=row.pk).update(created_at=now - timedelta(hours=seq))
        policy = old.get_model("users", "MobileAppConfig")
        policy.objects.create(platform="ios")
        custom = policy.objects.create(platform="android", latest_version="2.0.0")
        for field in ("latest_version", "min_supported_version"):
            custom.min_supported_version = custom.latest_version = "1.0.0"
            setattr(custom, field, "2.0.0")
            custom.save()
            current = migrate()
            configs = current.get_model("users", "MobileAppConfig")
            check_versions(configs, "0.0.0", custom)
            rows = current.get_model("users", "Notification").objects.order_by("user_seq")
            assert list(rows.values_list("title", flat=True)) == ["3", "2", "1"]
            assert all(row.display_at == row.created_at for row in rows)
            state = current.get_model("users", "UserInboxState").objects.get(user_id=owner.pk)
            assert state.last_seq == 3 and state.last_display_at == now - timedelta(hours=1)
            assert state.read_through_seq == 0
            migrate("events", "0023")
            restored = migrate("users", "0003")
            check_versions(restored.get_model("users", "MobileAppConfig"), "1.0.0", custom)
    finally:
        migrate()


def check_versions(model, default, custom):
    """Only the exact default pair changes in either direction."""
    ios = model.objects.get(platform="ios")
    android = model.objects.get(platform="android")
    assert ios.min_supported_version == ios.latest_version == default
    assert android.min_supported_version == custom.min_supported_version
    assert android.latest_version == custom.latest_version
