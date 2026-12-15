from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from users.models import PushDelivery


def quiet_end(preferences, zone, now):
    """Resolve a wall-clock interval to UTC, using the last occurrence of an ambiguous end."""
    start, end = preferences.quiet_start, preferences.quiet_end
    if not start or not end or start == end:
        return now
    try:
        location = ZoneInfo(zone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        location = UTC
    local = now.astimezone(location)
    day = local.date()
    if start > end and local.time() >= start:
        day += timedelta(days=1)
    stop = datetime.combine(day, end)
    begin = datetime.combine(day - timedelta(days=int(start > end)), start)
    earliest = begin.replace(tzinfo=location, fold=0).astimezone(UTC)
    if now < earliest:
        return now
    while True:
        ends = [stop.replace(tzinfo=location, fold=fold).astimezone(UTC) for fold in (0, 1)]
        valid = [value for value in ends if value.astimezone(location).replace(tzinfo=None) == stop]
        if valid:
            return max(now, *valid)
        stop += timedelta(minutes=1)


def reschedule(preferences, now, **scope):
    """Move outstanding quiet holds without disturbing provider retry deadlines."""
    rows = (
        PushDelivery.objects.select_for_update(of=("self",))
        .filter(state=PushDelivery.State.PENDING, **scope)
        .select_related("device")
        .order_by("pk")
    )
    changed = list(rows)
    for row in changed:
        row.deliver_after = quiet_end(preferences, row.device.timezone, now)
    PushDelivery.objects.bulk_update(changed, ["deliver_after"])
