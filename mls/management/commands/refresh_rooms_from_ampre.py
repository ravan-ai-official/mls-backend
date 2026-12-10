"""
Backfill empty Rooms tables from AMPRE PropertyRooms.

Examples:
  python manage.py refresh_rooms_from_ampre --listing-id W14235618
  python manage.py refresh_rooms_from_ampre --missing --limit 500
  python manage.py refresh_rooms_from_ampre --missing --limit 0
"""
from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Q

from mls.models import Property
from mls.services.ampre_client import AmpreClientError
from mls.services.ampre_media import is_trreb_property
from mls.services.ampre_rooms import refresh_property_rooms_from_ampre


class Command(BaseCommand):
    help = (
        "Backfill Room rows from AMPRE PropertyRooms for TRREB listings "
        "that have washroom summary data but an empty Rooms table."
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
            help="Scan Active TRREB listings with zero Room rows.",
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
            help="Max listings to process (0 = no cap). Default 200.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Replace rooms even when the listing already has Room rows.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List matches without writing.",
        )

    def handle(self, *args, **options):
        listing_ids = options["listing_ids"]
        listing_keys = options["listing_keys"]
        missing = bool(options["missing"])
        if not listing_ids and not listing_keys and not missing:
            raise CommandError("Pass --listing-id / --listing-key and/or --missing.")

        props: list[Property] = []
        if listing_ids or listing_keys:
            qs = Property.objects.all()
            clauses = Q()
            if listing_ids:
                clauses |= Q(listing_id__in=listing_ids)
            if listing_keys:
                clauses |= Q(listing_key__in=listing_keys)
            props.extend(qs.filter(clauses))

        if missing:
            statuses = ["Active"]
            if options["include_inactive"]:
                statuses += ["Closed", "Sold", "Expired", "Canceled", "Cancelled", "Withdrawn"]
            qs = (
                Property.objects.filter(standard_status__in=statuses)
                .annotate(room_n=Count("rooms"))
                .filter(room_n=0)
                .order_by("id")
            )
            for prop in qs.iterator(chunk_size=500):
                if is_trreb_property(prop):
                    props.append(prop)

        # De-dupe while preserving order.
        seen: set[int] = set()
        unique: list[Property] = []
        for prop in props:
            if prop.pk in seen:
                continue
            seen.add(prop.pk)
            unique.append(prop)

        limit = int(options["limit"] or 0)
        if limit > 0:
            unique = unique[:limit]

        if not unique:
            self.stdout.write(self.style.WARNING("No listings matched."))
            return

        dry_run = bool(options["dry_run"])
        force = bool(options["force"])
        updated = skipped = errors = 0
        self.stdout.write(
            f"AMPRE rooms backfill: {len(unique)} listing(s) "
            f"(dry_run={dry_run}, force={force})"
        )

        for index, prop in enumerate(unique, start=1):
            label = (prop.listing_id or prop.listing_key or prop.pk)
            if not is_trreb_property(prop):
                skipped += 1
                continue
            if dry_run:
                self.stdout.write(f"[{index}/{len(unique)}] DRY-RUN {label}")
                updated += 1
                continue
            try:
                written = refresh_property_rooms_from_ampre(
                    prop, only_if_empty=not force
                )
            except AmpreClientError as exc:
                errors += 1
                self.stdout.write(self.style.ERROR(f"[{index}/{len(unique)}] {label}: {exc}"))
                continue
            if written:
                updated += 1
                if index == 1 or index % 25 == 0 or index == len(unique):
                    self.stdout.write(
                        self.style.SUCCESS(
                            f"[{index}/{len(unique)}] {label}: wrote {written} room(s)"
                        )
                    )
            else:
                skipped += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Done. updated={updated} skipped={skipped} errors={errors}"
            )
        )
