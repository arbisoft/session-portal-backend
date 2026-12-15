from time import sleep

from django.core.management.base import BaseCommand, CommandError

from events.models import VideoAsset
from events.tasks import normalise_asset


class Command(BaseCommand):
    help = "Enqueue uncertified assets on the dedicated media worker in small batches."

    def add_arguments(self, parser):
        parser.add_argument("--batch", type=int, default=3)
        parser.add_argument("--sleep", type=int, default=120)

    def handle(self, *args, **options):
        if options["batch"] < 1 or options["sleep"] < 0:
            raise CommandError("Invalid batch or delay")
        rows = VideoAsset.objects.filter(status="READY", playable_on_mobile=False).order_by("pk")
        for index, pk in enumerate(rows.values_list("pk", flat=True).iterator()):
            if index and index % options["batch"] == 0:
                sleep(options["sleep"])
            normalise_asset.apply_async(args=[pk], queue="media")
