"""Convert historical SRT files in restartable, individually fenced transactions."""

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from events.models import VideoAsset
from events.services.captions import parse_attachment
from events.services.eligibility import change_asset
from users.errors import MobileError


class Command(BaseCommand):
    """Refuse a successful cutover signal if even one attachment could not be converted."""

    help = "Convert existing SubRip attachments to protected WebVTT and retain their originals."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Parse each source without writing files or rows.")

    def handle(self, *args, **options):
        converted = failed = 0
        rows = VideoAsset.objects.filter(captions_file__iendswith=".srt").order_by("pk")
        for asset in rows.iterator(chunk_size=100):
            name = asset.captions_file.name
            try:
                if options["dry_run"]:
                    parse_attachment(asset.captions_file)
                    self.stdout.write(f"Valid SRT: {asset.pk}")
                    continue
                result = change_asset(
                    asset.pk, expected={"captions_file": name, "media_version": asset.media_version}, captions_file=name
                )
                if result:
                    converted += 1
                    continue
                reason = "Asset changed"
            except (ValidationError, OSError, MobileError) as exc:
                reason = f"Failed ({type(exc).__name__})"
            self.stderr.write(f"{reason}: {asset.pk}")
            failed += 1
        self.stdout.write(f"Converted {converted} captions")
        if failed:
            raise CommandError(f"{failed} conversions failed. Resolve the affected assets before cutover.")
