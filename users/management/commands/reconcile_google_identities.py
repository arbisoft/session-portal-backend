from datetime import timedelta

from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from users.errors import MobileError
from users.identity import resolve_google
from users.models import GoogleLinkReview, User


class Command(BaseCommand):
    help = "List pending Google links, release one after independent verification, or check cutover readiness."

    def add_arguments(self, parser):
        actions = parser.add_mutually_exclusive_group()
        actions.add_argument("--release", type=int, metavar="REVIEW_ID")
        actions.add_argument("--check", action="store_true")
        parser.add_argument("--operator", default="")
        parser.add_argument("--reason", default="")

    def handle(self, *args, **options):
        if settings.REVIEW_ENVIRONMENT:
            raise CommandError("Staff reconciliation disabled")
        if options["check"]:
            self.check_cutover()
        elif options["release"] is not None:
            self.release(options["release"], options["operator"].strip(), options["reason"].strip())
        else:
            pending = GoogleLinkReview.objects.filter(released_at=None)
            for row in pending.order_by("pk"):
                self.stdout.write(f"Review {row.pk} user={row.user_id} {row.cause} {row.email} sub={row.sub}")

    def check_cutover(self):
        """Include tokens issued before web login began recording last_login."""
        cutoff = timezone.now() - timedelta(days=90)
        recent = OutstandingToken.objects.filter(created_at__gte=cutoff).values("user_id")
        missing = User.objects.filter(
            Q(last_login__gte=cutoff) | Q(pk__in=recent), is_active=True, google_identity__isnull=True
        )
        ids = list(missing.order_by("pk").values_list("pk", flat=True))
        if ids:
            raise CommandError(f"Active users without Google bindings: {ids}")
        self.stdout.write("All recently active users have Google bindings.")

    @transaction.atomic
    def release(self, pk, operator, reason):
        """Override seed evidence only. Never transfer a live subject or change the target email."""
        if not operator or len(operator) > 150 or not reason:
            raise CommandError("Supply --operator and --reason")
        row = GoogleLinkReview.objects.select_for_update().filter(pk=pk, released_at=None).first()
        if not row:
            raise CommandError("No pending review with that ID")
        try:
            resolve_google({"sub": row.sub, "email": row.email}, seed_user_id=row.user_id, release=True)
        except MobileError as error:
            raise CommandError(f"Cannot link user {row.user_id}: {error.get_codes()}") from error
        row.operator, row.reason, row.released_at = operator, reason, timezone.now()
        row.save(update_fields=["operator", "reason", "released_at"])
        self.stdout.write(f"Released review {pk} for user {row.user_id}")
