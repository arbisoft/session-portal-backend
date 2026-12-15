from events.management.media_backfill import MediaBackfill


class Command(MediaBackfill):
    help = "Queue certified sources for progressive MP4 generation."
