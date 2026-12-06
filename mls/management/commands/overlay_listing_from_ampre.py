"""
Overlay AMPRE Property fields onto local DDF listing rows.

Examples:
  python manage.py overlay_listing_from_ampre X13796598
  python manage.py overlay_listing_from_ampre --listing-id X13796598 --dry-run
  python manage.py overlay_listing_from_ampre --all-active --limit 500
  python manage.py overlay_listing_from_ampre --all-active --limit 0
  python manage.py overlay_listing_from_ampre --all-active --include-inactive --gaps-only
"""
from __future__ import annotations

import time

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from mls.models import Property
from mls.services.ampre_client import AmpreClientError
from mls.services.ampre_media import is_trreb_property
from mls.services.listing_refresh import (
    OVERLAY_GAP_FIELDS,
    listing_needs_ampre_overlay,
    refresh_listing_from_ampre,
)

GAP_PREVIEW_FIELDS = (
    "garages",
    "list_office_name",
    "kitchens",
    "original_list_price",
    "direction_faces",
    "cross_street",
    "rooms_total",
)


class Command(BaseCommand):
    help = (
        "Overlay AMPRE Property fields onto local listings "
        "(one key, or bulk --all-active backfill)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "key",
            nargs="?",
            help="MLS number (listing_id) or internal listing_key.",
        )
        parser.add_argument("--listing-id", dest="listing_id", default="")
        parser.add_argument("--listing-key", dest="listing_key", default="")
        parser.add_argument(
            "--all-active",
            action="store_true",
            help="Backfill Active TRREB listings that still have DDF gaps.",
        )
        parser.add_argument(
            "--include-inactive",
            action="store_true",
            help="With --all-active, also include sold/expired/etc.",
        )
        parser.add_argument(
            "--inactive-only",
            action="store_true",
            help="Only non-Active statuses (implies bulk mode).",
        )
        parser.add_argument(
            "--gaps-only",
            action="store_true",
            default=True,
            help="Only rows missing brokerage/garage/etc. (default for bulk).",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Overlay even when gap fields are already populated.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=500,
            help="Max listings in bulk mode (0 = no limit). Default 500.",
        )
        parser.add_argument(
            "--sleep",
            type=float,
            default=0.05,
            help="Seconds to sleep between AMPRE calls (default 0.05).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report targets / mapped fields without saving.",
        )

    def handle(self, *args, **options):
        bulk = bool(
            options.get("all_active")
            or options.get("inactive_only")
            or options.get("include_inactive")
        )
        key = (options.get("key") or "").strip()
        listing_id = (options.get("listing_id") or "").strip()
        listing_key = (options.get("listing_key") or "").strip()

        if bulk and (key or listing_id or listing_key):
            raise CommandError("Pass either a single listing key or --all-active, not both.")

        if not bulk and not (key or listing_id or listing_key):
            raise CommandError(
                "Pass an MLS# / --listing-id / --listing-key, "
                "or --all-active for bulk backfill."
            )

        if not bulk:
            prop = self._resolve_one(key, listing_id, listing_key)
            self._run_one(prop, dry_run=bool(options.get("dry_run")))
            return

        qs = self._bulk_queryset(options)
        limit = int(options.get("limit") or 0)
        if limit > 0:
            qs = qs[:limit]

        props = list(qs)
        if not props:
            self.stdout.write(self.style.WARNING("No listings matched the bulk filters."))
            return

        sleep_s = max(0.0, float(options.get("sleep") or 0))
        dry_run = bool(options.get("dry_run"))
        force = bool(options.get("force"))

        updated = skipped = missing = errors = 0
        total = len(props)
        self.stdout.write(
            f"Bulk AMPRE overlay: {total} listing(s) "
            f"(dry_run={dry_run}, force={force}, sleep={sleep_s})"
        )

        for index, prop in enumerate(props, start=1):
            label = (
                f"{(prop.listing_id or prop.listing_key or prop.pk)} "
                f"[{prop.standard_status or '?'}]"
            )
            if not is_trreb_property(prop):
                skipped += 1
                self.stdout.write(f"[{index}/{total}] skip {label}: not TRREB-style id")
                continue
            if not force and not listing_needs_ampre_overlay(prop):
                skipped += 1
                continue

            if dry_run:
                self.stdout.write(
                    f"[{index}/{total}] DRY-RUN {label} "
                    f"needs_overlay={listing_needs_ampre_overlay(prop)}"
                )
                updated += 1
                continue

            try:
                result = refresh_listing_from_ampre(prop)
            except AmpreClientError as exc:
                errors += 1
                self.stdout.write(self.style.ERROR(f"[{index}/{total}] {label}: {exc}"))
                if sleep_s:
                    time.sleep(sleep_s)
                continue

            if result is None:
                missing += 1
                self.stdout.write(
                    self.style.WARNING(f"[{index}/{total}] {label}: no AMPRE row")
                )
            else:
                updated += 1
                if index == 1 or index % 25 == 0 or index == total:
                    prop.refresh_from_db()
                    preview = {
                        field: getattr(prop, field, None) for field in GAP_PREVIEW_FIELDS
                    }
                    self.stdout.write(
                        self.style.SUCCESS(
                            f"[{index}/{total}] {label}: ok {preview}"
                        )
                    )

            if sleep_s:
                time.sleep(sleep_s)

        self.stdout.write(
            self.style.SUCCESS(
                f"Done. updated={updated} skipped={skipped} "
                f"missing_ampre={missing} errors={errors}"
            )
        )

    def _resolve_one(self, key: str, listing_id: str, listing_key: str) -> Property:
        prop = None
        if listing_id:
            prop = Property.objects.filter(listing_id__iexact=listing_id).first()
        if prop is None and listing_key:
            prop = Property.objects.filter(listing_key=listing_key).first()
        if prop is None and key:
            prop = (
                Property.objects.filter(listing_id__iexact=key).first()
                or Property.objects.filter(listing_key=key).first()
            )
        if prop is None:
            raise CommandError(
                "Listing not found. Pass MLS# (e.g. X13796598) or --listing-key."
            )
        return prop

    def _bulk_queryset(self, options):
        if options.get("inactive_only"):
            qs = Property.objects.exclude(standard_status__iexact="Active")
        elif options.get("include_inactive") and not options.get("all_active"):
            qs = Property.objects.all()
        elif options.get("include_inactive"):
            qs = Property.objects.all()
        else:
            qs = Property.objects.filter(standard_status__iexact="Active")

        # Prefer TRREB-looking MLS numbers (W/E/X + digits). Still cheap filter.
        qs = qs.filter(
            Q(listing_id__regex=r"^[A-Za-z][0-9]{5,}$")
            | Q(listing_key__regex=r"^[A-Za-z][0-9]{5,}$")
        )

        force = bool(options.get("force"))
        gaps_only = bool(options.get("gaps_only")) and not force
        if gaps_only:
            gap_q = Q()
            for field in OVERLAY_GAP_FIELDS:
                gap_q |= Q(**{f"{field}__isnull": True})
                if field in {"list_office_name", "direction_faces", "cross_street"}:
                    gap_q |= Q(**{field: ""})
            qs = qs.filter(gap_q)

        return qs.order_by("-modification_timestamp", "listing_key")

    def _run_one(self, prop: Property, *, dry_run: bool):
        self.stdout.write(
            f"Local: listing_id={prop.listing_id!r} listing_key={prop.listing_key!r} "
            f"needs_overlay={listing_needs_ampre_overlay(prop)}"
        )
        before = {field: getattr(prop, field, None) for field in GAP_PREVIEW_FIELDS}
        self.stdout.write(f"Before: {before}")

        if dry_run:
            from mls.services.ampre_client import fetch_property_page
            from mls.services.listing_refresh import (
                SELECT_FIELDS_CORE,
                SELECT_FIELDS_EXTENDED,
                map_ampre_row,
            )

            keys = []
            for raw in (prop.listing_id, prop.listing_key):
                value = (raw or "").strip()
                if value and value not in keys:
                    keys.append(value)
            clauses = []
            for item in keys:
                safe = item.replace("'", "''")
                clauses.append(f"ListingId eq '{safe}'")
                clauses.append(f"ListingKey eq '{safe}'")
            try:
                try:
                    rows = fetch_property_page(
                        filter_expression=" or ".join(clauses),
                        select_fields=SELECT_FIELDS_EXTENDED,
                        top=5,
                        max_rows=5,
                    )
                except AmpreClientError:
                    rows = fetch_property_page(
                        filter_expression=" or ".join(clauses),
                        select_fields=SELECT_FIELDS_CORE,
                        top=5,
                        max_rows=5,
                    )
            except AmpreClientError as exc:
                raise CommandError(f"AMPRE fetch failed: {exc}") from exc
            if not rows:
                raise CommandError("AMPRE returned no matching Property row.")
            mapped = map_ampre_row(rows[0])
            preview = {k: mapped.get(k) for k in before}
            self.stdout.write(self.style.WARNING(f"Dry-run AMPRE map: {preview}"))
            return

        try:
            updated = refresh_listing_from_ampre(prop)
        except AmpreClientError as exc:
            raise CommandError(f"AMPRE overlay failed: {exc}") from exc
        if updated is None:
            raise CommandError("AMPRE overlay returned no update (no row / unavailable).")

        prop.refresh_from_db()
        after = {field: getattr(prop, field, None) for field in GAP_PREVIEW_FIELDS}
        self.stdout.write(self.style.SUCCESS(f"After:  {after}"))
