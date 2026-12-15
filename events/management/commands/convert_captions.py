"""Convert historical SRT files in restartable, individually fenced transactions."""

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from events.models import VideoAsset
from events.services.eligibility import change_asset
from users.errors import MobileError


class Command(BaseCommand):
    """Refuse a successful cutover signal if even one attachment could not be converted."""

    help = "Convert existing SubRip attachments to protected WebVTT and retain their originals."

    def handle(self, *args, **options):
        converted = failed = 0
        rows = VideoAsset.objects.filter(captions_file__iendswith=".srt").order_by("pk")
        for asset in rows.iterator(chunk_size=100):
            name = asset.captions_file.name
            try:
                result = change_asset(
                    asset.pk, expected={"captions_file": name, "media_version": asset.media_version}, captions_file=name
                )
                if result:
                    converted += 1
                    continue
            except (ValidationError, OSError, MobileError):
                pass
            self.stderr.write(f"Conversion failed or asset changed: {asset.pk}")
            failed += 1
        self.stdout.write(f"Converted {converted} captions")
        if failed:
            raise CommandError(f"{failed} conversions failed. Resolve the affected assets before cutover.")
