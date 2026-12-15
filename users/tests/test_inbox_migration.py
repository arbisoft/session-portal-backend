import os
from datetime import timedelta

import pytest

from django.utils import timezone

from events.tests.test_migration_roundtrip import migrate


@pytest.mark.skipif(os.getenv("TEST_USE_MIGRATIONS") != "1", reason="Requires the real migration chain")
@pytest.mark.django_db(transaction=True)
def test_populated_inbox_roundtrip():
    """Backfill existing rows by creation time and ID before handing out the next sequence."""
    old = migrate("users", "0003")
    try:
        owner = old.get_model("auth", "User").objects.create(username="inbox-migration")
        notices = old.get_model("users", "Notification")
        now = timezone.now()
        for seq in (1, 2, 3):
            row = notices.objects.create(user_id=owner.pk, type="system", title=str(seq), display_at=now, user_seq=seq)
            notices.objects.filter(pk=row.pk).update(created_at=now - timedelta(hours=seq))
        for _ in range(2):
            current = migrate()
            rows = current.get_model("users", "Notification").objects.order_by("user_seq")
            assert list(rows.values_list("title", flat=True)) == ["3", "2", "1"]
            assert all(row.display_at == row.created_at for row in rows)
            state = current.get_model("users", "UserInboxState").objects.get(user_id=owner.pk)
            assert state.last_seq == 3 and state.last_display_at == now - timedelta(hours=1)
            assert state.read_through_seq == 0
            migrate("users", "0003")
    finally:
        migrate()
