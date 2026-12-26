"""
Repair stale listing statuses and rebuild listing events (Buy/Sell History)
from what each Property row already knows. Idempotent; dry run by default.

1. Stale status. An on-market row (Active, ...) that carries a sale:
   * sale newer than its status (it sold; a lagging DDF "Active" kept it on
     the market) -> Closed, dated by the sale; it leaves the for-sale set.
   * back on the market after the sale (the sale fell through, the board
     relisted it) -> the old sale price/date are cleared; the sale and the
     return to market are kept as events.
2. Events. For each listing, the events its fields imply (listed at
   OriginalEntryTimestamp for OriginalListPrice -> the last dated price
   change -> the off-market outcome with its sale price/date), added only
   when no recorded event already says the same thing.

    python manage.py backfill_listing_history            # dry run, counts only
    python manage.py backfill_listing_history --apply    # write
    python manage.py backfill_listing_history --listing-key W14214052 --apply
"""
from __future__ import annotations

from collections import Counter

from django.core.management.base import BaseCommand
from django.db import transaction

from mls.models import Property, PropertySnapshot
from mls.services.listing_events import (
    CLOSED,
    HIDDEN,
    OFF_MARKET,
    ON_MARKET,
    _make_snapshot,
    _snapshot_values,
    backdate_created_at,
    close_is_current,
    derived_events,
    noon_toronto,
    snapshot_sort_key,
    tracked_state,
)


