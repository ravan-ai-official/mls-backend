import gc
import os
import time
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_DOWN

from django.core.management.base import BaseCommand, CommandError
from django.db import connections, reset_queries, transaction
from django.utils import timezone

from mls.helpers import get_access_token
from mls.models import (
    ListingSyncStatus,
    Media,
    Property,
    Room,
)
from mls.services.ddf.client import fetch_all_properties, iter_property_pages
from mls.services.ddf.converters import (
    safe_bool,
    safe_datetime,
    safe_decimal,
    safe_int,
    safe_str,
)
from mls.services.ddf.mapper import map_property_defaults
from mls.services.listing_classify import classify_property
from mls.services.listing_merge import apply_primary

# ListingSyncStatus row holding the newest DDF ModificationTimestamp that a
# fully successful run has stored. Incremental runs resume from it.
WATERMARK_KEY = "ddf_watermark"
from mls.services.map_aggregates import rebuild_h3_aggregates
from mls.services.sync_filters import (
    EXCLUDE_AG_INDUSTRY_CLAUSE,
    EXCLUDED_PROPERTY_SUBTYPES,
    and_filters,
)
from mls.services.listing_events import (
    EventBuffer,
    status_update_allowed,
    tracked_state,
)
from mls.snapshot_utils import bulk_record_listing_first_seen


# The DDF mapper emits a few keys that are not fields on the Property
# model ('garages', 'garage_size', 'kitchens' as of the last schema
# check). Passing them through to Property(**defaults) raises
# "unexpected keyword arguments" and the whole page's upsert fails.
# Compute the set of real Property fields once at import time and
# strip anything outside it from the mapped defaults.
_VALID_PROPERTY_FIELDS = {
    field.name
    for field in Property._meta.get_fields()
    if getattr(field, "concrete", False) and not field.many_to_many
}

_DECIMAL_FIELD_LIMITS = {
    field.name: (field.max_digits, field.decimal_places)
    for field in Property._meta.get_fields()
    if getattr(field, "get_internal_type", lambda: "")() == "DecimalField"
}


def _clamp_decimal(value, max_digits, decimal_places):
    """Null out values that would overflow the Postgres numeric column."""
    if value is None:
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not number.is_finite():
        return None
    quantize_exp = Decimal(10) ** -decimal_places
    try:
        number = number.quantize(quantize_exp, rounding=ROUND_DOWN)
    except InvalidOperation:
        return None
    max_abs = (Decimal(10) ** (max_digits - decimal_places)) - quantize_exp
    if abs(number) > max_abs:
        return None
    return number


