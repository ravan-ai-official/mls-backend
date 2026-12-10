"""
Backfill empty Rooms tables from AMPRE PropertyRooms.

Examples:
  python manage.py refresh_rooms_from_ampre --listing-id W14235618
  python manage.py refresh_rooms_from_ampre --missing --limit 500
  python manage.py refresh_rooms_from_ampre --missing --limit 0 --sleep 0.2
"""
from __future__ import annotations

import time

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Q

from mls.models import Property
from mls.services.ampre_client import AmpreClientError
from mls.services.ampre_media import is_trreb_property
from mls.services.ampre_rooms import refresh_property_rooms_from_ampre


class Command(BaseCommand):
    help = (
        "Backfill Room rows from AMPRE PropertyRooms for TRREB listings "
        "that have an empty Rooms table. Use --limit 0 for all matches."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--listing-id",
            action="append",
            dest="listing_ids",
            default=[],
            help="MLS number (listing_id), repeatable.",
        )
        parser.add_argument(
            "--listing-key",
            action="append",
            dest="listing_keys",
            default=[],
            help="Internal listing_key, repeatable.",
        )
        parser.add_argument(
            "--missing",
            action="store_true",
            help="Scan TRREB listings with zero Room rows.",
        )
        parser.add_argument(
            "--include-inactive",
            action="store_true",
            help="Also include Closed/Sold/Expired when using --missing.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=200,
            help="Max listings to process (0 = no cap / all). Default 200.",
        )
        parser.add_argument(
            "--sleep",
            type=float,
            default=0.15,
            help="Seconds to pause between AMPRE calls (default 0.15). Use 0 only off-peak.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Replace rooms even when the listing already has Room rows.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count matches without writing.",
        )

    def handle(self, *args, **options):
        listing_ids = options["listing_ids"]
        listing_keys = options["listing_keys"]
        missing = bool(options["missing"])
        if not listing_ids and not listing_keys and not missing:
            raise CommandError("Pass --listing-id / --listing-key and/or --missing.")

        dry_run = bool(options["dry_run"])
        force = bool(options["force"])
        sleep_s = max(0.0, float(options["sleep"] or 0))
        limit = int(options["limit"] or 0)

        updated = skipped = errors = processed = 0

        def process(prop: Property) -> bool:
            """Returns False when the caller should stop (limit reached)."""
            nonlocal updated, skipped, errors, processed
            if limit > 0 and processed >= limit:
                return False
            if not is_trreb_property(prop):
                skipped += 1
                return True
            processed += 1
            label = prop.listing_id or prop.listing_key or prop.pk
            if dry_run:
                updated += 1
                if processed == 1 or processed % 100 == 0:
                    self.stdout.write(f"[{processed}] DRY-RUN {label}")
                return True
            try:
                written = refresh_property_rooms_from_ampre(
                    prop, only_if_empty=not force
                )
            except AmpreClientError as exc:
                errors += 1
                self.stdout.write(self.style.ERROR(f"[{processed}] {label}: {exc}"))
                if sleep_s:
                    time.sleep(sleep_s)
                return True
            if written:
                updated += 1
                if processed == 1 or processed % 50 == 0:
                    self.stdout.write(
                        self.style.SUCCESS(f"[{processed}] {label}: wrote {written} room(s)")
                    )
            else:
                skipped += 1
            if sleep_s:
                time.sleep(sleep_s)
            return True

        # Explicit listing ids / keys first.
        if listing_ids or listing_keys:
            clauses = Q()
            if listing_ids:
                clauses |= Q(listing_id__in=listing_ids)
            if listing_keys:
                clauses |= Q(listing_key__in=listing_keys)
            for prop in Property.objects.filter(clauses).iterator(chunk_size=200):
                if not process(prop):
                    break

        if missing:
            statuses = ["Active"]
            if options["include_inactive"]:
                statuses += [
                    "Closed",
                    "Sold",
                    "Expired",
                    "Canceled",
                    "Cancelled",
                    "Withdrawn",
                ]
            qs = (
                Property.objects.filter(standard_status__in=statuses)
                .annotate(room_n=Count("rooms"))
                .filter(room_n=0)
                .order_by("id")
            )
            self.stdout.write(
                f"AMPRE rooms backfill starting "
                f"(missing rooms, statuses={statuses}, limit={'all' if limit <= 0 else limit}, "
                f"sleep={sleep_s}, dry_run={dry_run}, force={force})"
            )
            for prop in qs.iterator(chunk_size=500):
                if not process(prop):
                    break

        if processed == 0 and updated == 0 and skipped == 0 and errors == 0:
            self.stdout.write(self.style.WARNING("No listings matched."))
            return

        self.stdout.write(
            self.style.SUCCESS(
                f"Done. processed={processed} updated={updated} "
                f"skipped={skipped} errors={errors}"
            )
        )
