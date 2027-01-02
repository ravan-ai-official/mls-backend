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


DDF_OFFICE_URL = "https://ddfapi.realtor.ca/odata/v1/Office"
# DDF rejects filters with many `or` conditions; 10 is well inside its limit.
DDF_OFFICE_BATCH = 10


def _ddf_office_lookup(headers, office_keys: list[str]) -> dict[str, str]:
    """OfficeKey -> OfficeName from DDF's Office resource. Raises on HTTP errors."""
    from mls.services.ddf.client import get_page_with_retries

    clause = " or ".join(f"OfficeKey eq '{k}'" for k in office_keys)
    response = get_page_with_retries(
        DDF_OFFICE_URL,
        headers=headers,
        params={
            "$top": len(office_keys),
            "$select": "OfficeKey,OfficeName",
            "$filter": clause,
        },
    )
    found: dict[str, str] = {}
    for row in response.json().get("value") or []:
        key = str(row.get("OfficeKey") or "").strip()
        name = (row.get("OfficeName") or "").strip()
        if key and name:
            found[key] = name
    return found


DDF_PROPERTY_URL = "https://ddfapi.realtor.ca/odata/v1/Property"
DDF_KEY_BATCH = 20
# Per run; the sync runs all day, so a larger backlog clears by itself.
DDF_KEY_LIMIT = 4000


def fill_ddf_office_keys(headers, limit: int = DDF_KEY_LIMIT) -> int:
    """Ask DDF for the office of active rows whose brokerage is unknown.

    The sync leaves a row alone while DDF's ModificationTimestamp stands
    still, so rows saved before the office was stored never got one. Returns
    the number of rows whose office was new or had changed.
    """
    from mls.models import Property
    from mls.services.ddf.client import get_page_with_retries

    stored = dict(
        Property.objects.filter(
            Q(list_office_name__isnull=True) | Q(list_office_name=""),
            listing_key__regex=r"^[0-9]+$",
            standard_status__iexact="active",
        )
        .order_by("-modification_timestamp")
        .values_list("listing_key", "list_office_key")[:limit]
    )
    keys = list(stored)
    updated = 0
    for i in range(0, len(keys), DDF_KEY_BATCH):
        batch = keys[i : i + DDF_KEY_BATCH]
        try:
            response = get_page_with_retries(
                DDF_PROPERTY_URL,
                headers=headers,
                params={
                    "$top": len(batch),
                    "$select": "ListingKey,ListOfficeKey,ListAgentKey",
                    "$filter": "ListingKey in ({})".format(", ".join(f"'{key}'" for key in batch)),
                },
            )
            rows = response.json().get("value") or []
        except Exception as exc:
            logger.warning("DDF listing office lookup failed for %d rows: %s", len(batch), exc)
            continue
        for row in rows:
            key = str(row.get("ListingKey") or "").strip()
            office = str(row.get("ListOfficeKey") or "").strip()
            if key not in stored or not office or office == stored[key]:
                continue
            values = {"list_office_key": office}
            if row.get("ListAgentKey"):
                values["list_agent_key"] = str(row["ListAgentKey"]).strip()
            updated += Property.objects.filter(listing_key=key).update(**values)
    return updated


def fill_ddf_office_names(headers=None, progress_callback=None) -> int:
    """Fill ``list_office_name`` on DDF rows from DDF's Office resource.

    DDF's Property resource has no ListOfficeName: it only carries
    ListOfficeKey, and the brokerage name lives on the Office resource. So
    every DDF-only row (other boards than TRREB, which AMPRE fills) had no
    "Listed by". Only rows stored under a numeric DDF key are touched; rows
    AMPRE wrote carry TRREB office keys, which mean something else.

    The DDF sync keeps a filled name when DDF sends a blank one, so this only
    has to cover rows that still lack it. Returns the number of rows updated.
    """
    from mls.models import Property

    if headers is None:
        from mls.helpers import get_access_token

        token = get_access_token()
        if not token:
            logger.warning("DDF office fill skipped: no DDF access token.")
            return 0
        headers = {"Authorization": f"Bearer {token}"}

    found = fill_ddf_office_keys(headers)
    if progress_callback:
        progress_callback(f"Rows given their office from DDF: {found:,}")

    # Row ids by office, read once: list_office_key has no index, so finding
    # the rows again for every office scanned the whole table each time.
    rows_by_office: dict[str, list[int]] = {}
    for pk, key in (
        Property.objects.filter(
            Q(list_office_name__isnull=True) | Q(list_office_name=""),
            listing_key__regex=r"^[0-9]+$",
        )
        .exclude(list_office_key__isnull=True)
        .exclude(list_office_key="")
        .values_list("pk", "list_office_key")
    ):
        if str(key).strip().isdigit():
            rows_by_office.setdefault(str(key).strip(), []).append(pk)
    office_keys = sorted(rows_by_office)
    if progress_callback:
        progress_callback(f"Office names to look up on DDF: {len(office_keys):,}")

    updated = 0
    for i in range(0, len(office_keys), DDF_OFFICE_BATCH):
        batch = office_keys[i : i + DDF_OFFICE_BATCH]
        try:
            names = _ddf_office_lookup(headers, batch)
        except Exception as exc:
            logger.warning("DDF office lookup failed for %d keys: %s", len(batch), exc)
            continue
        for key, name in names.items():
            updated += Property.objects.filter(
                Q(list_office_name__isnull=True) | Q(list_office_name=""),
                pk__in=rows_by_office.get(key, []),
            ).update(list_office_name=name[:2000])
        done = i + len(batch)
        if progress_callback and (done % 500 < DDF_OFFICE_BATCH or done == len(office_keys)):
            progress_callback(f"  offices {done:,}/{len(office_keys):,}, rows filled {updated:,}")
    return updated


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
