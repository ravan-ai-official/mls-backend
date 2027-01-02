"""The sold-data access record as CSV, for a TRREB / PropTx audit.

    python manage.py export_vow_access --days 180 > access.csv
    python manage.py export_vow_access --busiest      # people who open the most pages
"""

import csv
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db.models import Count, Max
from django.utils import timezone

from accounts.models import VowAccessLog


class Command(BaseCommand):
    help = "Write who was given sold data, and when they accepted the Terms of Use, as CSV."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=180)
        parser.add_argument("--email", default="", help="Only this person.")
        parser.add_argument("--busiest", action="store_true", help="Pages opened per person, most first.")

    def handle(self, *args, **options):
        rows = VowAccessLog.objects.filter(at__gte=timezone.now() - timedelta(days=options["days"]))
        if options["email"]:
            rows = rows.filter(email__iexact=options["email"])
        out = csv.writer(self.stdout)
        if options["busiest"]:
            out.writerow(["email", "pages", "last"])
            people = rows.filter(action="view").order_by().values("email").annotate(pages=Count("id"), last=Max("at"))
            out.writerows((p["email"], p["pages"], p["last"].isoformat()) for p in people.order_by("-pages")[:100])
            return
        fields = ("at", "email", "name", "action", "listing_key", "detail", "ip", "user_agent")
        out.writerow(fields)
        for row in rows.order_by("at").values_list(*fields).iterator(chunk_size=2000):
            out.writerow((row[0].isoformat(), *row[1:]))
