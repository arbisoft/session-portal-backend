from time import sleep

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from events.models import VideoAsset
from events.services.eligibility import request_media_work


class MediaBackfill(BaseCommand):
    """Mark each asset for durable delivery in its own transaction, newest first."""

    poster = False

    def add_arguments(self, parser):
        parser.add_argument("--batch", type=int, default=5)
        parser.add_argument("--sleep", type=int, default=60)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        if options["batch"] < 1 or options["sleep"] < 0:
            raise CommandError("Invalid batch or delay")
        rows = VideoAsset.objects.filter(status="READY")
        if self.poster:
            rows = rows.exclude(thumbnail="").exclude(thumbnail=None)
        else:
            rows = rows.filter(playable_on_mobile=True).exclude(video_file="").exclude(video_file=None)
        if options["dry_run"]:
            self.stdout.write(f"Eligible assets: {rows.count()}")
            return
        for index, pk in enumerate(rows.order_by("-created", "-pk").values_list("pk", flat=True).iterator()):
            if index and index % options["batch"] == 0:
                sleep(options["sleep"])
            with transaction.atomic():
                asset = rows.select_for_update().filter(pk=pk).first()
                if asset:
                    request_media_work(asset, rendition=not self.poster, poster=self.poster)
