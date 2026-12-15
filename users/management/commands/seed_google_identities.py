import csv

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from users.errors import MobileError
from users.identity import resolve_google
from users.models import GoogleLinkReview, User


class Command(BaseCommand):
    help = "Import provider history CSV (user_id,email,sub,verified) and retain rejected links for review."

    def add_arguments(self, parser):
        parser.add_argument("csv_file")

    def handle(self, csv_file, **options):
        if settings.REVIEW_ENVIRONMENT:
            raise CommandError("Staff imports disabled")
        with open(csv_file, encoding="utf-8") as source:
            for record in csv.DictReader(source):
                uid = int(record["user_id"])
                if not User.objects.filter(pk=uid).exists():
                    raise CommandError(f"Unknown user {uid}")
                try:
                    if record["verified"] != "true":
                        raise MobileError("unverified", 400)
                    resolve_google(record, seed_user_id=uid)
                    self.stdout.write(f"Linked user {uid}")
                except MobileError as error:
                    GoogleLinkReview.objects.get_or_create(
                        user_id=uid, email=record["email"].strip().lower(), sub=record["sub"],
                        defaults={"cause": error.get_codes()},
                    )
                    self.stderr.write(f"Quarantined user {uid}")
