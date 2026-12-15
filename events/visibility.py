from types import SimpleNamespace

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


def can_access_catalog(user, *, client, request=None):
    """Check whether the principal can see published catalog items in this environment."""
    if not user.is_active:
        return False
    if settings.REVIEW_ENVIRONMENT:
        deadline = reviewer_deadline(user, request=request)
        if client != "mobile" or not deadline or deadline <= timezone.now():
            return False
    return True


def scoped_events(user, *, client, request=None):
    """Restrict publication and environment before applying media predicates."""
    if not can_access_catalog(user, client=client, request=request):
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


def visible_events_for(user, *, client, request=None):
    """Apply the shared eligibility check before filtering and pagination."""
    return playable_events(scoped_events(user, client=client, request=request), client)


def playable_events(events, client: str):
    """Apply the same asset requirements to scoped reads and staff push batches."""
    videos = playable_assets(client)
    return events.filter(Exists(videos.filter(event=OuterRef("pk"))))


def cards(queryset, client):
    """Prefetch the same sources admitted by the visibility check."""
    return queryset.with_card_data(videos=Prefetch("videos", queryset=playable_assets(client)))


def _resolve_claim(slug, *, select_event=False):
    """Look up one slug claim and fail closed on collisions or unowned names."""
    claims = EventSlugAlias.objects.select_related("event") if select_event else EventSlugAlias.objects
    claim = claims.filter(pk=slug).first()
    if claim and claim.kind == "ambiguous":
        raise MobileError("ambiguous_slug", 409)
    if not claim or not claim.event_id or claim.kind not in ("alias", "canonical"):
        raise MobileError("not_found", 404)
    return claim


def resolve_event_by_slug(slug, user, *, client, processing=False, request=None):
    """Interpret a single claim without guessing the owner of a historical collision."""
    claim = _resolve_claim(slug)
    allowed = scoped_events if processing else visible_events_for
    queryset = allowed(user, client=client, request=request)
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


def resolve_mobile_event(request, slug):
    """Resolve a published mobile event and its playable videos without unused card relations."""
    claim = _resolve_claim(slug)
    videos = playable_assets("mobile").filter(event__status=Event.EventStatus.PUBLISHED)
    event = (
        scoped_events(request.user, client="mobile", request=request)
        .prefetch_related(Prefetch("videos", queryset=videos))
        .filter(pk=claim.event_id)
        .first()
    )
    if not event:
        raise MobileError("not_found", 404)
    return event


def playable_asset_for(user, event, *, client, request=None):
    """Select the first usable file under the current environment policy."""
    if not can_access_catalog(user, client=client, request=request):
        return None
    if event.status != Event.EventStatus.PUBLISHED or event.review_only != settings.REVIEW_ENVIRONMENT:
        return None
    return playable_assets(client).filter(event_id=event.pk).first()


def _resolve_playable_asset(slug, user, *, client, request=None):
    """Resolve slug, visibility and playable source in two queries."""
    claim = _resolve_claim(slug, select_event=True)
    event = claim.event
    if (
        not can_access_catalog(user, client=client, request=request)
        or event.status != Event.EventStatus.PUBLISHED
        or event.review_only != settings.REVIEW_ENVIRONMENT
    ):
        raise MobileError("not_found", 404)
    asset = playable_assets(client).filter(event_id=event.pk).first()
    if not asset:
        raise MobileError("not_found", 404)
    asset.event = event
    return event, asset


def resolve_asset(request, slug):
    """Require both a visible event and a playable source."""
    _, asset = _resolve_playable_asset(slug, request.user, client=client_for(request), request=request)
    return asset


def taxonomy(model, request):
    """Derive browsable filters from visible events only."""

    events = visible_events_for(request.user, client=client_for(request), request=request)
    return (
        model.objects.filter(events__in=events)
        .only("id", "name")
        .annotate(latest_event=Max("events__event_time"))
        .order_by("-latest_event", "pk")
    )


def authorize_grant(grant, slug):
    """Recheck the principal, family and current content epochs for each request."""

    scope = SimpleNamespace()
    family = None
    try:
        if grant["client"] == "mobile" and grant["purpose"] != "thumb":
            family = DeviceSession.objects.select_related("device", "user", "user__profile").get(
                pk=grant["session"], user_id=grant["uid"], user__is_active=True
            )
            user = family.user
            error = family_error(family, timezone.now(), request=scope)
            if error:
                raise MobileError(error)
        elif grant["session"] is not None or grant["purpose"] not in ("thumb", "caption"):
            raise MobileError("token_invalid")
        else:
            user = User.objects.select_related("profile").get(pk=grant["uid"], is_active=True)
    except (User.DoesNotExist, DeviceSession.DoesNotExist) as exc:
        raise MobileError("token_invalid") from exc
    event, asset = _resolve_playable_asset(slug, user, client=grant["client"], request=scope)
    if (
        event.pk != grant["event"]
        or event.visibility_version != grant["visibility"]
        or asset.pk != grant["asset"]
        or str(asset.association_id) != grant["association"]
        or asset.media_version != grant["media"]
    ):
        raise MobileError("media_changed", 403)
    asset.grant_family = family
    return user, asset
