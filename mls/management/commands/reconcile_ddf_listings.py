"""
Stop advertising listings that have left the CREA DDF feed.

The DDF sync is append-only and DDF only carries active listings, so a home
that sells, expires or is withdrawn simply disappears from the feed and its
local row stays "Active" forever. This command:

1. Downloads every ListingKey + ListingId currently in DDF (ID-only pages).
2. Finds local Active MLS rows that are in neither set.
3. Re-checks each candidate against DDF one by one ($skip paging can miss a
   row if the feed shifts during the scan), so a listing is never retired
   because of a paging glitch.
4. Asks AMPRE for the real status of what is left (Closed, Terminated, ...)
   and applies it with the sold price/date when there is one. Listings AMPRE
   does not know either are marked Expired.

Dry run by default; pass --apply to write. Aborts without writing when the
scan looks incomplete.
"""
from __future__ import annotations

from django.core.management.base import BaseCommand
from django.utils import timezone

from mls.helpers import get_access_token
from mls.models import ListingSyncStatus, Property
from mls.services.ddf.client import DDF_PROPERTIES_URL, get_page_with_retries

VERIFY_CHUNK = 5
# Refuse to retire more than this share of the active catalogue in one run.
MAX_RETIRE_SHARE = 0.10
# The ID scan must return at least this share of DDF's reported total.
MIN_SCAN_SHARE = 0.97


# Rows compared with AMPRE at a time (full AMPRE payloads are large).
RESOLVE_CHUNK = 200

ON_MARKET_STATUSES = ("Active", "Active Under Contract", "Pending")
_KEEP = {status.lower() for status in ON_MARKET_STATUSES}


