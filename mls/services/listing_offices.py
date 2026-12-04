"""Listing brokerage ("Listed by ...") for cards whose rows lack it.

Board rules ask for the listing office next to every MLS(R) listing. Most rows
carry it from the sync, but some don't:

* sold-below / profitable rows come from AMPRE closed sales, keyed by the
  TRREB number, which the local catalogue may not hold at all;
* some freshly synced DDF rows arrive without ``ListOfficeName``.

``office_names`` resolves names in bulk: local catalogue first (by
``listing_key`` or ``listing_id``), then a per-key cache, then one AMPRE query
per batch for whatever is still missing. Names found on AMPRE are written back
to local rows that lack one, so the next request is a plain DB hit.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

from django.core.cache import cache
from django.db.models import Q

logger = logging.getLogger(__name__)

CACHE_TTL = 6 * 60 * 60
# Remember misses for less time: AMPRE may fill the office in later.
MISS_TTL = 60 * 60
AMPRE_BATCH = 20
AMPRE_TIMEOUT = 6.0
MAX_AMPRE_LOOKUPS = 60


def _cache_key(key: str) -> str:
    return f"listing-office:v1:{key}"


def _local(keys: list[str]) -> dict[str, str]:
    from mls.models import Property

    found: dict[str, str] = {}
    wanted = set(keys)
    rows = Property.objects.filter(
        Q(listing_key__in=keys) | Q(listing_id__in=keys)
    ).values_list("listing_key", "listing_id", "list_office_name")
    for listing_key, listing_id, office in rows:
        name = (office or "").strip()
        if not name:
            continue
        for k in (listing_key, listing_id):
            if k and k in wanted:
                found.setdefault(k, name)
    return found


def _ampre(keys: list[str]) -> dict[str, str]:
    from mls.services.ampre_client import AmpreClientError, fetch_property_page

    found: dict[str, str] = {}
    for i in range(0, len(keys), AMPRE_BATCH):
        batch = keys[i : i + AMPRE_BATCH]
        clause = " or ".join(
            "ListingKey eq '{}'".format(k.replace("'", "''")) for k in batch
        )
        try:
            rows = fetch_property_page(
                filter_expression=clause,
                select_fields=["ListingKey", "ListOfficeName"],
                top=len(batch),
                max_rows=len(batch),
                timeout=AMPRE_TIMEOUT,
            )
        except AmpreClientError as exc:
            logger.warning("AMPRE office lookup failed for %d keys: %s", len(batch), exc)
            continue
        except Exception:  # a card detail must never break a feed
            logger.exception("AMPRE office lookup crashed")
            continue
        for row in rows:
            key = (row.get("ListingKey") or "").strip()
            name = (row.get("ListOfficeName") or "").strip()
            if key and name:
                found[key] = name
    return found


def _remember(found: dict[str, str]) -> None:
    from mls.models import Property

    for key, name in found.items():
        try:
            Property.objects.filter(Q(listing_key=key) | Q(listing_id=key)).filter(
                Q(list_office_name__isnull=True) | Q(list_office_name="")
            ).update(list_office_name=name[:2000])
        except Exception:
            logger.exception("Could not store listing office for %s", key)


def office_names(keys: Iterable[str | None], *, use_ampre: bool = True) -> dict[str, str]:
    """Map each listing key / MLS number to its listing office name."""
    wanted = list(dict.fromkeys(str(k).strip() for k in keys if k and str(k).strip()))
    if not wanted:
        return {}

    found = _local(wanted)
    missing = [k for k in wanted if k not in found]

    if missing:
        cached = cache.get_many([_cache_key(k) for k in missing])
        still: list[str] = []
        for k in missing:
            value = cached.get(_cache_key(k))
            if value is None:
                still.append(k)
            elif value:
                found[k] = value
        missing = still

    if missing and use_ampre:
        lookup = missing[:MAX_AMPRE_LOOKUPS]
        fetched = _ampre(lookup)
        found.update(fetched)
        if fetched:
            cache.set_many({_cache_key(k): v for k, v in fetched.items()}, CACHE_TTL)
            _remember(fetched)
        misses = [k for k in lookup if k not in fetched]
        if misses:
            cache.set_many({_cache_key(k): "" for k in misses}, MISS_TTL)

    return found


def fill_listing_brokerage(
    rows: list[dict[str, Any]],
    *,
    key_fields: tuple[str, ...] = ("listing_key", "listing_id"),
    use_ampre: bool = True,
) -> list[dict[str, Any]]:
    """Return copies of ``rows`` with ``listing_brokerage`` filled where it
    was empty. Rows that already have one are untouched."""

    def keys_of(row: dict[str, Any]) -> list[str]:
        return [str(row[f]).strip() for f in key_fields if row.get(f)]

    def has_name(row: dict[str, Any]) -> bool:
        return bool(str(row.get("listing_brokerage") or "").strip())

    need = [row for row in rows if not has_name(row)]
    if not need:
        return [dict(row) for row in rows]
    names = office_names((k for row in need for k in keys_of(row)), use_ampre=use_ampre)
    out: list[dict[str, Any]] = []
    for row in rows:
        copy = dict(row)
        if not has_name(copy):
            copy["listing_brokerage"] = next(
                (names[k] for k in keys_of(copy) if k in names), None
            )
        out.append(copy)
    return out
