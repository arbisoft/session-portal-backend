import secrets
import uuid
from collections import Counter

from django.db import migrations
from django.utils.text import slugify


def populate(apps, schema_editor):
    event = apps.get_model("events", "Event")
    asset = apps.get_model("events", "VideoAsset")
    claim = apps.get_model("events", "EventSlugAlias")
    reserved = {
        "results",
        "all",
        "tags",
        "playlists",
        "recommendations",
        "videoasset",
        "search",
        "new",
        "edit",
        "upload",
    }
    event.objects.update(publication_suppressed=True)
    for pk in asset.objects.values_list("pk", flat=True).iterator():
        asset.objects.filter(pk=pk).update(association_id=uuid.uuid4())
    rows = list(event.objects.select_for_update().order_by("pk").values_list("pk", "title", "slug"))
    counts = Counter(slug for _, _, slug in rows if slug and slug not in reserved)
    for slug in reserved:
        claim.objects.create(slug=slug, kind="reserved")
    for slug, count in counts.items():
        claim.objects.create(slug=slug, kind="alias" if count == 1 else "ambiguous")
    taken = reserved.union(counts)
    for pk, title, slug in rows:
        if counts[slug] == 1:
            claim.objects.filter(pk=slug).update(kind="canonical", event_id=pk)
        else:
            base = slugify(title)[:235].rstrip("-") or "session"
            candidates = [base, f"{base}-{pk}", *[f"{base}-{secrets.token_hex(8)}" for _ in range(4)]]
            name = next(candidate for candidate in candidates if candidate not in taken)
            taken.add(name)
            claim.objects.create(slug=name, kind="canonical", event_id=pk)
            event.objects.filter(pk=pk).update(slug=name)
    actual = list(event.objects.values_list("pk", "slug"))
    if len(set(slug for _, slug in actual if slug)) != len(rows) or sorted(actual) != sorted(
        claim.objects.filter(kind="canonical").values_list("event_id", "slug")
    ):
        raise RuntimeError("Invalid canonical slug inventory")


class Migration(migrations.Migration):
    dependencies = [("events", "0018_mobile_foundations")]
    operations = [migrations.RunPython(populate, reverse_code=migrations.RunPython.noop)]
