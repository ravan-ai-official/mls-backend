"""Sold-sale candidates for the client CMA (``client_cma``).

Completed sales only, from two sources:

* TRREB / PropTx via AMPRE — closed sales with a real ClosePrice, queried by
  the subject's property type (and its community when known), last 12 months.
* HomeAtlas sold records — closed rows in our own catalogue (e.g. the Ottawa
  sold backfill) with ClosePrice and CloseDate.

Last-asking "sold proxies" are never used: the client's rule is not to mix
asking prices with sold prices.
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import timedelta
from typing import Any, Dict, List, Optional

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from mls.models import Property
from mls.services.ampre_client import AmpreClientError, fetch_property_page
from mls.services.valuation.client_cma import AMPRE_SUBTYPES, home_type_class, lot_sqft
from mls.services.valuation.comps import (
    AMPRE_SOLD_SELECT,
    RESIDENTIAL_SOLD_CLAUSE,
    _parse_living_area,
    _ampre_row_to_comp,
    _city_prefix,
    haversine_km,
)
from mls.services.valuation.lot_dims import infer_lot_depth

logger = logging.getLogger(__name__)

WINDOW_DAYS = 366
AMPRE_ROWS = 300
AMPRE_TIMEOUT_SECONDS = 20
CACHE_SECONDS = 60 * 60
ENOUGH_LOCAL_SALES = 60
# Verified against AMPRE 2026-12-16. AMPRE does not return Latitude/Longitude
# for sold rows, so street and postal code are fetched to place each sale.
SELECT = AMPRE_SOLD_SELECT + ["LotWidth", "LotDepth", "LotSizeUnits", "PostalCode", "StreetNumber", "StreetName"]
STREET_WORDS = {
    "road", "rd", "street", "st", "avenue", "ave", "av", "drive", "dr", "crescent", "cres", "cr", "court",
    "crt", "ct", "boulevard", "blvd", "lane", "ln", "way", "trail", "trl", "circle", "cir", "place", "pl",
    "gate", "gt", "terrace", "terr", "square", "sq", "parkway", "pkwy", "highway", "hwy", "line", "grove",
    "heights", "hts", "path", "row", "gardens", "gdns", "east", "west", "north", "south", "e", "w", "n", "s",
}
TRREB_SOURCE = "TRREB MLS® sold record (PropTx)"
LOCAL_SOURCE = "MLS® sold record (HomeAtlas)"


def _quote(text: str) -> str:
    return text.replace("'", "''")


def _fetch_ampre(
    city: str, subtypes: Optional[List[str]], community: Optional[str], fsa: str = ""
) -> List[Dict[str, Any]]:
    """Closed sales of a community, of a postal area (``fsa``), or of a city."""
    if not city and not fsa:
        return []
    digest = hashlib.md5(
        f"{city.lower()}|{','.join(subtypes or [])}|{(community or '').lower()}{f'|{fsa}' if fsa else ''}".encode()
    ).hexdigest()
    key = f"valuation-v3-sold:v2:{digest}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    now = timezone.now()
    start = (now - timedelta(days=WINDOW_DAYS)).date().isoformat()
    end = (now + timedelta(days=1)).date().isoformat()
    expression = (
        (f"startswith(PostalCode,'{fsa}') " if fsa else f"startswith(City,'{_quote(city)}') ")
        + "and StandardStatus eq 'Closed' "
        "and TransactionType eq 'For Sale' "
        f"and {RESIDENTIAL_SOLD_CLAUSE} "
        f"and CloseDate ge {start} and CloseDate lt {end}"
    )
    if subtypes:
        expression += " and (" + " or ".join(f"startswith(PropertySubType,'{_quote(s)}')" for s in subtypes) + ")"
    if community:
        expression += f" and CityRegion eq '{_quote(community)}'"
    try:
        rows = fetch_property_page(
            filter_expression=expression,
            select_fields=SELECT,
            orderby="CloseDate desc",
            top=AMPRE_ROWS,
            max_rows=AMPRE_ROWS,
            timeout=AMPRE_TIMEOUT_SECONDS,
        )
    except AmpreClientError as exc:
        logger.warning("AMPRE sold comparables failed for %s: %s", city, exc)
        return []
    cache.set(key, rows, CACHE_SECONDS)
    return rows


def _local_lot(row: Property) -> Optional[float]:
    depth = infer_lot_depth(row.lot_size_dimensions, row.lot_size_area, row.frontage_length_numeric)
    return lot_sqft(
        frontage=row.frontage_length_numeric,
        depth=depth,
        frontage_units=row.frontage_length_numeric_units,
        area=row.lot_size_area,
        area_units=row.lot_size_units,
    )


def _local_type(row: Property) -> Optional[str]:
    return home_type_class(
        row.property_sub_type,
        getattr(row, "structure_type", None),
        getattr(row, "property_attached_yn", None),
        getattr(row, "architectural_style", None),
    )


def _street_key(number: Any, name: Any) -> Optional[str]:
    """'15' + 'Settlers Field Road' → '15|settlersfield' (street type words dropped)."""
    num = re.sub(r"[^0-9a-z]", "", str(number or "").lower())
    words = [w for w in re.findall(r"[a-z0-9]+", str(name or "").lower()) if w not in STREET_WORDS]
    if not num or not words:
        return None
    return f"{num}|{''.join(words)}"


def _postal(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _locate(comps: List[Dict[str, Any]], slat: float, slng: float, city: str, fsa: str = "") -> None:
    """Place AMPRE sales on the map from our own records: same street address,
    else same full postal code (one block face). Unplaced sales keep an
    unmeasured distance and only enter the widest searches."""
    todo = [c for c in comps if c.get("latitude") is None]
    if not todo:
        return
    by_street: Dict[str, tuple] = {}
    by_postal: Dict[str, List[tuple]] = {}
    near = (
        # Indexed, and far fewer rows, when every row shares the postal area.
        Property.objects.filter(postal_code__startswith=fsa, latitude__isnull=False)
        if fsa
        else Property.objects.filter(
            latitude__gte=slat - 0.1,
            latitude__lte=slat + 0.1,
            longitude__gte=slng - 0.14,
            longitude__lte=slng + 0.14,
        )
    )
    rows = near.values_list("street_number", "street_name", "postal_code", "latitude", "longitude")
    for number, name, postal, lat, lng in rows.iterator(chunk_size=2000):
        if lat is None or lng is None:
            continue
        point = (float(lat), float(lng))
        key = _street_key(number, name)
        if key:
            by_street.setdefault(key, point)
        code = _postal(postal)
        if len(code) == 6:
            by_postal.setdefault(code, []).append(point)
    for comp in todo:
        point = by_street.get(_street_key(comp.get("_street_number"), comp.get("_street_name")) or "")
        method = "address"
        if point is None:
            points = by_postal.get(_postal(comp.get("_postal_code")))
            if points:
                point = (sum(p[0] for p in points) / len(points), sum(p[1] for p in points) / len(points))
                method = "postal_code"
        if point is None:
            continue
        comp["latitude"], comp["longitude"] = point
        comp["distance_km"] = round(haversine_km(slat, slng, point[0], point[1]), 3)
        comp["location_method"] = method


def _enrich_from_local(comps: List[Dict[str, Any]], slat: float, slng: float) -> None:
    """Coordinates, lot and parking from our catalogue for AMPRE rows we also hold."""
    keys = [c["listing_key"] for c in comps if c.get("listing_key")]
    if not keys:
        return
    local = {
        row.listing_key: row
        for row in Property.objects.filter(listing_key__in=keys).only(
            "listing_key", "latitude", "longitude", "lot_size_dimensions", "lot_size_area",
            "lot_size_units", "frontage_length_numeric", "frontage_length_numeric_units", "parking_total",
        )
    }
    for comp in comps:
        row = local.get(comp.get("listing_key"))
        if row is None:
            continue
        if comp.get("latitude") is None and row.latitude is not None and row.longitude is not None:
            comp["latitude"], comp["longitude"] = float(row.latitude), float(row.longitude)
            comp["distance_km"] = round(haversine_km(slat, slng, comp["latitude"], comp["longitude"]), 3)
            comp["location_method"] = "listing"
        lot = _local_lot(row)
        if lot and not comp.get("lot_sqft"):
            comp["lot_sqft"] = lot
        if comp.get("parking_total") is None and row.parking_total is not None:
            comp["parking_total"] = row.parking_total


def _local_closed(subject: Dict[str, Any], slat: float, slng: float, city: str) -> List[Dict[str, Any]]:
    cutoff = timezone.now().date() - timedelta(days=WINDOW_DAYS)
    qs = Property.objects.filter(
        standard_status__iexact="Closed",
        close_price__gt=0,
        close_date__gte=cutoff,
        # ~6 km box around the subject, so a big city is not scanned whole.
        latitude__gte=slat - 0.055,
        latitude__lte=slat + 0.055,
        longitude__gte=slng - 0.08,
        longitude__lte=slng + 0.08,
    ).exclude(Q(lease_amount__gt=0) | Q(total_actual_rent__gt=0))
    if city:
        qs = qs.filter(city__istartswith=city)
    out: List[Dict[str, Any]] = []
    for row in qs.iterator(chunk_size=400):
        try:
            clat, clng = float(row.latitude), float(row.longitude)
        except (TypeError, ValueError):
            continue
        distance = haversine_km(slat, slng, clat, clng)
        if distance > 6.0:
            continue
        living = row.living_area or row.above_grade_finished_area
        out.append(
            {
                "listing_key": row.listing_key,
                "price": float(row.close_price),
                "close_price": float(row.close_price),
                "list_price": float(row.list_price) if row.list_price else None,
                "latitude": clat,
                "longitude": clng,
                "bedrooms_total": row.bedrooms_total,
                "bathrooms_total_integer": row.bathrooms_total_integer,
                "living_area": float(living) if living else None,
                "year_built": row.year_built,
                "parking_total": row.parking_total,
                "tax_annual_amount": float(row.tax_annual_amount) if row.tax_annual_amount else None,
                "lot_area": float(row.lot_size_area) if row.lot_size_area else None,
                "lot_sqft": _local_lot(row),
                "property_sub_type": row.property_sub_type or "",
                "type_class": _local_type(row),
                "unparsed_address": row.unparsed_address or "",
                "city": row.city or "",
                "city_region": row.city_region or "",
                "distance_km": round(distance, 3),
                "location_method": "listing",
                "source": "sold",
                "data_source": LOCAL_SOURCE,
                "event_date": row.close_date.isoformat() if row.close_date else None,
                "days_on_market": None,
            }
        )
    return out


def gather_sold_candidates(subject: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every completed sale that could be a comparable, both sources merged."""
    try:
        slat, slng = float(subject["latitude"]), float(subject["longitude"])
    except (KeyError, TypeError, ValueError):
        return []
    city = _city_prefix(subject.get("city"))
    subtypes = AMPRE_SUBTYPES.get(subject.get("type_class") or "")
    community = (subject.get("city_region") or "").strip() or None

    fsa = _postal(subject.get("postal_code"))[:3]
    if not re.fullmatch(r"[A-Z][0-9][A-Z]", fsa):
        fsa = ""

    # The postal area first: a city's newest 300 sales can all be far away,
    # and CREA's community names often differ from TRREB's.
    raw: List[Dict[str, Any]] = _fetch_ampre("", subtypes, None, fsa) if fsa else []
    if community:
        raw += _fetch_ampre(city, subtypes, community)
    if len(raw) < ENOUGH_LOCAL_SALES:
        raw += _fetch_ampre(city, subtypes, None)
    if not raw and subtypes:
        raw = _fetch_ampre(city, None, None)

    ampre: List[Dict[str, Any]] = []
    for row in raw:
        comp = _ampre_row_to_comp(row, slat, slng)
        if not comp:
            continue
        comp["type_class"] = home_type_class(comp.get("property_sub_type"))
        comp["living_area"] = _parse_living_area(row)
        comp["lot_sqft"] = lot_sqft(
            frontage=row.get("LotWidth"),
            depth=row.get("LotDepth"),
            frontage_units=row.get("LotSizeUnits"),
        ) or lot_sqft(area=comp.get("lot_area"), area_units_known=False)
        comp["data_source"] = TRREB_SOURCE
        comp["_street_number"] = row.get("StreetNumber")
        comp["_street_name"] = row.get("StreetName")
        comp["_postal_code"] = row.get("PostalCode")
        ampre.append(comp)
    _enrich_from_local(ampre, slat, slng)
    _locate(ampre, slat, slng, city)

    return ampre + _local_closed(subject, slat, slng, city)
