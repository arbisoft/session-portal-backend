from django.db.models import Count, IntegerField, OuterRef, QuerySet, Subquery, Value
from django.db.models.functions import Coalesce

from events.models import Event

# Keys must be Event many-to-many field names.
SIMILARITY_WEIGHTS = {'playlists': 3, 'presenters': 2, 'tags': 1}
FALLBACK_EVENT_COUNT = 5


def _shared_count(event: Event, field_name: str) -> Coalesce:
    """ Correlated count of the items in ``Event.<field_name>`` that the outer event shares with ``event`` """
    field = Event._meta.get_field(field_name)
    event_column = field.m2m_field_name()
    related_column = field.m2m_reverse_field_name()
    shared = (
        field.remote_field.through.objects
        .filter(**{event_column: OuterRef('pk'), f'{related_column}__in': getattr(event, field_name).values('pk')})
        .order_by()
        .values(event_column)
        .annotate(shared=Count('pk'))
        .values('shared')
    )
    return Coalesce(Subquery(shared, output_field=IntegerField()), 0)


def get_similar_events(event: Event, eligible: QuerySet[Event]) -> QuerySet[Event]:
    """Rank eligible events by shared taxonomy, falling back to the newest five."""
    candidates = eligible.exclude(id=event.pk)
    relevance = Value(0, output_field=IntegerField())
    for field_name, weight in SIMILARITY_WEIGHTS.items():
        relevance = relevance + _shared_count(event, field_name) * weight

    similar_events = (
        candidates.annotate(relevance=relevance).filter(relevance__gt=0).order_by('-relevance', '-event_time', '-id')
    )
    if similar_events.exists():
        return similar_events
    return candidates.order_by('-event_time', '-id')[:FALLBACK_EVENT_COUNT]
