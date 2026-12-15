from events.management.media_backfill import MediaBackfill


class Command(MediaBackfill):
    help = "Queue historical posters for protected WebP and JPEG generation."
    poster = True
