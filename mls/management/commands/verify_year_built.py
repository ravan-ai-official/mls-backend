"""Keep a stored year built only when the board publishes it.

The sync used to guess a missing year from the description, so "deck built in
2026" made a 40-year-old house new. Every stored year is checked against DDF.
Listings DDF no longer has cannot be checked: theirs is cleared when the
description could have produced it. Safe to re-run.
"""
import re
import time
from collections import defaultdict

from django.core.management.base import BaseCommand

from mls.models import Property
from mls.services.ddf.mapper import year_built
from mls.services.listing_offices import DDF_KEY_BATCH, DDF_PROPERTY_URL

_BUILT_IN = re.compile(r"\bbuilt\s+in\s+(\d{4})\b", re.I)
_YEARS_NEW = re.compile(r"(\d+)\s*[- ]?\s*year(?:s)?[ -]?new\b", re.I)


def could_be_guessed(year: int, remarks: str | None, this_year: int) -> bool:
    """Whether the old rule could have read ``year`` out of the description."""
    text = remarks or ""
    if any(int(found) == year for found in _BUILT_IN.findall(text)):
        return True
    # "4 years new" was counted back from the year the row was saved.
    return any(this_year - int(age) - 2 <= year <= this_year - int(age) for age in _YEARS_NEW.findall(text))


class Command(BaseCommand):
    help = "Check every stored year built against DDF and clear the guessed ones."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Save the changes (default: only count them).")

    def handle(self, *args, **options):
        from datetime import date

        from mls.helpers import get_access_token
        from mls.services.ddf.client import get_page_with_retries

        headers = {"Authorization": f"Bearer {get_access_token()}"}
        stored = {
            key: (pk, year)
            for pk, key, year in Property.objects.filter(
                year_built__isnull=False, listing_key__regex=r"^[0-9]+$"
            ).values_list("pk", "listing_key", "year_built")
        }
        keys = sorted(stored)
        published: dict[str, int | None] = {}
        failed = 0
        for i in range(0, len(keys), DDF_KEY_BATCH):
            batch = keys[i : i + DDF_KEY_BATCH]
            try:
                rows = get_page_with_retries(
                    DDF_PROPERTY_URL,
                    headers=headers,
                    params={
                        "$top": len(batch),
                        "$select": "ListingKey,YearBuilt",
                        "$filter": "ListingKey in ({})".format(", ".join(f"'{key}'" for key in batch)),
                    },
                ).json().get("value") or []
            except Exception as exc:
                # Not checked is not the same as not published: leave them.
                failed += len(batch)
                self.stderr.write(f"{len(batch)} listings could not be checked: {exc}")
                for key in batch:
                    stored.pop(key)
                continue
            for row in rows:
                published[str(row.get("ListingKey") or "").strip()] = year_built(row.get("YearBuilt"))
            time.sleep(0.05)

        gone = {stored[key][0]: stored[key][1] for key in stored if key not in published}
        this_year = date.today().year
        guessed: set[int] = set()
        pks = list(gone)
        for i in range(0, len(pks), 1000):
            for pk, remarks in Property.objects.filter(pk__in=pks[i : i + 1000]).values_list("pk", "public_remarks"):
                if year_built(gone[pk]) is None or could_be_guessed(gone[pk], remarks, this_year):
                    guessed.add(pk)

        changes: dict[int | None, list[int]] = defaultdict(list)
        for key, year in published.items():
            if key in stored and stored[key][1] != year:
                changes[year].append(stored[key][0])
        cleared, corrected = len(changes[None]), sum(len(v) for y, v in changes.items() if y is not None)
        changes[None].extend(guessed)
        if options["apply"]:
            for year, pks in changes.items():
                for i in range(0, len(pks), 1000):
                    Property.objects.filter(pk__in=pks[i : i + 1000]).update(year_built=year)
        self.stdout.write(
            f"{'Saved' if options['apply'] else 'Would save'}: {len(keys):,} years checked, "
            f"{len(published):,} on DDF; cleared {cleared:,} DDF does not publish and {len(guessed):,} guessed on "
            f"listings DDF no longer has; corrected {corrected:,}; not checked {failed:,}."
        )
