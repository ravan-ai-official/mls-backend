"""
Backfill TRREB-only facts (kitchens, garage, washrooms, rental items,
possession, brokerage, ...) from AMPRE onto existing active rows.

New and changed listings are enriched by the hourly DDF sync. This command
is the one-off catch-up for rows written before that existed, and can be
re-run safely: AMPRE only fills empty fields or the TRREB-preferred ones,
and never changes a row's status, price or timestamps.

    python manage.py enrich_listings_from_ampre            # rows missing data
    python manage.py enrich_listings_from_ampre --sold     # sold homes missing data
    python manage.py enrich_listings_from_ampre --all      # every active row
    python manage.py enrich_listings_from_ampre --limit 500
"""
from __future__ import annotations

import re

from django.core.management.base import BaseCommand
from django.db.models import Q

from mls.models import Property
from mls.services.listing_merge import enrich_from_ampre

# TRREB MLS numbers: one letter + digits (W14235618, C12345678, N...).
TRREB_MLS = re.compile(r"^[A-Z]\d{6,9}$")


class Command(BaseCommand):
    help = "Fill TRREB-only facts (size, kitchens, washrooms, ...) on active or sold rows from AMPRE."

    def add_arguments(self, parser):
        parser.add_argument("--all", action="store_true", help="Every active row, not only gaps.")
        parser.add_argument(
            "--sold", action="store_true",
            help="Sold homes instead of active ones (their size and details shown on sold cards).",
        )
        parser.add_argument("--limit", type=int, default=0)
        parser.add_argument("--chunk", type=int, default=500)

    def handle(self, *args, **options):
        status = (
            Q(standard_status__iexact="Closed") | Q(standard_status__iexact="Sold")
            if options["sold"]
            else Q(standard_status__iexact="Active")
        )
        qs = Property.objects.filter(status).exclude(
            Q(listing_id__isnull=True) | Q(listing_id="")
        )
        if not options["all"]:
            qs = qs.filter(
                # No size at all: TRREB sends it to AMPRE only (LivingAreaRange).
                Q(living_area__isnull=True, living_area_minimum__isnull=True, building_area_total__isnull=True)
                | Q(kitchens__isnull=True)
                | Q(washrooms_json__isnull=True)
                | Q(washrooms_json=[])
                | Q(list_office_name__isnull=True)
                | Q(list_office_name="")
            )
        ids = [
            pk
            for pk, mls in qs.order_by("-modification_timestamp").values_list("id", "listing_id")
            if TRREB_MLS.match((mls or "").strip())
        ]
        if options["limit"]:
            ids = ids[: options["limit"]]
        self.stdout.write(f"Rows to enrich: {len(ids):,}")

        chunk = max(40, int(options["chunk"]))
        updated = 0
        for start in range(0, len(ids), chunk):
            props = list(Property.objects.filter(id__in=ids[start:start + chunk]))
            updated += enrich_from_ampre(props)
            self.stdout.write(
                f"  {min(start + chunk, len(ids)):,}/{len(ids):,} checked, {updated:,} updated"
            )
        self.stdout.write(self.style.SUCCESS(f"Done. Updated {updated:,} rows."))
