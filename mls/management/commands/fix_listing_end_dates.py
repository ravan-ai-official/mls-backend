"""Correct the end date of off-market listings (Buy/Sell History "Date End").

Until this fix, an off-market listing's end date was the moment our system
noticed: AMPRE's last-edit time (usually 1-3 days after a TRREB listing
expired) or the time a page view / nightly run marked it Expired. TRREB
listings have their real dates on AMPRE (ExpirationDate, TerminatedDate,
SuspendedDate, UnavailableDate); this copies them over.

Listings from other boards (Cornerstone, Hamilton, Ottawa, ...) are only on
DDF, which has no expiry date, so their dates can't be recovered; the
command reports how many there are.

Sold TRREB homes get the same treatment: their sold date was AMPRE's
CloseDate, the closing (often months after the sale, so a home sold in
November showed "Sold: Jan 2027" and "Sold today"). It becomes
PurchaseContractDate, the day the deal went firm.

    python manage.py fix_listing_end_dates            # dry run: what would change
    python manage.py fix_listing_end_dates --apply
"""

from collections import Counter
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from mls.models import Property
from mls.services.listing_merge import fetch_ampre_rows
from mls.services.listing_refresh import _ampre_sold_date, _ampre_status_date

OFF_MARKET = ("Expired", "Cancelled", "Canceled", "Terminated", "Withdrawn", "Suspended", "Delete", "Deleted", "Hold")
BATCH = 400
# Differences under this are rounding (date pinned to noon vs a timestamp), not errors.
TOLERANCE = timedelta(hours=18)


def _mls(prop) -> str:
    return (prop.listing_id or prop.listing_key or "").strip()


def is_trreb(mls: str) -> bool:
    """TRREB/PropTx MLS numbers start with a letter (W1234567); DDF-only boards are numeric."""
    return bool(mls) and mls[0].isalpha()


class Command(BaseCommand):
    help = "Copy real end and sold dates from AMPRE onto TRREB listings (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the corrected dates.")
        parser.add_argument("--limit", type=int, default=0, help="Check at most this many TRREB rows (0 = all).")
        parser.add_argument(
            "--sold-days", type=int, default=730,
            help="Correct sold dates of homes sold (by our current date) within this many days, or closing later.",
        )

    def handle(self, *args, **options):
        apply = options["apply"]
        status_q = Q()
        for status in OFF_MARKET:
            status_q |= Q(standard_status__iexact=status)
        rows = list(
            Property.objects.filter(status_q, is_manual=False)
            .exclude(category_type__in=[Property.EXCLUSIVE, Property.PRE_CONN])
            .only("id", "listing_key", "listing_id", "standard_status", "status_change_timestamp", "modification_timestamp")
        )
        trreb = [p for p in rows if is_trreb(_mls(p))]
        other = [p for p in rows if not is_trreb(_mls(p))]
        if options["limit"]:
            trreb = trreb[: options["limit"]]
        self.stdout.write(
            f"Off-market listings: {len(rows):,} "
            f"(TRREB {len(trreb):,}; other boards, DDF only, {len(other):,})."
        )

        found = changed = 0
        shift = Counter()
        examples = []
        for start in range(0, len(trreb), BATCH):
            batch = trreb[start:start + BATCH]
            by_mls = fetch_ampre_rows(sorted({_mls(p) for p in batch}))
            to_save = []
            for prop in batch:
                row = by_mls.get(_mls(prop))
                if not row:
                    continue
                found += 1
                status = str(row.get("StandardStatus") or "").strip()
                if status.lower() not in {s.lower() for s in OFF_MARKET}:
                    continue  # back on the market or sold: the regular syncs handle it
                end = _ampre_status_date(row)
                old = prop.status_change_timestamp
                if end is None or (old is not None and abs(old - end) < TOLERANCE):
                    continue
                days = (old - end).days if old else None
                shift["no date before" if days is None else "1-3 days late" if 0 < days <= 3
                      else "4-14 days late" if 4 <= days <= 14 else "over 14 days late" if days > 14 else "early"] += 1
                if len(examples) < 10:
                    examples.append(f"  {_mls(prop)} {status}: {old:%Y-%m-%d} -> {end:%Y-%m-%d}" if old
                                    else f"  {_mls(prop)} {status}: none -> {end:%Y-%m-%d}")
                prop.status_change_timestamp = end
                to_save.append(prop)
            changed += len(to_save)
            if apply and to_save:
                Property.objects.bulk_update(to_save, ["status_change_timestamp"], batch_size=500)
            done = min(start + BATCH, len(trreb))
            if done % 4000 < BATCH or done == len(trreb):
                self.stdout.write(f"  checked {done:,}/{len(trreb):,}; {changed:,} dates to correct")

        self.stdout.write(f"Found on AMPRE: {found:,} of {len(trreb):,} TRREB listings.")
        self.stdout.write(f"Wrong end dates: {changed:,} {dict(shift)}")
        for line in examples:
            self.stdout.write(line)
        self.stdout.write(
            self.style.SUCCESS(f"Corrected {changed:,} end dates.") if apply
            else "Dry run: nothing written. Re-run with --apply to correct them."
        )
        lag = Counter()
        for prop in other:
            if prop.status_change_timestamp and prop.modification_timestamp:
                days = (prop.status_change_timestamp - prop.modification_timestamp).days
                lag["under 2 days" if days < 2 else "2-7 days" if days <= 7 else "8-30 days" if days <= 30 else "over 30 days"] += 1
        self.stdout.write(f"Other boards, end date minus their last DDF change: {dict(lag)}")
        self.stdout.write(
            f"{len(other):,} listings from other boards keep their dates: DDF, their only source, "
            "has no expiry date. New ones get the date they were last seen on DDF."
        )
        self.fix_sold_dates(apply, options["sold_days"], options["limit"])

    def fix_sold_dates(self, apply, days, limit):
        since = timezone.localdate() - timedelta(days=max(days, 1))
        rows = [
            p for p in Property.objects.filter(close_date__gte=since, is_manual=False)
            .exclude(category_type__in=[Property.EXCLUSIVE, Property.PRE_CONN])
            .only("id", "listing_key", "listing_id", "close_date")
            if is_trreb(_mls(p))
        ]
        if limit:
            rows = rows[:limit]
        today = timezone.localdate()
        future = sum(1 for p in rows if p.close_date > today)
        self.stdout.write(
            f"\nSold TRREB homes since {since}: {len(rows):,} ({future:,} with a sold date in the future)."
        )
        changed = 0
        examples = []
        for start in range(0, len(rows), BATCH):
            batch = rows[start:start + BATCH]
            by_mls = fetch_ampre_rows(sorted({_mls(p) for p in batch}))
            to_save = []
            for prop in batch:
                row = by_mls.get(_mls(prop))
                sold = _ampre_sold_date(row) if row else None
                if not sold or sold == prop.close_date:
                    continue
                if len(examples) < 10:
                    examples.append(f"  {_mls(prop)}: {prop.close_date} -> {sold}")
                prop.close_date = sold
                to_save.append(prop)
            changed += len(to_save)
            if apply and to_save:
                Property.objects.bulk_update(to_save, ["close_date"], batch_size=500)
            done = min(start + BATCH, len(rows))
            if done % 4000 < BATCH or done == len(rows):
                self.stdout.write(f"  checked {done:,}/{len(rows):,}; {changed:,} sold dates to correct")
        for line in examples:
            self.stdout.write(line)
        self.stdout.write(
            self.style.SUCCESS(f"Corrected {changed:,} sold dates.") if apply
            else f"Sold dates to correct: {changed:,}. Dry run: nothing written."
        )
