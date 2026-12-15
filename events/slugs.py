import logging
import secrets

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils.text import slugify

from users.errors import MobileError

RESERVED_EVENT_SLUGS = frozenset(
    {"results", "all", "tags", "playlists", "recommendations", "videoasset", "search", "new", "edit", "upload"}
)


def writable():
    if settings.EVENT_WRITES_FROZEN:
        raise MobileError("maintenance", 503, retry_after=60)


def claim_event_slug(title, existing_pk=None):
    from events.models import EventSlugAlias

    writable()
    base = slugify(title)[:235].rstrip("-") or "session"
    suffix = str(existing_pk) if existing_pk is not None else secrets.token_hex(8)
    for candidate in [base, f"{base}-{suffix}", *[f"{base}-{secrets.token_hex(8)}" for _ in range(4)]]:
        if candidate in RESERVED_EVENT_SLUGS:
            continue
        try:
            with transaction.atomic():
                return EventSlugAlias.objects.create(slug=candidate, kind="canonical")
        except IntegrityError as exc:
            cause = exc.__cause__
            if getattr(cause, "sqlstate", getattr(cause, "pgcode", None)) != "23505":
                raise
    logging.getLogger("asp_api").error("Event slug allocation exhausted")
    raise MobileError("maintenance", 503, retry_after=60)


@transaction.atomic
def rename_event(event_id, title):
    from events.models import Event, EventSlugAlias

    event = Event.objects.select_for_update().get(pk=event_id)
    claim = claim_event_slug(title, event.pk)
    EventSlugAlias.objects.filter(event=event, kind="canonical").update(kind="alias")
    event.title = title
    event.slug = claim.slug
    from django.db.models import Model

    Model.save(event, update_fields=["title", "slug", "modified"])
    claim.event = event
    claim.save(update_fields=["event"])
    return event
