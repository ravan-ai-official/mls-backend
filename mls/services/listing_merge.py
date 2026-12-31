"""
How DDF and AMPRE values are combined on one Property row.

DDF (CREA) is the primary source for active listings. AMPRE (TRREB) fills the
facts DDF does not carry: kitchens, garage spaces/type, washroom detail,
rental items, possession, original list price, brokerage name, and so on.

Rules, in one place so every sync path agrees:

* An empty value never overwrites a filled one. Both feeds omit fields
  freely, so "missing" must not mean "erase".
* DDF overwrites any field it sends a value for (``apply_primary``).
* AMPRE fills only empty fields, except for ``AMPRE_PREFERRED`` where the
  TRREB value is the more specific one (``apply_supplement``). Status, price
  and timestamps of an active row are never changed by the enrichment.
"""
from __future__ import annotations

import logging
from typing import Iterable

logger = logging.getLogger(__name__)

# TRREB's value is more specific than DDF's, or DDF has no such field.
AMPRE_PREFERRED = frozenset(
    {
        "architectural_style",
        "list_office_name",
        "original_list_price",
        "previous_list_price",
        "price_change_timestamp",
        "original_entry_timestamp",
        "garages",
        "garage_size",
        "garage_yn",
        "open_parking_spaces",
        "kitchens",
        "washrooms_json",
        "rooms_total",
        "family_room_yn",
        "laundry_features",
        "locker",
        "link_yn",
        "possession",
        "direction_faces",
        "cross_street",
        "tax_legal_description",
        "other_equipment",
        "virtual_tour_url",
        "inclusions",
        "interior_features",
        "property_features",
        "tax_year",
        # TRREB's own TransactionType beats our guess from DDF rent fields.
        "txn_type",
        "board_txn_type",
        # Only sent for co-ownership homes, which DDF calls "Freehold".
        "common_interest",
    }
)

# The wording realtor.ca uses. DDF's CommonInterest has no such value.
CO_OWNERSHIP = "Undivided Co-ownership"

# Never touched when AMPRE enriches a row that DDF owns: these decide
# whether and how the listing is advertised, and DDF is authoritative.
ENRICH_SKIP = frozenset(
    {
        "listing_id",
        "category_type",
        "standard_status",
        "list_price",
        "lease_amount",
        "total_actual_rent",
        "close_price",
        "close_date",
        "modification_timestamp",
        "status_change_timestamp",
    }
)

AMPRE_ENRICH_CHUNK = 40


def is_empty(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) == 0
    return False


def _keeps_ownership(field: str, current, value) -> bool:
    """DDF's plain "Freehold" does not replace the board's co-ownership, and
    co-ownership does not hide that the land is leased."""
    if field != "common_interest":
        return False
    current, value = str(current or "").lower(), str(value or "").lower()
    co_ownership = CO_OWNERSHIP.lower()
    return (current == co_ownership and value == "freehold") or (
        value == co_ownership and current.startswith("leasehold")
    )


def apply_primary(prop, values: dict) -> list[str]:
    """Write every non-empty value. Returns the fields that changed."""
    changed = []
    for field, value in values.items():
        if is_empty(value) or _keeps_ownership(field, getattr(prop, field, None), value):
            continue
        if getattr(prop, field, None) != value:
            setattr(prop, field, value)
            changed.append(field)
    return changed


def apply_supplement(
    prop,
    values: dict,
    *,
    preferred: Iterable[str] = AMPRE_PREFERRED,
    skip: Iterable[str] = ENRICH_SKIP,
) -> list[str]:
    """Fill empty fields; overwrite only ``preferred`` ones. Returns changes."""
    preferred = frozenset(preferred)
    skip = frozenset(skip)
    changed = []
    for field, value in values.items():
        if field in skip or is_empty(value):
            continue
        current = getattr(prop, field, None)
        if not is_empty(current) and field not in preferred:
            continue
        if _keeps_ownership(field, current, value):
            continue
        if current != value:
            setattr(prop, field, value)
            changed.append(field)
    return changed


def fetch_ampre_rows(listing_ids: list[str], *, failed: set[str] | None = None) -> dict[str, dict]:
    """AMPRE rows by MLS number.

    Numbers whose lookup errored are added to ``failed``: they are missing from
    the result because AMPRE could not be asked, not because it lacks them.
    """
    from mls.services.ampre_client import AmpreClientError, fetch_property_page
    from mls.services.listing_refresh import SELECT_FIELDS_CORE, SELECT_FIELDS_EXTENDED

    found: dict[str, dict] = {}
    for start in range(0, len(listing_ids), AMPRE_ENRICH_CHUNK):
        chunk = listing_ids[start:start + AMPRE_ENRICH_CHUNK]
        clause = " or ".join(
            f"ListingKey eq '{key.replace(chr(39), chr(39) * 2)}'" for key in chunk
        )
        rows = None
        for select in (SELECT_FIELDS_EXTENDED, SELECT_FIELDS_CORE):
            try:
                rows = fetch_property_page(
                    filter_expression=clause,
                    select_fields=select,
                    top=len(chunk),
                    max_rows=len(chunk),
                )
                break
            except AmpreClientError as exc:
                logger.warning("AMPRE enrich chunk failed (%s fields): %s", len(select), exc)
        if rows is None and failed is not None:
            failed.update(chunk)
        for row in rows or []:
            key = str(row.get("ListingKey") or row.get("ListingId") or "").strip()
            if key:
                found[key] = row
    return found


def enrich_from_ampre(properties) -> int:
    """
    Fill AMPRE-only facts on the given Property rows and save them.

    Matches on the board MLS number (``listing_id``), which is AMPRE's
    ListingKey. Rows AMPRE does not know (non-TRREB boards) are left as is.
    Returns the number of rows updated. Never raises on AMPRE errors.
    """
    from mls.models import Property
    from mls.services.listing_classify import classify_property
    from mls.services.listing_refresh import map_ampre_row

    by_mls: dict[str, list] = {}
    for prop in properties:
        mls = (prop.listing_id or "").strip()
        if mls:
            by_mls.setdefault(mls, []).append(prop)
    if not by_mls:
        return 0

    try:
        rows = fetch_ampre_rows(sorted(by_mls))
    except Exception as exc:  # network, auth, unexpected payloads
        logger.warning("AMPRE enrichment skipped: %s", exc)
        return 0

    from mls.services.listing_events import EventBuffer, tracked_state

    to_save = []
    fields: set[str] = set()
    events = EventBuffer("ampre")
    for mls, row in rows.items():
        values = map_ampre_row(row)
        for prop in by_mls.get(mls, []):
            before = tracked_state(prop)
            changed = apply_supplement(prop, values)
            # AMPRE may fill the TransactionType or style DDF lacked.
            changed += classify_property(prop)
            if changed:
                fields.update(changed)
                to_save.append(prop)
                events.add(prop, before)
    if to_save:
        Property.objects.bulk_update(to_save, sorted(fields), batch_size=500)
        events.save()
    return len(to_save)
