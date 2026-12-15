from django.core.management.base import BaseCommand, CommandError

from events.models import Event
from events.slugs import rename_event
from users.errors import MobileError


class Command(BaseCommand):
    help = "Change an event title and canonical slug, retaining the previous URL as an alias."

    def add_arguments(self, parser):
        parser.add_argument("event_id", type=int)
        parser.add_argument("title")

    def handle(self, event_id: int, title: str, **options) -> None:
        title = title.strip()
        if not title or len(title) > Event._meta.get_field("title").max_length:
            raise CommandError("Supply a non-empty title of at most 255 characters")
        try:
            event = rename_event(event_id, title)
        except Event.DoesNotExist as exc:
            raise CommandError("Unknown event") from exc
        except MobileError as exc:
            raise CommandError("Event renaming is temporarily unavailable") from exc
        self.stdout.write(f"Event {event.pk} now uses {event.slug}")
