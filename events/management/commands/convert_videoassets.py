import logging
from pathlib import Path

from django.core.management.base import BaseCommand

from events.media import TranscodeError, ingest_source, inspect_or_fail
from events.models import VideoAsset

logger = logging.getLogger("asp_api")


class Command(BaseCommand):
    """
    Convert videos stored before uploads were converted, so every asset is a browser-playable MP4.

    Run one instance at a time: the free output name is picked before a conversion that can take hours and is not
    reserved, so two overlapping runs could choose the same name.
    """

    help = (
        "Convert stored videos that are not H.264/AAC MP4 files (AVI, WebM, ProRes, HEVC...) into ones that play"
    )

    def add_arguments(self, parser):
        parser.add_argument("asset_ids", nargs="*", type=int, help="Only these video asset IDs (default: all)")
        parser.add_argument(
            "--dry-run", action="store_true", help="List what would be converted without changing anything"
        )

    def handle(self, *args, **options):
        queryset = VideoAsset.objects.exclude(video_file="").exclude(video_file__isnull=True).order_by("pk")
        if options["asset_ids"]:
            queryset = queryset.filter(pk__in=options["asset_ids"])

        converted = skipped = failed = 0
        for asset in queryset:
            source = Path(asset.video_file.path)
            if not source.exists():
                self.stdout.write(self.style.WARNING(f"#{asset.pk} {asset.title}: file is missing, skipped"))
                failed += 1
            elif inspect_or_fail(source)["compatible"]:
                if options["dry_run"] or asset.playable_on_mobile or self._convert(asset, source):
                    skipped += 1
                else:
                    failed += 1
            elif options["dry_run"]:
                self.stdout.write(f"#{asset.pk} {asset.title}: would convert {source.name}")
                converted += 1
            elif self._convert(asset, source):
                converted += 1
            else:
                failed += 1

        verb = "would be converted" if options["dry_run"] else "converted"
        self.stdout.write(f"{converted} {verb}, {skipped} already playable, {failed} failed")

    def _convert(self, asset, source: Path) -> bool:
        try:
            updated = ingest_source(asset, source, backfill=True)
        except (TranscodeError, OSError) as error:
            logger.error("Conversion failed asset=%s", asset.pk)
            self.stdout.write(self.style.ERROR(f"#{asset.pk}: {error}"))
            return False
        action = "converted" if updated.video_file.name != asset.video_file.name else "certified"
        self.stdout.write(self.style.SUCCESS(f"#{asset.pk}: {action}"))
        return True
