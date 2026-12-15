import json

from django.core.management.base import BaseCommand

from events.media import audit
from events.models import VideoAsset


class Command(BaseCommand):
    help = "Inspect every READY asset through the last frame and record eligibility."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        for asset in VideoAsset.objects.filter(status="READY").order_by("pk").iterator():
            passed, details = audit(asset, dry_run=options["dry_run"])
            self.stdout.write(json.dumps(dict(asset=asset.pk, passed=passed, **details)))