class Command(BaseCommand):
    help = "Mark local Active listings that left the DDF feed (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write status changes.")
        parser.add_argument(
            "--max-share",
            type=float,
            default=MAX_RETIRE_SHARE,
            help=(
                "Safety limit: refuse when more than this share of active rows "
                f"would change (default {MAX_RETIRE_SHARE}). Raise it only after "
                "checking a dry run, e.g. for a first clean-up."
            ),
        )
        parser.add_argument(
            "--max-pages",
            type=int,
            default=0,
            help="Testing only: stop the ID scan after N pages (never applies).",
        )

    def handle(self, *args, **options):
        apply = bool(options["apply"])
        max_pages = int(options["max_pages"] or 0)
        token = get_access_token()
        if not token:
            self.stderr.write(self.style.ERROR("No DDF access token."))
            return
        headers = {"Authorization": f"Bearer {token}"}

        ddf_keys, ddf_mls, reported = self._scan_ids(headers, max_pages)
        self.stdout.write(
            f"DDF IDs scanned: {len(ddf_keys):,} (DDF reports {reported:,})."
        )
        if max_pages:
            apply = False
            self.stdout.write("--max-pages set: dry run only.")
        elif reported and len(ddf_keys) < reported * MIN_SCAN_SHARE:
            self.stderr.write(
                self.style.ERROR(
                    "ID scan incomplete; aborting without changes."
                )
            )
            return

        active = Property.objects.filter(
            category_type=Property.DDF,
            is_manual=False,
            # A home under a conditional deal is still advertised; it has to be
            # retired when the deal closes like any other.
            standard_status__in=ON_MARKET_STATUSES,
        ).only("id", "listing_key", "listing_id")
        active_count = active.count()

        # Listings marked off-market here that DDF still carries (DDF only
        # carries live listings), e.g. a page view used to expire non-TRREB
        # listings AMPRE doesn't have. Put them back on the market.
        wrongly_off = [
            prop
            for prop in Property.objects.filter(
                category_type=Property.DDF,
                is_manual=False,
                standard_status__iexact="Expired",
            ).only("id", "listing_key", "listing_id").iterator(chunk_size=5000)
            if prop.listing_key in ddf_keys
            or (prop.listing_id or "") in ddf_mls
            or prop.listing_key in ddf_mls
        ]
        self.stdout.write(f"Expired rows still on DDF: {len(wrongly_off):,}.")
        if apply and wrongly_off:
            from mls.services.listing_events import EventBuffer, tracked_state

            events = EventBuffer("reconcile")
            rows = list(Property.objects.filter(id__in=[p.id for p in wrongly_off]))
            for prop in rows:
                before = tracked_state(prop)
                prop.standard_status = "Active"
                prop.status_change_timestamp = None
                events.add(prop, before)
            Property.objects.bulk_update(
                rows, ["standard_status", "status_change_timestamp"], batch_size=1000
            )
            events.save()
            self.stdout.write(f"  restored {len(rows):,} to Active.")

        candidates = [
            prop
            for prop in active.iterator(chunk_size=5000)
            if prop.listing_key not in ddf_keys
            and (prop.listing_id or "") not in ddf_mls
            and prop.listing_key not in ddf_mls
        ]
        self.stdout.write(
            f"Local active MLS rows: {active_count:,}; "
            f"not in the DDF scan: {len(candidates):,}."
        )

        # Step 3: a row is only "gone" if a direct lookup also misses it.
        still_live = self._verify_live(headers, candidates)
        gone = [p for p in candidates if p.id not in still_live]
        self.stdout.write(
            f"Confirmed present on re-check: {len(still_live):,}; gone: {len(gone):,}."
        )

        # The safety limit counts only rows that would change. Rows AMPRE
        # still lists as Active (TRREB listings not syndicated to DDF) are
        # kept, so they do not count against it.
        max_share = min(1.0, max(0.0, float(options["max_share"])))
        max_changes = int(active_count * max_share)
        outcome = self._resolve_with_ampre(gone, apply=apply, max_changes=max_changes)
        if outcome.get("refused"):
            self.stdout.write(
                f"Would keep {outcome['ampre_active']:,} still active on AMPRE, "
                f"give {outcome['ampre_status']:,} their AMPRE status, "
                f"mark {outcome['expired']:,} Expired."
            )
            self.stderr.write(
                self.style.ERROR(
                    f"Refusing to retire {outcome['ampre_status'] + outcome['expired']:,} "
                    f"of {active_count:,} active rows in one run (safety limit "
                    f"{max_changes:,}). Investigate first."
                )
            )
            return
        self.stdout.write(
            ("Applied" if apply else "Dry run")
            + f": {outcome['ampre_active']:,} still active on AMPRE (kept), "
            f"{outcome['ampre_status']:,} given their AMPRE status, "
            f"{outcome['expired']:,} marked Expired."
        )
        if apply:
            ListingSyncStatus.objects.update_or_create(
                key="ddf_reconcile",
                defaults={
                    "last_successful_at": timezone.now(),
                    "listing_count": outcome["ampre_status"] + outcome["expired"],
                },
            )

    def _scan_ids(self, headers, max_pages):
        keys: set[str] = set()
        mls: set[str] = set()
        reported = 0
        url = DDF_PROPERTIES_URL
        params = {"$top": 100, "$select": "ListingKey,ListingId", "$count": "true"}
        pages = 0
        while url and (not max_pages or pages < max_pages):
            response = get_page_with_retries(url, headers=headers, params=params)
            data = response.json()
            if pages == 0:
                reported = int(data.get("@odata.count") or 0)
            for row in data.get("value") or []:
                if row.get("ListingKey"):
                    keys.add(str(row["ListingKey"]).strip())
                if row.get("ListingId"):
                    mls.add(str(row["ListingId"]).strip())
            url = data.get("@odata.nextLink")
            params = None
            pages += 1
            if pages % 100 == 0:
                self.stdout.write(f"  scanned {pages:,} pages ({len(keys):,} IDs)")
        return keys, mls, reported

    @staticmethod
    def _lookup(headers, props) -> set[str]:
        """ListingKey/ListingId values DDF returns for these rows. Raises on HTTP errors."""
        # At most two conditions per row: its key against ListingKey and its
        # MLS number against ListingId. DDF keys are numeric and DDF answers
        # HTTP 500 when ListingKey is compared with a value like 'C14130898',
        # so a non-numeric key (rows written by AMPRE store the MLS number as
        # the key) is only checked against ListingId.
        clauses = set()
        for prop in props:
            key = (prop.listing_key or "").strip()
            mls = (prop.listing_id or "").strip() or key
            if key.isdigit():
                clauses.add("ListingKey eq '" + key + "'")
            if mls:
                clauses.add("ListingId eq '" + mls.replace("'", "''") + "'")
        if not clauses:
            return set()
        clauses = sorted(clauses)
        response = get_page_with_retries(
            DDF_PROPERTIES_URL,
            headers=headers,
            params={
                "$top": 100,
                "$select": "ListingKey,ListingId",
                "$filter": " or ".join(clauses),
            },
        )
        found = set()
        for row in response.json().get("value") or []:
            found.add(str(row.get("ListingKey") or "").strip())
            found.add(str(row.get("ListingId") or "").strip())
        return found

    def _verify_live(self, headers, candidates) -> set[int]:
        live: set[int] = set()
        skipped = 0
        for start in range(0, len(candidates), VERIFY_CHUNK):
            chunk = candidates[start:start + VERIFY_CHUNK]
            # DDF rejects filters with many `or` clauses (HTTP 400/500), so a
            # failed chunk is re-checked one row at a time.
            try:
                lookups = [(chunk, self._lookup(headers, chunk))]
            except Exception:
                lookups = []
                for prop in chunk:
                    try:
                        lookups.append(([prop], self._lookup(headers, [prop])))
                    except Exception as exc:
                        # Could not re-check: keep it, so a lookup failure
                        # never retires a listing.
                        skipped += 1
                        live.add(prop.id)
                        self.stderr.write(
                            self.style.WARNING(f"  re-check failed for {prop.listing_key}, kept: {exc}")
                        )
            for props, found in lookups:
                for prop in props:
                    if prop.listing_key in found or (prop.listing_id or "") in found:
                        live.add(prop.id)
            done = min(start + VERIFY_CHUNK, len(candidates))
            if done % 500 < VERIFY_CHUNK:
                self.stdout.write(f"  re-checked {done:,}/{len(candidates):,}")
        if skipped:
            self.stdout.write(f"  {skipped:,} rows kept because their re-check failed.")
        return live

    def _resolve_with_ampre(self, gone, *, apply, max_changes=None):
        from mls.services.listing_merge import fetch_ampre_rows, apply_primary
        from mls.services.listing_refresh import map_ampre_row

        outcome = {"ampre_active": 0, "ampre_status": 0, "expired": 0, "unchecked": 0}

        # Decide every row first, so the safety limit is checked before
        # anything is written. In small batches: about 20,000 rows get here and
        # the worker has 400 MB, so only the rows that change are remembered.
        plan = []  # (row id, AMPRE values, or None for Expired)
        for start in range(0, len(gone), RESOLVE_CHUNK):
            batch = gone[start:start + RESOLVE_CHUNK]
            mls_ids = sorted({(p.listing_id or p.listing_key).strip() for p in batch})
            failed: set[str] = set()
            try:
                ampre = fetch_ampre_rows(mls_ids, failed=failed)
            except Exception as exc:
                self.stderr.write(self.style.WARNING(f"AMPRE lookup failed: {exc}"))
                ampre, failed = {}, set(mls_ids)
            statuses = dict(
                Property.objects.filter(id__in=[p.id for p in batch]).values_list("id", "standard_status")
            )
            for prop in batch:
                if prop.id not in statuses:
                    continue
                mls_id = (prop.listing_id or prop.listing_key).strip()
                row = ampre.get(mls_id)
                if row:
                    values = map_ampre_row(row)
                    status = (values.get("standard_status") or "").strip()
                    if status.lower() in _KEEP and status == (statuses[prop.id] or ""):
                        # Not syndicated to DDF any more but still live on TRREB.
                        outcome["ampre_active"] += 1
                        continue
                    outcome["ampre_status"] += 1
                elif mls_id in failed:
                    # AMPRE could not be asked: never retire a home on that.
                    outcome["unchecked"] += 1
                    continue
                else:
                    outcome["expired"] += 1
                    values = None
                if max_changes is None or len(plan) <= max_changes:
                    plan.append((prop.id, values))
        if outcome["unchecked"]:
            self.stdout.write(f"  {outcome['unchecked']:,} rows kept because AMPRE could not be asked.")

        if max_changes is not None and len(plan) > max_changes:
            outcome["refused"] = True
            return outcome
        if not apply:
            return outcome

        from mls.services.listing_events import EventBuffer, tracked_state
        from mls.services.listing_refresh import last_confirmed_on_ddf

        events = EventBuffer("reconcile")
        for prop_id, values in plan:
            prop = Property.objects.filter(id=prop_id).first()
            if prop is None:
                continue
            before = tracked_state(prop)
            if values is not None:
                values.pop("category_type", None)
                from mls.services.listing_events import clear_reverted_sale

                changed = apply_primary(prop, values)
                changed += clear_reverted_sale(prop, values)
                if changed:
                    prop.save(update_fields=changed)
                    events.add(prop, before)
            else:
                # DDF gives no expiry date: end it when it was last seen on DDF.
                prop.standard_status = "Expired"
                prop.status_change_timestamp = last_confirmed_on_ddf(prop)
                prop.save(update_fields=["standard_status", "status_change_timestamp"])
                events.add(prop, before)
        events.save()
        return outcome
