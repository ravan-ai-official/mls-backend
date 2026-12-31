"""
Pull AMPRE listings (all statuses) into the local Property table.

CREA DDF is Active-only, so Closed / Expired / Cancelled / Withdrawn
(and TRREB Active gaps) are filled from AMPRE. Syncs every property
type except Agriculture / Farm / Industrial.

Append-only: this command NEVER deletes Property rows. It only inserts
new listings or updates existing ones.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from homepage.services.ampre import city_clause
from mls.models import ListingSyncStatus, Property
from mls.services.ampre_client import AmpreClientError, fetch_property_page
from mls.services.ampre_media import (
    is_trreb_property,
    refresh_property_media_from_ampre,
)
from mls.services.listing_events import (
    EventBuffer,
    clear_reverted_sale,
    status_update_allowed,
    tracked_state,
)
from mls.services.listing_merge import apply_primary, apply_supplement
from mls.services.listing_classify import classify_property, sync_board_rent
from mls.services.listing_refresh import SELECT_FIELDS_EXTENDED, internet_display_allowed
from mls.services.listing_sync_status import clear_cache as clear_listing_sync_status_cache
from mls.services.sync_filters import EXCLUDE_AG_INDUSTRY_CLAUSE
from mls.services.query_helpers import CITIES_BY_COUNTY, TOWNS_WITHIN_CITIES
from mls.site_communities import SITE_COMMUNITIES
from mls.views_market import GTA_CITIES


def sync_cities() -> list[str]:
    """The GTA cities plus every community the website lists.

    The Communities page links each card to that city's Sold tab, which reads
    this table, so every listed community needs its sold history here.
    TRREB files some towns under a larger city (Bolton in Caledon, Beamsville
    in Lincoln), so those fetch the parent city instead.
    """
    seen: set[str] = set()
    cities: list[str] = []
    for name in (*GTA_CITIES, *SITE_COMMUNITIES):
        town = TOWNS_WITHIN_CITIES.get(name.lower())
        city = town[0] if town else name
        key = city.lower()
        if key in seen:
            continue
        seen.add(key)
        cities.append(city)
    return cities


# Same verified field list as the on-demand overlay, plus coordinates, so
# sold and de-listed rows carry the full detail (kitchens, washrooms, lot,
# heating, ...) instead of a 30-field summary.
SELECT_FIELDS = [
    *SELECT_FIELDS_EXTENDED,
    "Latitude",
    "Longitude",
]

# On an active row (owned by DDF) AMPRE may still move these forward.
_AMPRE_STATUS_FIELDS = (
    "standard_status",
    "list_price",
    "previous_list_price",
    "price_change_timestamp",
    "close_price",
    "close_date",
    "modification_timestamp",
    "status_change_timestamp",
)


def _dec(value):
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _int(value):
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _dt(value):
    """Parse AMPRE timestamps as timezone-aware UTC."""
    if not value:
        return None
    if isinstance(value, str):
        parsed = parse_datetime(value.replace("Z", "+00:00"))
    elif isinstance(value, datetime):
        parsed = value
    else:
        return None
    if parsed is None:
        return None
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, dt_timezone.utc)
    return parsed.astimezone(dt_timezone.utc)


def _date(value):
    if not value:
        return None
    if isinstance(value, str):
        return parse_date(value[:10])
    return value


def map_ampre_inactive(row: dict) -> dict:
    """Reuse the shared AMPRE field map so closed/terminated rows stay rich."""
    from mls.services.listing_refresh import map_ampre_row

    mapped = map_ampre_row(row)
    status = (mapped.get("standard_status") or "Closed").strip() or "Closed"
    mapped["standard_status"] = status[:50]
    mapped["category_type"] = Property.DDF
    return mapped


INACTIVE_STATUS_FILTER = (
    "("
    "StandardStatus eq 'Expired' or StandardStatus eq 'Canceled' "
    "or StandardStatus eq 'Cancelled' or StandardStatus eq 'Withdrawn' "
    "or StandardStatus eq 'Terminated'"
    ")"
)

# All non-ag / non-industrial types (Residential, Commercial, Retail, …).
TYPE_CLAUSE = EXCLUDE_AG_INDUSTRY_CLAUSE

class Command(BaseCommand):
    help = (
        "Upsert AMPRE listings for all statuses "
        "(Active / Closed / De-listed), excluding Agriculture / "
        "Industrial. Append-only — never deletes Property rows."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--full",
            action="store_true",
            help=(
                "Fetch all historical Closed / De-listed listings available "
                "from AMPRE (ignores --days / --window-hours)."
            ),
        )
        parser.add_argument(
            "--window-hours",
            type=int,
            default=0,
            help=(
                "Fetch listings modified in the last N hours "
                "(new + updated). Celery beat passes 24."
            ),
        )
        parser.add_argument(
            "--days",
            type=int,
            default=90,
            help=(
                "Look-back window in days when neither --full nor "
                "--window-hours is set (default: 90)."
            ),
        )
        parser.add_argument(
            "--max-rows-per-city",
            type=int,
            default=800,
            help=(
                "Max AMPRE rows per city per status family "
                "(default: 800; raised automatically for --full)."
            ),
        )
        parser.add_argument(
            "--skip-media",
            action="store_true",
            help="Skip empty-gallery AMPRE media fills (faster full sync).",
        )

    def handle(self, *args, **options):
        if options["full"] and options["window_hours"]:
            raise CommandError(
                "--full and --window-hours are mutually exclusive."
            )
        if options["window_hours"] < 0:
            raise CommandError("--window-hours must be >= 0.")

        is_full = bool(options["full"])
        window_hours = int(options["window_hours"] or 0)
        days = max(1, int(options["days"]))
        # Full catalogue needs a high per-city budget; AMPRE pages at 1000.
        if is_full:
            max_rows = max(50_000, int(options["max_rows_per_city"]))
        else:
            max_rows = max(50, int(options["max_rows_per_city"]))
        # Media is part of a complete sync. Only skip when the operator
        # explicitly passes --skip-media (e.g. a data-only emergency run).
        skip_media = bool(options["skip_media"])

        if is_full:
            # AMPRE returns HTTP 400 on unbounded Closed/De-listed queries.
            # Use a long CloseDate / ModificationTimestamp lookback instead
            # of dropping the temporal filter entirely.
            today = timezone.localdate()
            start = (today - timedelta(days=3650)).isoformat()
            end = (today + timedelta(days=1)).isoformat()
            mode_label = f"full catalogue (~10y lookback {start} .. {end})"
            active_extra = (
                f"and {TYPE_CLAUSE} "
                f"and ModificationTimestamp ge {start}T00:00:00Z"
            )
            closed_extra = (
                f"and {TYPE_CLAUSE} "
                f"and ((CloseDate ge {start} and CloseDate le {end}) "
                # Sold homes whose closing is still ahead (PurchaseContractDate
                # is the sale; CloseDate the closing, often months later).
                f"or (PurchaseContractDate ge {start} and PurchaseContractDate le {end}))"
            )
            delisted_extra = (
                f"and {TYPE_CLAUSE} "
                f"and ModificationTimestamp ge {start}T00:00:00Z"
            )
            closed_order = "CloseDate desc"
        elif window_hours:
            cutoff = timezone.now() - timedelta(hours=window_hours)
            # OData needs a Zulu literal; strip microseconds for compatibility.
            cutoff_lit = (
                cutoff.astimezone(dt_timezone.utc)
                .replace(microsecond=0)
                .strftime("%Y-%m-%dT%H:%M:%SZ")
            )
            mode_label = f"window={window_hours}h since {cutoff_lit}"
            # ModificationTimestamp covers both newly created and newly
            # updated rows across Active / Closed / De-listed.
            active_extra = (
                f"and {TYPE_CLAUSE} "
                f"and ModificationTimestamp ge {cutoff_lit}"
            )
            closed_extra = (
                f"and {TYPE_CLAUSE} "
                f"and ModificationTimestamp ge {cutoff_lit}"
            )
            delisted_extra = (
                f"and {TYPE_CLAUSE} "
                f"and ModificationTimestamp ge {cutoff_lit}"
            )
            closed_order = "ModificationTimestamp desc"
        else:
            today = timezone.localdate()
            start = (today - timedelta(days=days)).isoformat()
            end = (today + timedelta(days=1)).isoformat()
            mode_label = f"days={days} ({start} .. {end})"
            active_extra = (
                f"and {TYPE_CLAUSE} "
                f"and ModificationTimestamp ge {start}T00:00:00Z"
            )
            closed_extra = (
                f"and {TYPE_CLAUSE} "
                f"and ((CloseDate ge {start} and CloseDate le {end}) "
                # Sold homes whose closing is still ahead (PurchaseContractDate
                # is the sale; CloseDate the closing, often months later).
                f"or (PurchaseContractDate ge {start} and PurchaseContractDate le {end}))"
            )
            delisted_extra = (
                f"and {TYPE_CLAUSE} "
                f"and ModificationTimestamp ge {start}T00:00:00Z"
            )
            closed_order = "CloseDate desc"

        self.stdout.write(
            f"AMPRE sync mode: {mode_label} "
            "(all statuses; excludes Agriculture / Industrial; append-only)"
        )

        created = 0
        updated = 0
        skipped = 0
        fetched = 0
        media_filled = 0

        for city in sync_cities():
            city_filter = city_clause([city])
            if city.lower() in CITIES_BY_COUNTY:
                # Filed by neighbourhood ("Kanata"); the county names the city.
                city_filter = f"CountyOrParish eq '{city}'"

            queries = [
                (
                    "Active",
                    # Sales and leases: a lease DDF does not carry reaches
                    # the site only from here (W14267872).
                    f"({city_filter}) and StandardStatus eq 'Active' {active_extra}",
                    "ModificationTimestamp desc",
                ),
                (
                    "Closed",
                    f"({city_filter}) and StandardStatus eq 'Closed' "
                    f"and TransactionType eq 'For Sale' {closed_extra}",
                    closed_order,
                ),
                (
                    "De-listed",
                    f"({city_filter}) and {INACTIVE_STATUS_FILTER} "
                    f"{delisted_extra}",
                    "ModificationTimestamp desc",
                ),
            ]

            for label, filter_expression, orderby in queries:
                self.stdout.write(f"{city} · {label}...")
                self.stdout.flush()
                try:
                    rows = fetch_property_page(
                        filter_expression=filter_expression,
                        select_fields=SELECT_FIELDS,
                        orderby=orderby,
                        top=min(1000, max_rows),
                        max_rows=max_rows,
                        progress_callback=self.stdout.write,
                        raw=True,
                    )
                except AmpreClientError as exc:
                    self.stderr.write(self.style.WARNING(f"  skipped: {exc}"))
                    continue

                self.stdout.write(
                    f"  upserting {len(rows):,} rows"
                    f"{'' if skip_media else ' (+ media fill)'}..."
                )
                self.stdout.flush()
                fetched += len(rows)
                c, u, s, m = self._bulk_upsert_rows(
                    rows,
                    skip_media=skip_media,
                )
                created += c
                updated += u
                skipped += s
                media_filled += m
                self.stdout.write(
                    f"  {len(rows):,} rows "
                    f"(+{c:,} / ~{u:,} / skip {s:,})"
                )

        ListingSyncStatus.objects.update_or_create(
            key="ampre_closed",
            defaults={
                "last_successful_at": timezone.now(),
                "listing_count": fetched,
            },
        )
        clear_listing_sync_status_cache()

        self.stdout.write(
            self.style.SUCCESS(
                f"Done. Fetched {fetched:,}. Created {created:,}, "
                f"updated {updated:,}, unchanged {skipped:,}. "
                f"Filled media for {media_filled:,}."
            )
        )

    def _bulk_upsert_rows(self, rows, *, skip_media: bool):
        """Insert/update a page of AMPRE rows. Never deletes Property."""
        keyed: dict[str, dict] = {}
        for row in rows:
            ampre_key = str(row.get("ListingKey") or "").strip()
            if not ampre_key:
                continue
            keyed[ampre_key] = row

        if not keyed:
            return 0, 0, 0, 0

        keys = list(keyed.keys())
        existing_qs = Property.objects.filter(
            Q(listing_key__in=keys) | Q(listing_id__in=keys)
        )
        by_listing_key: dict[str, Property] = {}
        by_listing_id: dict[str, Property] = {}
        for prop in existing_qs:
            if prop.listing_key:
                by_listing_key.setdefault(prop.listing_key, prop)
            if prop.listing_id:
                by_listing_id.setdefault(prop.listing_id, prop)

        to_create: list[Property] = []
        to_update: list[Property] = []
        update_fields: set[str] = set()
        media_candidates: list[Property] = []
        created = updated = skipped = media_filled = 0
        events = EventBuffer("ampre")

        for ampre_key, row in keyed.items():
            defaults = map_ampre_inactive(row)
            existing = by_listing_key.get(ampre_key) or by_listing_id.get(
                ampre_key
            )

            if existing:
                new_mt = defaults.get("modification_timestamp")
                old_mt = existing.modification_timestamp
                # Skip property-field write when upstream has not moved,
                # but still queue the row for empty-gallery media fill.
                # (A reactivated row still holding its old sale price/date
                # is not "unchanged": the sale fell through and is cleared.)
                stale_sale = (
                    (defaults.get("standard_status") or "").strip().lower() == "active"
                    and defaults.get("close_price") is None
                    and not defaults.get("close_date")
                    and (existing.close_price is not None or existing.close_date)
                )
                if (
                    old_mt is not None
                    and new_mt is not None
                    and old_mt == new_mt
                    and (existing.standard_status or "")
                    == (defaults.get("standard_status") or "")
                    and not stale_sale
                ):
                    skipped += 1
                    media_candidates.append(existing)
                    continue

                values = {
                    k: v for k, v in defaults.items() if k != "category_type"
                }
                before = tracked_state(existing)
                board_price = None
                status = (values.get("standard_status") or "").strip().lower()
                if status == "active":
                    # DDF owns active rows: AMPRE moves status/price/time
                    # forward and fills gaps, but never blanks DDF values.
                    # An AMPRE record older than the row's off-market status
                    # doesn't reopen it (mls/services/listing_events.py).
                    if status_update_allowed(
                        existing, values.get("standard_status"), new_mt, source="ampre"
                    ):
                        changed = apply_primary(
                            existing,
                            {k: values.get(k) for k in _AMPRE_STATUS_FIELDS},
                        )
                        # Back on the market with no sale: the sale fell
                        # through, so its old price/date go.
                        changed += clear_reverted_sale(existing, values)
                        board_price = values.get("list_price")
                    else:
                        changed = []
                    changed += apply_supplement(existing, values)
                else:
                    # Closed / de-listed: AMPRE is the only live source, so
                    # its values win, but a blank still never erases data
                    # (except a sale AMPRE no longer reports).
                    changed = apply_primary(existing, values)
                    changed += clear_reverted_sale(existing, values)
                changed += classify_property(existing)
                changed += sync_board_rent(existing, board_price)
                if changed:
                    update_fields.update(changed)
                    to_update.append(existing)
                    events.add(existing, before)
                    updated += 1
                else:
                    skipped += 1
                media_candidates.append(existing)
            elif not internet_display_allowed(row):
                skipped += 1
            else:
                new_prop = Property(listing_key=ampre_key, **defaults)
                classify_property(new_prop)
                to_create.append(new_prop)
                created += 1

        if to_create:
            Property.objects.bulk_create(to_create, batch_size=1000)
            media_candidates.extend(to_create)

        if to_update:
            Property.objects.bulk_update(
                to_update,
                fields=sorted(update_fields),
                batch_size=1000,
            )

        # bulk_create / bulk_update bypass model signals, so the events for
        # this page are recorded here, after the rows are written.
        for prop in to_create:
            events.add(prop, None)
        events.save()

        if skip_media or not media_candidates:
            return created, updated, skipped, media_filled

        from django.db.models import Exists, OuterRef

        from mls.models import Media

        candidate_ids = [p.id for p in media_candidates if getattr(p, "id", None)]
        empty_ids = set(
            Property.objects.filter(id__in=candidate_ids)
            .annotate(
                _has_media=Exists(
                    Media.objects.filter(property_id=OuterRef("pk"))
                )
            )
            .filter(_has_media=False)
            .values_list("id", flat=True)
        )
        by_id = {p.id: p for p in media_candidates if getattr(p, "id", None)}
        empty_list = [
            by_id[i]
            for i in empty_ids
            if i in by_id and is_trreb_property(by_id[i])
        ]
        total_empty = len(empty_list)
        if total_empty:
            self.stdout.write(
                f"  filling media URLs for {total_empty:,} empty galleries "
                f"(AMPRE API only — no image download)..."
            )
            self.stdout.flush()

        from concurrent.futures import ThreadPoolExecutor, as_completed

        from django.db import connection

        def _fill(prop: Property) -> int:
            try:
                return refresh_property_media_from_ampre(
                    prop, verify_url=False
                )
            except (AmpreClientError, Exception) as exc:
                # Never let one bad AMPRE Media response abort the full sync.
                self.stderr.write(
                    self.style.WARNING(
                        f"  media skip {prop.listing_id or prop.listing_key}: {exc}"
                    )
                )
                return 0
            finally:
                connection.close()

        # Parallel URL fetches — bottleneck was serial AMPRE Media calls
        # plus an optional CDN probe (now disabled).
        workers = min(12, max(4, total_empty and 12))
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_fill, prop) for prop in empty_list]
            for fut in as_completed(futures):
                written = fut.result() or 0
                if written:
                    media_filled += 1
                done += 1
                if done % 200 == 0 or done == total_empty:
                    self.stdout.write(
                        f"  media progress {done:,}/{total_empty:,} "
                        f"(filled {media_filled:,})"
                    )
                    self.stdout.flush()

        return created, updated, skipped, media_filled
