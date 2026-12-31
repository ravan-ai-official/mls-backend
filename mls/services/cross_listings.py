"""Hide the extra copies of a home listed on more than one board.

An agent can list one home on TRREB and on a regional board (Cornerstone,
ITSO, ...). DDF sends both, each with its own MLS number and its own wording
of the details, so search showed the same home twice: "8-275 Manse Road,
Scarborough" (40882137) next to "275 Manse Road 8, Toronto" (E14239120).
``dedupe_listings`` cannot catch this: it merges rows that share an MLS
number, and these do not.

Two active rows are the same home when they have the same street number,
street name, unit and postal area (first three characters of the postal
code), are both for sale or both for rent, and ask about the same price.

One row per home is kept: the TRREB one (letter + digits MLS number, the
richest data via AMPRE), then the one with the most photos, then the most
recently modified. The others get ``standard_status = "Duplicate"``, which no
status group includes, so search, maps and rails skip them. Each pass starts
from the rows that are Active or Duplicate, so when the kept row leaves the
market (sold, expired) its copy is promoted back to Active.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass

from django.db.models import Q

DUPLICATE_STATUS = "Duplicate"
# Asking prices of the copies must be within this share of each other.
PRICE_TOLERANCE = 0.05

TRREB_MLS = re.compile(r"^[A-Z]\d{6,9}$")

STREET_SUFFIXES = {
    "ROAD", "RD", "STREET", "ST", "AVENUE", "AVE", "AV", "DRIVE", "DR",
    "BOULEVARD", "BLVD", "COURT", "CRT", "CT", "CRESCENT", "CRES", "CR",
    "PLACE", "PL", "LANE", "LN", "WAY", "TRAIL", "TRL", "TERRACE", "TER",
    "TERR", "CIRCLE", "CIR", "SQUARE", "SQ", "PARKWAY", "PKWY", "HIGHWAY",
    "HWY", "GATE", "GT", "GROVE", "GRV", "HEIGHTS", "HTS", "LINE", "SIDEROAD",
    "SDRD", "CONCESSION", "CONC", "PATH", "ROW", "WALK", "GARDENS", "GDNS",
    "MEWS", "VIEW", "CLOSE", "COMMON", "CMN", "LANDING", "PARK", "PK",
    "POINT", "PT", "RIDGE", "HILL", "GREEN", "QUAY", "ESPLANADE",
}
DIRECTIONS = {
    "N", "S", "E", "W", "NE", "NW", "SE", "SW",
    "NORTH", "SOUTH", "EAST", "WEST",
}
UNIT_MARKERS = {"UNIT", "SUITE", "APT", "APARTMENT", "STE", "PH", "TH", "#"}


@dataclass
class Address:
    number: str
    street: str
    unit: str


def _clean(value) -> str:
    return re.sub(r"\s+", " ", str(value or "").upper().replace("#", " ")).strip()


def _unit(value) -> str:
    """'Unit 08' / '#8' -> '8'; 'PH-08' / 'Ph8' -> 'PH8' (a penthouse is not
    unit 8); 'TH12' -> '12'."""
    text = _clean(value)
    penthouse = bool(re.match(r"^PH\b|^PH\d", text))
    tokens = [t for t in re.split(r"[\s\-]+", text) if t and t not in UNIT_MARKERS]
    joined = "".join(tokens)
    joined = re.sub(r"^(PH|TH|UNIT|SUITE|APT|STE)", "", joined)
    joined = joined.lstrip("0") or joined
    return f"PH{joined}" if penthouse and joined else joined


# Numbered roads are written many ways: 'County Road 42', 'County Rd 42' and
# 'County 42 Road' are one street, and 'Hwy 7' is 'Highway 7'.
NUMBERED_ROAD_WORDS = {
    "RD": "ROAD", "HWY": "HIGHWAY", "CONC": "CONCESSION", "SDRD": "SIDEROAD",
    "ST": "STREET", "AVE": "AVENUE", "AV": "AVENUE", "DR": "DRIVE",
}


def _street_core(text: str) -> str:
    """'MANSE ROAD' / 'Manse Rd' -> 'MANSE'; 'QUEEN ST W' -> 'QUEEN';
    'County Rd 42' / 'County 42 Road' -> 'COUNTY 42'."""
    tokens = [t for t in re.split(r"[\s\.,]+", _clean(text)) if t]
    if any(t.isdigit() for t in tokens):
        tokens = [NUMBERED_ROAD_WORDS.get(t, t) for t in tokens]
        named = [t for t in tokens if not t.isdigit() and t not in STREET_SUFFIXES]
        if named:  # keep 'HIGHWAY 7' as is; 'COUNTY ROAD 42' -> 'COUNTY 42'
            tokens = [t for t in tokens if t not in STREET_SUFFIXES]
    while tokens and (tokens[-1] in STREET_SUFFIXES or tokens[-1] in DIRECTIONS):
        tokens.pop()
    while tokens and tokens[0] in DIRECTIONS and len(tokens) > 1:
        tokens.pop(0)
    return " ".join(tokens)


def _number(value) -> str:
    text = _clean(value)
    match = re.match(r"^(\d+[A-Z]?)$", text.replace(" ", ""))
    return match.group(1) if match else ""


def parse_unparsed_address(raw) -> Address | None:
    """Parse '8-275 Manse Road', '275 Manse Road 8', '275 Manse Rd Unit 8'."""
    text = _clean(str(raw or "").split(",")[0])
    # 'Unit 08 - 5 Elm Ave' -> '08 - 5 Elm Ave'
    text = re.sub(r"^(UNIT|SUITE|APT|STE)\s+", "", text)
    if not text:
        return None
    # '8-275 Manse Road' / '8 - 275 Manse Road'
    match = re.match(r"^([A-Z0-9]+)\s*-\s*(\d+[A-Z]?)\s+(.+)$", text)
    if match:
        unit, number, rest = match.groups()
        street = _street_core(rest)
        return Address(number, street, _unit(unit)) if street else None
    # '275 Manse Road', '275 Manse Road 8', '275 Manse Road Unit 8'
    match = re.match(r"^(\d+[A-Z]?)\s+(.+)$", text)
    if not match:
        return None
    number, rest = match.groups()
    tokens = rest.split()
    unit = ""
    if len(tokens) >= 2:
        if tokens[-2] in UNIT_MARKERS:
            unit = ("PH" if tokens[-2] == "PH" else "") + tokens[-1]
            tokens = tokens[:-2]
        elif re.search(r"\d", tokens[-1]):
            unit = tokens[-1]
            tokens = tokens[:-1]
        if tokens and tokens[-1] in UNIT_MARKERS:
            tokens = tokens[:-1]
    street = _street_core(" ".join(tokens))
    return Address(number, street, _unit(unit)) if street else None


def address_of(row: dict) -> Address | None:
    """Structured fields when the feed filled them, else the address line."""
    number = _number(row.get("street_number"))
    street = _street_core(row.get("street_name") or "")
    if number and street:
        unit = _unit(row.get("unit_number"))
        if not unit:
            parsed = parse_unparsed_address(row.get("unparsed_address"))
            if parsed and parsed.number == number and parsed.street == street:
                unit = parsed.unit
        return Address(number, street, unit)
    return parse_unparsed_address(row.get("unparsed_address"))


def _area(row: dict) -> str:
    postal = re.sub(r"\s+", "", str(row.get("postal_code") or "")).upper()
    return postal[:3] if len(postal) >= 3 else ""


def _is_rent(row: dict) -> bool:
    return bool((row.get("lease_amount") or 0) > 0 or (row.get("total_actual_rent") or 0) > 0)


def _price(row: dict) -> float:
    if _is_rent(row):
        return float(row.get("lease_amount") or row.get("total_actual_rent") or 0)
    return float(row.get("list_price") or 0)


def _rank(row: dict):
    """Higher is kept: TRREB, then most photos, then newest."""
    mls = (row.get("listing_id") or "").strip().upper()
    ts = row.get("modification_timestamp")
    return (
        1 if TRREB_MLS.match(mls) else 0,
        row.get("photos_count") or 0,
        ts.timestamp() if ts else 0,
        row["id"],
    )


FIELDS = (
    "id",
    "listing_key",
    "listing_id",
    "standard_status",
    "private_location",
    "unparsed_address",
    "street_number",
    "street_name",
    "unit_number",
    "postal_code",
    "list_price",
    "lease_amount",
    "total_actual_rent",
    "photos_count",
    "modification_timestamp",
)


def find_cross_listings():
    """Return (groups, stats). Each group is a list of rows, keeper first."""
    from mls.models import Property

    rows = (
        Property.objects.filter(
            Q(standard_status__iexact="Active") | Q(standard_status=DUPLICATE_STATUS),
            is_manual=False,
        )
        .values(*FIELDS)
        .iterator(chunk_size=5000)
    )

    stats = {"rows": 0, "no_address": 0, "no_area": 0, "price_mismatch": 0}
    buckets: dict[tuple, list[dict]] = defaultdict(list)
    from mls.services.display_rules import with_private

    for row in rows:
        stats["rows"] += 1
        row = with_private(row)
        addr = address_of(row)
        if not addr or not addr.number or not addr.street:
            stats["no_address"] += 1
            continue
        area = _area(row)
        if not area:
            stats["no_area"] += 1
            continue
        key = (area, addr.number, addr.street, addr.unit, _is_rent(row))
        buckets[key].append(row)

    groups = []
    for members in buckets.values():
        if len(members) < 2:
            continue
        members.sort(key=_rank, reverse=True)
        keeper = members[0]
        keeper_price = _price(keeper)
        same = [keeper]
        for row in members[1:]:
            price = _price(row)
            if keeper_price and price and abs(price - keeper_price) <= keeper_price * PRICE_TOLERANCE:
                same.append(row)
            else:
                stats["price_mismatch"] += 1
        if len(same) > 1:
            groups.append(same)
    return groups, stats


def apply_cross_listings(groups, *, apply: bool) -> dict:
    """Mark copies Duplicate and make sure each keeper is Active.

    Also returns rows that are Duplicate but no longer belong to any group
    (their keeper left the market or changed) to Active.
    """
    from mls.models import Property

    hide_ids: set[int] = set()
    keep_ids: set[int] = set()
    for group in groups:
        keep_ids.add(group[0]["id"])
        hide_ids.update(row["id"] for row in group[1:])

    to_hide = Property.objects.filter(id__in=hide_ids).exclude(standard_status=DUPLICATE_STATUS)
    to_restore = Property.objects.filter(standard_status=DUPLICATE_STATUS).exclude(id__in=hide_ids)

    outcome = {
        "groups": len(groups),
        "hidden_total": len(hide_ids),
        "newly_hidden": to_hide.count(),
        "restored": to_restore.count(),
    }
    if apply:
        to_hide.update(standard_status=DUPLICATE_STATUS)
        to_restore.update(standard_status="Active")
    return outcome


def sync_cross_listings(*, apply: bool = True) -> dict:
    groups, stats = find_cross_listings()
    return {**stats, **apply_cross_listings(groups, apply=apply)}
