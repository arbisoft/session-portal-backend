from django.conf import settings
from django.db.models import Exists, Max, OuterRef, Prefetch
from django.utils import timezone

from events.models import Event, EventSlugAlias, VideoAsset
from users.errors import MobileError
from users.models import DeviceSession, User
from users.tokens import family_error, reviewer_deadline


def client_for(request):
    """Use the authenticated session to select the catalog policy."""
    return "mobile" if getattr(request, "family", None) else "web"


def scoped_events(user, *, client):
    """Restrict publication and environment before applying media predicates."""
    if not user.is_active:
        return Event.objects.none()
    if settings.REVIEW_ENVIRONMENT:
        deadline = reviewer_deadline(user)
        if client != "mobile" or not deadline or deadline <= timezone.now():
            return Event.objects.none()
    return published_events()


def published_events():
    """Shared catalog predicate after the caller passes the account and environment checks."""
    return Event.objects.filter(status=Event.EventStatus.PUBLISHED, review_only=settings.REVIEW_ENVIRONMENT)


def playable_assets(client):
    """Select ready files, requiring codec certification for mobile."""
    videos = VideoAsset.objects.filter(status="READY").exclude(video_file="").exclude(video_file=None)
    if client == "mobile":
        videos = videos.filter(playable_on_mobile=True)
    return videos.order_by("pk")


def visible_events_for(user, *, client):
    """Apply the shared eligibility check before filtering and pagination."""
    return playable_events(scoped_events(user, client=client), client)


def playable_events(events, client: str):
    """Apply the same asset requirements to scoped reads and staff push batches."""
    videos = playable_assets(client)
    return events.filter(Exists(videos.filter(event=OuterRef("pk"))))


def cards(queryset, client):
    """Prefetch the same sources admitted by the visibility check."""
    return queryset.with_card_data(videos=Prefetch("videos", queryset=playable_assets(client)))


def resolve_event_by_slug(slug, user, *, client, processing=False):
    """Interpret a single claim without guessing the owner of a historical collision."""
    claim = EventSlugAlias.objects.filter(pk=slug).first()
    if claim and claim.kind == "ambiguous":
        raise MobileError("ambiguous_slug", 409)
    if not claim or not claim.event_id or claim.kind not in ("alias", "canonical"):
        raise MobileError("not_found", 404)
    allowed = scoped_events if processing else visible_events_for
    queryset = allowed(user, client=client)
    if processing:
        if client == "web" and user.is_active and user.is_staff and not settings.REVIEW_ENVIRONMENT:
            queryset = queryset | Event.objects.filter(status=Event.EventStatus.DRAFT, review_only=False)
        # Drafts have metadata only, even when an uploaded asset is READY.
        videos = playable_assets(client).filter(event__status=Event.EventStatus.PUBLISHED)
        queryset = queryset.with_card_data(videos=Prefetch("videos", queryset=videos))
    event = queryset.filter(pk=claim.event_id).first()
    if not event:
        raise MobileError("not_found", 404)
    return event


def playable_asset_for(user, event, *, client):
    """Select the first usable file under the current environment policy."""
    return playable_assets(client).filter(event=event, event__in=scoped_events(user, client=client)).first()


def resolve_asset(request, slug):
    """Require both a visible event and a playable source."""
    client = client_for(request)
    event = resolve_event_by_slug(slug, request.user, client=client)
    asset = playable_asset_for(request.user, event, client=client)
    if not asset:
        raise MobileError("not_found", 404)
    asset.event = event
    return asset


def taxonomy(model, request):
    """Derive browsable filters from visible events only."""

    events = visible_events_for(request.user, client=client_for(request))
    return (
        model.objects.filter(events__in=events)
        .annotate(latest_event=Max("events__event_time"))
        .order_by("-latest_event", "pk")
    )


def authorize_grant(grant, slug):
    """Recheck the principal, family and current content epochs for each request."""

    try:
        user = User.objects.get(pk=grant["uid"], is_active=True)
        if grant["client"] == "mobile" and grant["purpose"] != "thumb":
            family = DeviceSession.objects.select_related("device", "user").get(pk=grant["session"], user=user)
            error = family_error(family, timezone.now())
            if error:
                raise MobileError(error)
        elif grant["session"] is not None or grant["purpose"] not in ("thumb", "caption"):
            raise MobileError("token_invalid")
    except (User.DoesNotExist, DeviceSession.DoesNotExist) as exc:
        raise MobileError("token_invalid") from exc
    event = resolve_event_by_slug(slug, user, client=grant["client"])
    asset = playable_asset_for(user, event, client=grant["client"])
    if not asset:
        raise MobileError("media_changed", 403)
    if (
        event.pk != grant["event"]
        or event.visibility_version != grant["visibility"]
        or asset.pk != grant["asset"]
        or str(asset.association_id) != grant["association"]
        or asset.media_version != grant["media"]
    ):
        raise MobileError("media_changed", 403)
    asset.event = event
    return user, asset
