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


class Command(BaseCommand):
    help = "Mark local Active listings that left the DDF feed (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write status changes.")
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
            standard_status__iexact="Active",
        ).only("id", "listing_key", "listing_id")
        active_count = active.count()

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

        if active_count and len(gone) > active_count * MAX_RETIRE_SHARE:
            self.stderr.write(
                self.style.ERROR(
                    f"Refusing to retire {len(gone):,} of {active_count:,} active "
                    "rows in one run (safety limit). Investigate first."
                )
            )
            return

        outcome = self._resolve_with_ampre(gone, apply=apply)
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

    def _resolve_with_ampre(self, gone, *, apply):
        from mls.services.listing_merge import fetch_ampre_rows, apply_primary
        from mls.services.listing_refresh import map_ampre_row

        outcome = {"ampre_active": 0, "ampre_status": 0, "expired": 0}
        if not gone:
            return outcome
        mls_ids = sorted({(p.listing_id or p.listing_key).strip() for p in gone})
        try:
            ampre = fetch_ampre_rows(mls_ids)
        except Exception as exc:
            self.stderr.write(self.style.WARNING(f"AMPRE lookup failed: {exc}"))
            ampre = {}

        now = timezone.now()
        ids = [p.id for p in gone]
        for prop in Property.objects.filter(id__in=ids):
            row = ampre.get((prop.listing_id or prop.listing_key).strip())
            if row:
                values = map_ampre_row(row)
                status = (values.get("standard_status") or "").strip()
                if status.lower() == "active":
                    # Not syndicated to DDF any more but still live on TRREB.
                    outcome["ampre_active"] += 1
                    continue
                outcome["ampre_status"] += 1
                if apply:
                    values.pop("category_type", None)
                    changed = apply_primary(prop, values)
                    if changed:
                        prop.save(update_fields=changed)
                continue
            outcome["expired"] += 1
            if apply:
                prop.standard_status = "Expired"
                prop.status_change_timestamp = now
                prop.save(update_fields=["standard_status", "status_change_timestamp"])
        return outcome