def _odata_ts(value):
    """UTC 'YYYY-MM-DDTHH:MM:SSZ' literal for OData $filter."""
    from datetime import timezone as dt_timezone

    return (
        value.astimezone(dt_timezone.utc)
        .replace(microsecond=0)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def _safe_property_defaults(raw_data):
    """Map a DDF listing dict to Property kwargs, dropping unknown keys."""
    mapped = map_property_defaults(raw_data)
    cleaned = {}
    for key, value in mapped.items():
        if key not in _VALID_PROPERTY_FIELDS:
            continue
        limits = _DECIMAL_FIELD_LIMITS.get(key)
        if limits is not None and value is not None:
            value = _clamp_decimal(value, limits[0], limits[1])
        cleaned[key] = value
    return cleaned


class Command(BaseCommand):
    """
    Sync DDF listings into the Property table. Append-only.

    CREA DDF is Active-only upstream (no Closed/Expired). Within that
    feed we sync every PropertySubType except Agriculture / Farm /
    Industrial. This command NEVER deletes Property rows — only insert
    or update. Room / Media child rows are refresh-replaced per listing.
    """

    help = (
        "Sync DDF listings (Active catalogue; excludes Agriculture / "
        "Industrial). Append-only."
    )

    INCREMENTAL_OVERLAP_MINUTES = 10

    GTA_CITIES = (
        "Toronto",
        "Mississauga",
        "Brampton",
        "Vaughan",
        "Markham",
        "Richmond Hill",
        "Oakville",
        "Burlington",
        "Milton",
        "Halton Hills",
        "Caledon",
        "King",
        "Aurora",
        "Newmarket",
        "Georgina",
        "East Gwillimbury",
        "Whitchurch-Stouffville",
        "Pickering",
        "Ajax",
        "Whitby",
        "Oshawa",
        "Clarington",
        "Scugog",
        "Uxbridge",
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--full",
            action="store_true",
            help=(
                "Fetch the entire catalogue, ignoring the incremental "
                "watermark. Use for manual full resyncs."
            ),
        )

        parser.add_argument(
            "--window-hours",
            type=int,
            default=0,
            help=(
                "Fetch listings modified in the last N hours. "
                "Overrides the default watermark-based incremental. "
                "0 (default) keeps watermark behavior. The scheduled "
                "Celery task passes 24."
            ),
        )

        parser.add_argument(
            "--threads",
            type=int,
            default=10,
            help=(
                "Deprecated. Kept temporarily for compatibility. "
                "DDF pagination is sequential."
            ),
        )

        parser.add_argument(
            "--batch-size",
            type=int,
            default=5000,
            help="Properties per DB batch.",
        )

        parser.add_argument(
            "--max-pages",
            type=int,
            default=0,
            help=(
                "Optional safety cap for pages during testing. "
                "0 means no cap."
            ),
        )

        parser.add_argument(
            "--insert-new-only",
            action="store_true",
            help=(
                "Insert unseen listing keys only; never update "
                "existing DDF rows."
            ),
        )

        parser.add_argument(
            "--priority-cache",
            action="store_true",
            help=(
                "Seed GTA listings first, followed by the rest "
                "of Ontario."
            ),
        )

        parser.add_argument(
            "--max-pages-per-tier",
            type=int,
            default=100,
            help=(
                "Maximum 100-listing pages to fetch per priority "
                "tier (default: 100)."
            ),
        )

        parser.add_argument(
            "--repair-media",
            action="store_true",
            default=False,
            help=(
                "After upsert, probe dead DDF CDN URLs and refresh "
                "from AMPRE. Off by default — DDF payload Media URLs "
                "are always saved; probing every CDN link is very slow."
            ),
        )

        parser.add_argument(
            "--skip-ampre",
            action="store_true",
            help=(
                "Do not chain sync_ampre_closed after the DDF pull. "
                "Use when running AMPRE separately."
            ),
        )

        parser.add_argument(
            "--skip-ampre-enrich",
            action="store_true",
            help=(
                "Do not fill TRREB-only facts (kitchens, garage, washrooms, "
                "brokerage, ...) from AMPRE after each DDF batch."
            ),
        )

    def advance_watermark(self, rows, downloaded_count):
        """Move the DDF resume point up to the newest row in ``rows``.

        Only for oldest-first incremental runs, after the batch committed.
        Never moves it backwards.
        """
        newest = None
        for row in rows:
            ts = safe_datetime(row.get("ModificationTimestamp"))
            if ts and (newest is None or ts > newest):
                newest = ts
        if newest is None:
            return
        current = ListingSyncStatus.objects.filter(key=WATERMARK_KEY).first()
        if current is not None and newest <= current.last_successful_at:
            return
        ListingSyncStatus.objects.update_or_create(
            key=WATERMARK_KEY,
            defaults={
                "last_successful_at": newest,
                "listing_count": downloaded_count,
            },
        )

    def build_incremental_filter(self):
        """
        Build the DDF filter used for an incremental sync.

        Resumes from the stored DDF watermark: the newest DDF
        ModificationTimestamp a fully successful run has stored. The old
        fallback (newest modification_timestamp on any DDF-category row) is
        also moved forward by AMPRE writes, which could skip DDF changes.
        The overlap window covers records modified near the boundary.
        """
        watermark = ListingSyncStatus.objects.filter(key=WATERMARK_KEY).first()
        latest_timestamp = watermark.last_successful_at if watermark else None

        if latest_timestamp is None:
            latest_property = (
                Property.objects
                .filter(category_type=Property.DDF)
                .order_by("-modification_timestamp")
                .first()
            )
            latest_timestamp = (
                latest_property.modification_timestamp
                if latest_property
                else None
            )

        cutoff = (
            latest_timestamp or timezone.now()
        ) - timedelta(
            minutes=self.INCREMENTAL_OVERLAP_MINUTES
        )

        return and_filters(
            f"ModificationTimestamp gt {_odata_ts(cutoff)}",
            EXCLUDE_AG_INDUSTRY_CLAUSE,
        )

    def handle(self, *args, **options):
        start_time = time.time()

        if options["full"] and options["window_hours"]:
            raise CommandError(
                "--full and --window-hours are mutually exclusive."
            )

        if options["window_hours"] < 0:
            raise CommandError(
                "--window-hours must be >= 0."
            )

        if options["max_pages_per_tier"] < 1:
            raise CommandError(
                "--max-pages-per-tier must be at least 1."
            )

        self.skip_ampre_enrich = bool(options.get("skip_ampre_enrich"))

        cache_is_empty = not Property.objects.filter(
            category_type=Property.DDF
        ).exists()

        token = get_access_token()

        if not token:
            self.stderr.write(
                self.style.ERROR(
                    "Failed to get access token."
                )
            )
            return

        headers = {
            "Authorization": f"Bearer {token}",
        }

        self.stdout.write(
            "Downloading DDF properties..."
        )

        if options["priority_cache"]:
            downloaded_count, page_count = (
                self.sync_priority_cache_in_stages(
                    headers=headers,
                    max_pages=(
                        options["max_pages"]
                        or options["max_pages_per_tier"]
                    ),
                    batch_size=options["batch_size"],
                    insert_new_only=options[
                        "insert_new_only"
                    ],
                    repair_media=options["repair_media"],
                )
            )

        else:
            max_pages = options["max_pages"]
            incremental = False

            if options["full"]:
                filter_expression = EXCLUDE_AG_INDUSTRY_CLAUSE
                self.stdout.write(
                    "--full: fetching Active catalogue "
                    "(excludes Agriculture / Industrial; "
                    f"cap: {max_pages or 'none'} pages)."
                )
            elif options["window_hours"]:
                cutoff = timezone.now() - timedelta(
                    hours=options["window_hours"]
                )
                filter_expression = and_filters(
                    f"ModificationTimestamp gt {cutoff.isoformat()}",
                    EXCLUDE_AG_INDUSTRY_CLAUSE,
                )
                self.stdout.write(
                    f"--window-hours={options['window_hours']}: "
                    f"fetching listings modified since {cutoff.isoformat()} "
                    "(excludes Agriculture / Industrial)."
                )
            else:
                filter_expression = (
                    self.build_incremental_filter()
                )
                # Oldest first, so the watermark can follow each committed
                # batch: a run killed part-way (the worker is capped at
                # 400 MB) keeps what it saved instead of starting over.
                incremental = True

            if cache_is_empty:
                # First-ever seed: pull the full Active catalogue
                # (still excluding Agriculture / Industrial).
                filter_expression = EXCLUDE_AG_INDUSTRY_CLAUSE
                self.stdout.write(
                    "DDF cache is empty; seeding Active catalogue "
                    "(excludes Agriculture / Industrial)."
                )

            # STREAMING UPSERT with real DB batching.
            # DDF pages are 100 rows; accumulate into --batch-size before
            # writing so bulk_create / bulk_update amortize round-trips.
            # Peak memory ≈ batch_size listings; committed work survives
            # interruption between batches.
            connections.close_all()
            downloaded_count = 0
            page_count = 0
            had_failures = False
            max_seen_ts = None
            batch_size = max(100, int(options["batch_size"]))
            buffer: list = []
            pages_iter = iter_property_pages(
                headers=headers,
                filter_expression=filter_expression,
                max_pages=max_pages,
                progress_callback=self.stdout.write,
                orderby=(
                    "ModificationTimestamp asc" if incremental
                    else "ModificationTimestamp desc"
                ),
            )
            # Per-batch resume point (incremental only, and only while every
            # batch so far has committed: rows are oldest first, so all rows
            # up to this timestamp are saved).
            save_progress = incremental and not cache_is_empty and not max_pages

            def flush_chunk(chunk):
                """Write chunk; on numeric overflow, bisect until bad rows skip."""
                nonlocal downloaded_count, had_failures
                if not chunk:
                    return
                try:
                    written = self.process_batch(
                        chunk,
                        insert_new_only=options["insert_new_only"],
                        repair_media=options["repair_media"],
                    )
                    self.enrich_written_rows(written)
                    downloaded_count += len(chunk)
                    self.stdout.write(
                        f"Committed batch of {len(chunk):,} "
                        f"(total {downloaded_count:,})."
                    )
                    if save_progress and not had_failures:
                        self.advance_watermark(chunk, downloaded_count)
                except Exception as exc:
                    msg = str(exc).lower()
                    if len(chunk) > 1 and (
                        "numeric" in msg
                        or "overflow" in msg
                        or "out of range" in msg
                        or "duplicate key" in msg
                        or "unique constraint" in msg
                    ):
                        mid = len(chunk) // 2
                        self.stderr.write(
                            self.style.WARNING(
                                f"Batch of {len(chunk):,} hit '{exc}'; "
                                f"splitting into {mid:,} + {len(chunk) - mid:,}."
                            )
                        )
                        flush_chunk(chunk[:mid])
                        flush_chunk(chunk[mid:])
                        return
                    had_failures = True
                    self.stderr.write(
                        self.style.WARNING(
                            f"Batch upsert failed ({len(chunk):,} rows): "
                            f"{exc}. Skipping this chunk."
                        )
                    )

            def flush_buffer():
                nonlocal buffer
                if not buffer:
                    return
                chunk = buffer
                buffer = []
                flush_chunk(chunk)
                del chunk
                # Keep the worker under its 400 MB cap across a long
                # catch-up: drop per-batch objects (and DEBUG's query log).
                reset_queries()
                gc.collect()

            for page in pages_iter:
                if not isinstance(page, list):
                    # The generator's final yield is the page total.
                    continue
                page_count += 1
                if not page:
                    continue
                for row in page:
                    ts = safe_datetime(row.get("ModificationTimestamp"))
                    if ts and (max_seen_ts is None or ts > max_seen_ts):
                        max_seen_ts = ts
                buffer.extend(page)
                while len(buffer) >= batch_size:
                    # Keep remainder in buffer; flush exact batch_size.
                    overflow = buffer[batch_size:]
                    buffer = buffer[:batch_size]
                    flush_buffer()
                    buffer = overflow

            flush_buffer()

            self.stdout.write(
                f"Streamed {page_count:,} pages "
                f"containing {downloaded_count:,} listings "
                "into the DB."
            )

            if downloaded_count == 0:
                # Nothing changed upstream. Keep going: open houses still
                # need refreshing and the sync status must show this run
                # succeeded (returning here made a quiet hour look stale).
                self.stdout.write(
                    "No changed properties returned."
                )

            # Advance the resume point only after a complete, error-free
            # pass, so a failed batch is fetched again next run.
            if (
                max_seen_ts is not None
                and not had_failures
                and not max_pages
            ):
                current = ListingSyncStatus.objects.filter(
                    key=WATERMARK_KEY
                ).first()
                if current is None or max_seen_ts > current.last_successful_at:
                    ListingSyncStatus.objects.update_or_create(
                        key=WATERMARK_KEY,
                        defaults={
                            "last_successful_at": max_seen_ts,
                            "listing_count": downloaded_count,
                        },
                    )
            elif had_failures:
                self.stderr.write(
                    self.style.WARNING(
                        "Some batches failed; the DDF watermark was not "
                        "advanced, so the next run fetches them again."
                    )
                )

        if downloaded_count:
            self.stdout.write(
                "Rebuilding H3 map aggregates..."
            )

            aggregate_cells = (
                rebuild_h3_aggregates()
            )

            self.stdout.write(
                self.style.SUCCESS(
                    f"Built {aggregate_cells:,} "
                    "aggregate cells."
                )
            )

        # DDF's Property resource has no ListOfficeName; fill the brokerage
        # of new rows from the Office resource ("Listed by" on cards).
        if downloaded_count:
            try:
                from mls.services.listing_offices import fill_ddf_office_names

                filled = fill_ddf_office_names(headers=headers)
                self.stdout.write(f"Filled the brokerage on {filled:,} rows.")
            except Exception as exc:
                self.stderr.write(
                    self.style.WARNING(f"Brokerage fill skipped: {exc}")
                )

        # Open-house tab reads Postgres OpenHouse rows; keep them in sync
        # with the Active catalogue after every property pull.
        try:
            self.sync_open_houses(headers=headers)
        except Exception as exc:
            self.stderr.write(
                self.style.WARNING(
                    f"Open House sync skipped after property pull: {exc}"
                )
            )

        # DDF is Active-only; Sold / De-listed tabs need AMPRE inactive rows.
        # Mirror the DDF mode: full → AMPRE full, window → same window,
        # otherwise a 24h incremental (new + updated only).
        if not options["skip_ampre"]:
            try:
                from django.core.management import call_command

                ampre_kwargs = {
                    "stdout": self.stdout,
                    "stderr": self.stderr,
                }
                if options["full"]:
                    ampre_kwargs["full"] = True
                elif options["window_hours"]:
                    ampre_kwargs["window_hours"] = options["window_hours"]
                    ampre_kwargs["max_rows_per_city"] = 5000
                else:
                    ampre_kwargs["window_hours"] = 24
                    ampre_kwargs["max_rows_per_city"] = 5000

                call_command("sync_ampre_closed", **ampre_kwargs)
            except Exception as exc:
                self.stderr.write(
                    self.style.WARNING(
                        f"AMPRE Closed/De-listed sync skipped: {exc}"
                    )
                )

        # Hide copies of homes listed on more than one board, and show a
        # copy again when the kept row left the market. Off until
        # CROSS_LISTING_DEDUPE_ENABLED=1, so the first run is reviewed by hand
        # (manage.py dedupe_cross_listings, a dry run).
        if downloaded_count and os.environ.get("CROSS_LISTING_DEDUPE_ENABLED", "0") == "1":
            try:
                from mls.services.cross_listings import sync_cross_listings

                result = sync_cross_listings(apply=True)
                self.stdout.write(
                    f"Cross-listings: {result['hidden_total']:,} copies hidden "
                    f"({result['newly_hidden']:,} new), {result['restored']:,} restored."
                )
            except Exception as exc:
                self.stderr.write(
                    self.style.WARNING(f"Cross-listing pass skipped: {exc}")
                )

        ListingSyncStatus.objects.update_or_create(
            key="ddf_properties",
            defaults={
                "last_successful_at": (
                    timezone.now()
                ),
                "listing_count": (
                    downloaded_count
                ),
            },
        )
        from mls.services.listing_sync_status import clear_cache as clear_listing_sync_status_cache

        clear_listing_sync_status_cache()

        elapsed = time.time() - start_time

        rate = (
            downloaded_count / elapsed
            if elapsed > 0
            else 0
        )

        self.stdout.write(
            self.style.SUCCESS(
                f"COMPLETED in {elapsed:.1f} "
                f"seconds ({rate:.1f} props/sec)"
            )
        )

    def sync_priority_cache_in_stages(
        self,
        headers,
        max_pages,
        batch_size,
        insert_new_only,
        repair_media=True,
    ):
        """
        Fetch and commit each priority tier before requesting
        the next one.

        This ensures listings from completed tiers remain saved
        if a later DDF request fails or the command is interrupted.
        """
        downloaded_count = 0
        page_count = 0
        seen_listing_keys = set()

        gta_city_page_limit = max(
            1,
            max_pages // len(self.GTA_CITIES),
        )

        gta_tiers = tuple(
            (
                f"GTA: {city}",
                and_filters(
                    f"City eq '{city}'",
                    EXCLUDE_AG_INDUSTRY_CLAUSE,
                ),
                gta_city_page_limit,
            )
            for city in self.GTA_CITIES
        )

        tiers = gta_tiers + (
            (
                "remaining Ontario",
                and_filters(
                    "StateOrProvince eq 'Ontario'",
                    EXCLUDE_AG_INDUSTRY_CLAUSE,
                ),
                max_pages,
            ),
        )

        for (
            tier_name,
            filter_expression,
            tier_page_limit,
        ) in tiers:

            self.stdout.write(
                f"Fetching {tier_name} priority "
                f"tier (up to "
                f"{tier_page_limit * 100:,} "
                "listings)..."
            )

            properties, tier_pages = (
                fetch_all_properties(
                    headers=headers,
                    filter_expression=(
                        filter_expression
                    ),
                    max_pages=tier_page_limit,
                    progress_callback=(
                        self.stdout.write
                    ),
                )
            )

            page_count += tier_pages

            unique_properties = []

            for property_data in properties:
                listing_key = (
                    property_data.get(
                        "ListingKey"
                    )
                )

                if (
                    listing_key
                    and listing_key
                    not in seen_listing_keys
                ):
                    seen_listing_keys.add(
                        listing_key
                    )
                    unique_properties.append(
                        property_data
                    )

            downloaded_count += len(
                unique_properties
            )

            if not unique_properties:
                self.stdout.write(
                    f"{tier_name}: no new "
                    "listing keys to write."
                )
                continue

            self.stdout.write(
                f"{tier_name}: committing "
                f"{len(unique_properties):,} "
                "listings before continuing..."
            )

            connections.close_all()

            self.bulk_upsert(
                unique_properties,
                batch_size=batch_size,
                insert_new_only=(
                    insert_new_only
                ),
                repair_media=repair_media,
            )

            self.stdout.write(
                self.style.SUCCESS(
                    f"{tier_name}: committed "
                    f"{len(unique_properties):,} "
                    "listings."
                )
            )

        self.stdout.write(
            "Downloaded and checkpointed "
            f"{page_count:,} pages containing "
            f"{downloaded_count:,} unique "
            "listings."
        )

        return (
            downloaded_count,
            page_count,
        )

    def bulk_upsert(
        self,
        properties_data,
        batch_size=5000,
        insert_new_only=False,
        repair_media=False,
    ):
        """
        Persist DDF records in independent batches.

        Separate transactions avoid one enormous transaction
        consuming excessive temporary PostgreSQL storage.
        """
        total_batches = (
            len(properties_data)
            + batch_size
            - 1
        ) // batch_size

        for batch_number, start in enumerate(
            range(
                0,
                len(properties_data),
                batch_size,
            ),
            start=1,
        ):
            batch = properties_data[
                start:start + batch_size
            ]

            written = self.process_batch(
                batch,
                insert_new_only=(
                    insert_new_only
                ),
                repair_media=repair_media,
            )
            self.enrich_written_rows(written)

            self.stdout.write(
                f"Processed batch "
                f"{batch_number}/"
                f"{total_batches}"
            )

    @transaction.atomic
    def process_batch(
        self,
        batch,
        insert_new_only=False,
        repair_media=False,
        force=False,
    ):
        """Upsert one batch. NEVER deletes Property rows.

        ``force`` rewrites rows even when DDF's ModificationTimestamp, status
        and price match what is stored: used to repair rows saved without
        their full record (no photos), which the fast path would skip.
        """
        # Dedupe ListingKey within the batch — DDF pages can repeat a
        # key, and parallel AMPRE sync may also insert the same key.
        seen_keys: set[str] = set()
        unique_batch = []
        for data in batch:
            key = data.get("ListingKey")
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            unique_batch.append(data)
        batch = unique_batch

        listing_keys = [
            data["ListingKey"]
            for data in batch
            if data.get("ListingKey")
        ]

        existing = (
            Property.objects
            .filter(
                listing_key__in=listing_keys
            )
            .in_bulk(
                field_name="listing_key"
            )
        )

        property_objs = []
        properties_to_update = []

        first_seen_rows = []
        # Listing events (status / price / sale changes) for this batch.
        events = EventBuffer("ddf")
        new_props = []

        # Store child payloads by listing key rather than constructing
        # Room/Media rows immediately. This ensures new Property rows
        # have database IDs before their children are created.
        # Only listings that are actually written get Room/Media refresh
        # (unchanged ModificationTimestamp skips the expensive delete+insert).
        rooms_by_listing_key = {}
        media_by_listing_key = {}
        written_listing_keys: set[str] = set()

        # The same listing can already exist under its board MLS number
        # (ListingId, e.g. W14235618) when AMPRE wrote it first. Matching on
        # ListingKey alone created a second row for it, so every card, search
        # result and comparable could show the listing twice.
        unmatched_mls = {
            str(data.get("ListingId")).strip(): data["ListingKey"]
            for data in batch
            if data.get("ListingKey")
            and data["ListingKey"] not in existing
            and data.get("ListingId")
        }
        if unmatched_mls:
            for prop in (
                Property.objects
                .filter(listing_id__in=list(unmatched_mls))
                .order_by("id")
            ):
                ddf_key = unmatched_mls.get((prop.listing_id or "").strip())
                if ddf_key and ddf_key not in existing:
                    existing[ddf_key] = prop

        for data in batch:
            key = data.get(
                "ListingKey"
            )

            if not key:
                continue

            defaults = _safe_property_defaults(data)

            # Belt-and-suspenders: never persist Ag / Industrial even if
            # an upstream page slips past the OData filter.
            subtype = (
                defaults.get("property_sub_type") or ""
            ).strip().lower()
            if subtype in EXCLUDED_PROPERTY_SUBTYPES:
                continue

            # History and first-seen rows are keyed by the row's own
            # listing_key, which is the MLS number when AMPRE created it.
            row_key = existing[key].listing_key if key in existing else key

            first_seen_rows.append(
                (
                    row_key,
                    defaults.get(
                        "modification_timestamp"
                    )
                    or defaults.get(
                        "original_entry_timestamp"
                    ),
                )
            )

            if key in existing:
                if insert_new_only:
                    continue

                prop = existing[key]

                old_price = prop.list_price

                old_status = (
                    prop.standard_status
                    or ""
                ).strip()

                old_modification_timestamp = (
                    prop.modification_timestamp
                )

                new_price = defaults.get(
                    "list_price"
                )

                # DDF sends a rental's price as TotalActualRent and leaves
                # ListPrice blank. When our price is that rent, a new rent is
                # the new price; a price in other terms (per sq ft, or a newer
                # one from the board) is left alone.
                new_rent = defaults.get("total_actual_rent")
                if (
                    new_price is None
                    and new_rent
                    and old_price is not None
                    and old_price == prop.total_actual_rent
                ):
                    new_price = defaults["list_price"] = new_rent

                new_status = (
                    defaults.get(
                        "standard_status"
                    )
                    or ""
                ).strip()

                # A hidden copy of a home listed on another board stays
                # hidden while DDF still lists it as Active; the cross-listing
                # pass after the sync decides when to show it again.
                if old_status == "Duplicate" and new_status.lower() == "active":
                    defaults["standard_status"] = "Duplicate"
                    new_status = "Duplicate"

                new_modification_timestamp = (
                    defaults.get(
                        "modification_timestamp"
                    )
                )

                # Fast path: upstream has not moved — leave the row alone.
                if (
                    not force
                    and old_modification_timestamp is not None
                    and new_modification_timestamp is not None
                    and old_modification_timestamp
                    == new_modification_timestamp
                    and old_status == new_status
                    and old_price == new_price
                ):
                    continue

                # Status precedence (mls/services/listing_events.py): DDF
                # lags the board, so its "Active" never reopens a TRREB
                # listing AMPRE reported sold / terminated, nor an
                # off-market row whose status is newer than this record.
                if not status_update_allowed(
                    prop, new_status, new_modification_timestamp, source="ddf"
                ):
                    for field in (
                        "standard_status",
                        "status_change_timestamp",
                        "list_price",
                        "previous_list_price",
                        "price_change_timestamp",
                        "modification_timestamp",
                    ):
                        defaults.pop(field, None)
                    new_status = old_status
                    new_price = old_price

                # Track list-price cuts so the UI Price Drop badge and
                # HouseSigma-style history stay honest after sync.
                if (
                    old_price is not None
                    and new_price is not None
                    and old_price != new_price
                ):
                    defaults["previous_list_price"] = old_price
                    defaults["price_change_timestamp"] = (
                        new_modification_timestamp
                        or timezone.now()
                    )

                before = tracked_state(prop)

                # DDF wins wherever it sends a value; a blank DDF field keeps
                # whatever AMPRE filled (kitchens, garage, brokerage, ...).
                apply_primary(prop, defaults)
                classify_property(prop)

                properties_to_update.append(
                    prop
                )

                # An event only when status / price / sale / type changed,
                # not on ModificationTimestamp-only noise.
                events.add(prop, before)

            else:
                prop = Property(
                    listing_key=key,
                    **defaults,
                )
                classify_property(prop)

                property_objs.append(
                    prop
                )
                new_props.append(prop)

            # Replace child rows only when DDF actually sends some: a listing
            # with no DDF rooms/photos keeps the ones AMPRE supplied.
            if data.get("Rooms"):
                rooms_by_listing_key[row_key] = data["Rooms"]

            if data.get("Media"):
                media_by_listing_key[row_key] = data["Media"]

            written_listing_keys.add(row_key)

        if property_objs:
            # ignore_conflicts: if AMPRE inserted the same listing_key
            # between our SELECT and INSERT, skip the insert; the next
            # sync pass will update the row.
            Property.objects.bulk_create(
                property_objs,
                ignore_conflicts=True,
            )

        if properties_to_update:
            update_fields = [
                field.name
                for field
                in Property._meta.fields
                if field.name
                not in {
                    "id",
                    "listing_key",
                }
            ]

            Property.objects.bulk_update(
                properties_to_update,
                fields=update_fields,
            )

        affected_listing_keys = (
            set(
                rooms_by_listing_key.keys()
            )
            | set(
                media_by_listing_key.keys()
            )
        )

        if affected_listing_keys:
            affected_properties = (
                Property.objects
                .filter(
                    listing_key__in=(
                        affected_listing_keys
                    )
                )
                .in_bulk(
                    field_name="listing_key"
                )
            )

            affected_property_ids = [
                prop.id
                for prop
                in affected_properties.values()
            ]

            if affected_property_ids:
                Room.objects.filter(
                    property_id__in=(
                        affected_property_ids
                    )
                ).delete()

                Media.objects.filter(
                    property_id__in=(
                        affected_property_ids
                    )
                ).delete()

            room_objs = []

            for (
                listing_key,
                rooms,
            ) in rooms_by_listing_key.items():
                prop = (
                    affected_properties.get(
                        listing_key
                    )
                )

                if prop is None:
                    continue

                for room_data in rooms:
                    room_objs.append(
                        Room(
                            property=prop,
                            room_type=safe_str(
                                room_data.get(
                                    "RoomType"
                                )
                            ),
                            room_length=(
                                safe_decimal(
                                    room_data.get(
                                        "RoomLength"
                                    )
                                )
                            ),
                            room_width=(
                                safe_decimal(
                                    room_data.get(
                                        "RoomWidth"
                                    )
                                )
                            ),
                            room_level=safe_str(
                                room_data.get(
                                    "RoomLevel"
                                )
                            ),
                            room_description=(
                                safe_str(
                                    room_data.get(
                                        "RoomDescription"
                                    )
                                )
                            ),
                            room_dimensions=(
                                safe_str(
                                    room_data.get(
                                        "RoomDimensions"
                                    )
                                )
                            ),
                            room_length_width_units=(
                                safe_str(
                                    room_data.get(
                                        "RoomLengthWidthUnits"
                                    )
                                )
                                or "Meters"
                            ),
                        )
                    )

            media_objs = []

            for (
                listing_key,
                media_items,
            ) in media_by_listing_key.items():
                prop = (
                    affected_properties.get(
                        listing_key
                    )
                )

                if prop is None:
                    continue

                for media_data in media_items:
                    media_objs.append(
                        Media(
                            property=prop,
                            media_url=safe_str(
                                media_data.get(
                                    "MediaURL"
                                )
                            ),
                            media_category=(
                                safe_str(
                                    media_data.get(
                                        "MediaCategory"
                                    )
                                )
                            ),
                            is_preferred=(
                                safe_bool(
                                    media_data.get(
                                        "PreferredPhotoYN"
                                    )
                                )
                            ),
                            order=safe_int(
                                media_data.get(
                                    "Order"
                                ),
                                999,
                            ),
                        )
                    )

            if room_objs:
                Room.objects.bulk_create(
                    room_objs,
                    ignore_conflicts=True,
                )

            if media_objs:
                Media.objects.bulk_create(
                    media_objs,
                    ignore_conflicts=True,
                )

            # Optional: DDF CDN URLs for TRREB listings often 404 while
            # AMPRE still hosts the same photos. Off by default — probing
            # every URL makes full sync dramatically slower.
            if repair_media and affected_properties:
                from mls.services.ampre_media import repair_dead_ddf_media

                repaired = repair_dead_ddf_media(
                    affected_properties.values(),
                    only_if_dead=True,
                )
                if repaired:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Refreshed gallery URLs from AMPRE for "
                            f"{repaired} listing(s) with dead DDF CDN links."
                        )
                    )

        if first_seen_rows:
            bulk_record_listing_first_seen(
                first_seen_rows
            )

        for prop in new_props:
            events.add(prop, None)
        events.save()

        return written_listing_keys

    def enrich_written_rows(self, listing_keys):
        """Fill TRREB-only facts from AMPRE on rows this run just wrote.

        Runs after the DDF batch has committed so a slow or failing AMPRE
        request never rolls back DDF data. Soft-fails.
        """
        # Only a real run (handle) turns enrichment on; direct process_batch
        # callers such as tests never reach the network.
        if not listing_keys or getattr(self, "skip_ampre_enrich", True):
            return 0
        from mls.services.listing_merge import enrich_from_ampre

        props = list(
            Property.objects.filter(listing_key__in=list(listing_keys))
        )
        try:
            updated = enrich_from_ampre(props)
        except Exception as exc:
            self.stderr.write(
                self.style.WARNING(f"AMPRE enrichment skipped: {exc}")
            )
            return 0
        if updated:
            self.stdout.write(f"AMPRE filled TRREB-only facts on {updated:,} rows.")
        return updated

    def sync_open_houses(self, headers):
        """Persist upcoming Open House rows and refresh the Redis cache."""
        from mls.services.ddf.open_house_cache import refresh_open_house_cache

        self.stdout.write("Syncing Open Houses...")
        result = refresh_open_house_cache(
            headers=headers,
            progress_callback=self.stdout.write,
        )
        self.stdout.write(
            self.style.SUCCESS(
                "Open Houses synced: "
                f"{result.get('stored_count', 0):,} rows stored, "
                f"{result.get('cached_count', 0):,} cached, "
                f"{result.get('properties_upserted', 0):,} parents upserted."
            )
        )
        return result


# Append-only DDF sync — no Property rows are ever deleted by this file.
#
# Full catalogue sync (then enable daily beat for 24h incremental):
#   python manage.py sync_ddf_properties --full --batch-size 10000
#
# Scheduled 24h window — new + updated only (Celery beat):
#   python manage.py sync_ddf_properties --window-hours 24 --batch-size 10000
#
# Incremental sync (watermark-based):
#   python manage.py sync_ddf_properties --batch-size 10000
#
# Testing with a page cap:
#   python manage.py sync_ddf_properties --max-pages 1 --batch-size 500
#
# Priority GTA/Ontario cache:
#   python manage.py sync_ddf_properties --priority-cache
