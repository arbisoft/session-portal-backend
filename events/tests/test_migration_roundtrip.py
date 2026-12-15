"""Exercise the historical PostgreSQL schema in the migration-enabled CI step."""

import os

import pytest

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone


def migrate(*targets):
    """Read models at the actual migration heads after each operation."""
    call_command("migrate", *targets, interactive=False, verbosity=0)
    executor = MigrationExecutor(connection)
    return executor.loader.project_state(list(executor.loader.applied_migrations)).apps


@pytest.mark.skipif(os.getenv("TEST_USE_MIGRATIONS") != "1", reason="Requires the real migration chain")
@pytest.mark.django_db(transaction=True)
def test_historical_slug_roundtrip():
    """A populated database at the latest migration can roll back past the claims table and migrate again."""
    old = migrate("events", "0017")
    try:
        owner = old.get_model("auth", "User").objects.create(username="fixture")
        for index, slug in enumerate(["existing", "results", None, "", "duplicate", "duplicate"]):
            event = old.get_model("events", "Event").objects.create(
                title=f"Session {index}", creator_id=owner.pk, slug=slug, event_time=timezone.now(), status="PUBLISHED"
            )
            old.get_model("events", "VideoAsset").objects.create(
                event_id=event.pk, title=event.title, video_file=f"{index}.mp4", status="READY"
            )
        current = migrate()
        claims = current.get_model("events", "EventSlugAlias")
        assert claims.objects.get(pk="duplicate").kind == "ambiguous"
        assert claims.objects.get(pk="results").kind == "reserved"
        canonical = dict(claims.objects.filter(kind="canonical").values_list("event_id", "slug"))
        assert len(canonical) == 6 and "existing" in canonical.values()
        restored = migrate("events", "0017")
        assert dict(restored.get_model("events", "Event").objects.values_list("pk", "slug")) == canonical
        assert restored.get_model("events", "VideoAsset").objects.count() == 6
    finally:
        current = migrate()
    claims = current.get_model("events", "EventSlugAlias")
    assert dict(claims.objects.filter(kind="canonical").values_list("event_id", "slug")) == canonical
    assert current.get_model("events", "Event").objects.filter(publication_suppressed=True).count() == 6
    assets = current.get_model("events", "VideoAsset")
    assert assets.objects.values("association_id").distinct().count() == 6