class Command(BaseCommand):
    help = "Repair stale statuses and backfill listing events (dry run unless --apply)."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--dry-run", action="store_true", default=True, help="Count only (default).")
        mode.add_argument("--apply", action="store_true", help="Write the repairs and events.")
        parser.add_argument("--listing-key", action="append", default=[], help="Only these listing keys / MLS numbers (repeatable).")
        parser.add_argument("--batch-size", type=int, default=2000)
        parser.add_argument("--limit", type=int, default=0, help="Stop after N listings (testing).")
        parser.add_argument("--verbose-keys", type=int, default=10, help="Print up to N example keys per repair.")

    def handle(self, *args, **options):
        apply = bool(options["apply"])
        batch_size = max(100, int(options["batch_size"]))
        limit = int(options["limit"] or 0)
        show = int(options["verbose_keys"])

        qs = Property.objects.exclude(listing_key__isnull=True).exclude(listing_key="")
        if options["listing_key"]:
            from django.db.models import Q

            wanted = [k.strip() for k in options["listing_key"] if k.strip()]
            qs = qs.filter(Q(listing_key__in=wanted) | Q(listing_id__in=wanted))

        counts: Counter = Counter()
        examples: dict[str, list[str]] = {}
        last_id = 0
        done = 0
        self.stdout.write(("APPLY" if apply else "DRY RUN") + ": scanning listings...")
        while True:
            batch = self._load_batch(qs.filter(id__gt=last_id).order_by("id")[:batch_size])
            if not batch:
                break
            last_id = batch[-1].id
            if limit:
                batch = batch[: max(0, limit - done)]
            done += len(batch)
            self._process(batch, apply=apply, counts=counts, examples=examples, show=show)
            if done and done % 20000 < batch_size:
                self.stdout.write(f"  scanned {done:,}")
            if limit and done >= limit:
                break

        self.stdout.write(("Applied" if apply else "Dry run") + f": scanned {counts['scanned']:,} listings.")
        for label in (
            "stale_active_to_closed",
            "reverted_sale_cleared",
            "listings_without_events",
            "listings_getting_events",
            "events_created",
            "events_listed",
            "events_price_change",
            "events_sold",
            "events_off_market",
            "events_status_repair",
        ):
            self.stdout.write(f"  {label}: {counts[label]:,}")
        for label, keys in examples.items():
            self.stdout.write(f"  e.g. {label}: {', '.join(keys)}")

    def _process(self, batch, *, apply, counts, examples, show):
        existing: dict[str, list] = {}
        for snap in self._load_snapshots([p.listing_key for p in batch]):
            existing.setdefault(snap.listing_key, []).append(snap)

        repaired: list[Property] = []
        repair_fields: set[str] = set()
        new_events = []

        for prop in batch:
            counts["scanned"] += 1
            status = (prop.standard_status or "").strip().lower()
            if status in HIDDEN:
                continue
            have = sorted(existing.get(prop.listing_key, []), key=snapshot_sort_key)
            if not have:
                counts["listings_without_events"] += 1
            before = tracked_state(prop)
            events = []

            if status in ON_MARKET and (prop.close_date or prop.close_price is not None):
                if close_is_current(prop):
                    # It sold after this status began: the status is stale.
                    events += derived_events(before)  # listed -> sold
                    prop.standard_status = "Closed"
                    prop.status_change_timestamp = noon_toronto(prop.close_date) or prop.status_change_timestamp
                    prop.mls_status = "Leased" if (prop.txn_type or "").lower() == "rent" else "Sold"
                    repair_fields.update({"standard_status", "status_change_timestamp", "mls_status"})
                    repaired.append(prop)
                    counts["stale_active_to_closed"] += 1
                    self._example(examples, "stale_active_to_closed", prop.listing_key, show)
                else:
                    # Back on the market after the sale: keep the sale as an
                    # event, then drop the stale sale fields.
                    sold_state = dict(before, standard_status="Closed")
                    sold_events = derived_events(sold_state)
                    events += sold_events
                    prop.close_price = None
                    prop.close_date = None
                    repair_fields.update({"close_price", "close_date"})
                    repaired.append(prop)
                    after = tracked_state(prop)
                    events.append(
                        _make_snapshot(
                            prop.listing_key, after,
                            event_at=prop.status_change_timestamp or prop.modification_timestamp,
                            source="backfill", before=sold_state, changed=["standard_status", "close_price", "close_date"],
                        )
                    )
                    counts["reverted_sale_cleared"] += 1
                    self._example(examples, "reverted_sale_cleared", prop.listing_key, show)
                counts["events_status_repair"] += 1
            else:
                events += derived_events(before)

            # Only events no recorded one already says.
            known = list(have)
            added = 0
            for event in events:
                if _already_known(event, known):
                    continue
                known.append(event)
                new_events.append(event)
                added += 1
                kind = event.changed_fields
                if kind == "listed":
                    counts["events_listed"] += 1
                elif kind == "list_price":
                    counts["events_price_change"] += 1
                elif (event.standard_status or "").lower() in CLOSED:
                    counts["events_sold"] += 1
                else:
                    counts["events_off_market"] += 1
            if added:
                counts["listings_getting_events"] += 1
                counts["events_created"] += added

        if not apply:
            return
        with transaction.atomic():
            if repaired:
                Property.objects.bulk_update(repaired, sorted(repair_fields), batch_size=1000)
            if new_events:
                created = PropertySnapshot.objects.bulk_create(new_events, batch_size=1000)
                # Dated by when they happened, so alerts that read created_at
                # don't announce old events as new.
                backdate_created_at([s.pk for s in created if s.pk and s.event_at])

    def _load_batch(self, queryset):
        return list(queryset)

    def _load_snapshots(self, keys):
        return PropertySnapshot.objects.filter(listing_key__in=keys)

    @staticmethod
    def _example(examples, label, key, show):
        bucket = examples.setdefault(label, [])
        if len(bucket) < show:
            bucket.append(key)


def _when(snap):
    return snap.event_at or snap.source_modification_timestamp or getattr(snap, "created_at", None)


def _already_known(event, known) -> bool:
    """Does a recorded event already say this? Same values; for the listing
    event, any event from the listing's first day; for an off-market
    outcome, any event with that status (older rows kept no sale price)."""
    from datetime import timedelta

    values = _snapshot_values(event)
    status = (event.standard_status or "").strip().lower()
    for snap in known:
        if _snapshot_values(snap) == values:
            return True
        other = (snap.standard_status or "").strip().lower()
        if event.changed_fields == "listed":
            when, at = _when(snap), event.event_at
            if when and at and when <= at + timedelta(days=1):
                return True
        if status in OFF_MARKET and other == status:
            return True
    return False
