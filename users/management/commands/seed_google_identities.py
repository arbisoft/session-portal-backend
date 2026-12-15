import csv

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from users.errors import MobileError
from users.identity import resolve_google
from users.models import User


class Command(BaseCommand):
    help = "Reconcile verified provider history CSV (user_id,email,sub,verified). Audit quarantined IDs manually."

    def add_arguments(self, parser):
        parser.add_argument("csv_file")

    def handle(self, csv_file, **options):
        if settings.REVIEW_ENVIRONMENT:
            raise CommandError("Staff imports disabled")
        with open(csv_file, encoding="utf-8") as source:
            for record in csv.DictReader(source):
                uid = int(record["user_id"])
                try:
                    if record["verified"] != "true" or uid <= 0:
                        raise ValueError
                    resolve_google(record, seed_user_id=uid)
                    self.stdout.write(f"Linked user {uid}")
                except (ValueError, MobileError, User.DoesNotExist):
                    self.stderr.write(f"Quarantined user {uid}")
