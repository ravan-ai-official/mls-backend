"""
On-demand refresh of a single listing from AMPRE.

Used when the rolling DDF cache is stale (Celery not running, or a listing
left the Active-only DDF feed without a status write). Soft-fails so detail
pages still render from the local row.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, time as dt_time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation

from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from mls.models import Property
from mls.services.ampre_client import AmpreClientError, fetch_property_page

logger = logging.getLogger(__name__)

# Active rows older than this are considered stale enough to re-check AMPRE.
STALE_ACTIVE_HOURS = 36

# AMPRE Property $select — only fields confirmed on query.ampre.ca/odata/$metadata.
# Unknown names 400 the whole request; keep this list conservative.
SELECT_FIELDS_CORE = [
    "ListingKey",
    "ListingId",
    "StandardStatus",
    "MlsStatus",
    "ListPrice",
    "OriginalListPrice",
    "ClosePrice",
    "CloseDate",
    "PurchaseContractDate",
    "PreviousListPrice",
    "PriceChangeTimestamp",
    "UnparsedAddress",
    "City",
    "CityRegion",
    "CountyOrParish",
    "StateOrProvince",
    "PostalCode",
    "PropertySubType",
    "StructureType",
    "PropertyAttachedYN",
    "BedroomsTotal",
    "BedroomsAboveGrade",
    "BedroomsBelowGrade",
    "BathroomsTotalInteger",
    "AboveGradeFinishedArea",
    "BuildingAreaTotal",
    "YearBuilt",
    "ApproximateAge",
    "TaxAnnualAmount",
    "AssociationFee",
    "AssociationFeeFrequency",
    "AssociationFeeIncludes",
    "ParkingTotal",
    "ParkingFeatures",
    "ParkingSpaces",
    "ListOfficeName",
    "ListOfficeKey",
    "ArchitecturalStyle",
    "ConstructionMaterials",
    "ExteriorFeatures",
    "Inclusions",
    "InteriorFeatures",
    "PropertyFeatures",
    "GarageYN",
    "DirectionFaces",
    "RoomsTotal",
    "CrossStreet",
    "TaxLegalDescription",
    "LaundryFeatures",
    "Locker",
    "LinkYN",
    "Roof",
    "FoundationDetails",
    "PublicRemarks",
    "OriginalEntryTimestamp",
    "ModificationTimestamp",
    # When the listing actually ended (see _ampre_status_date).
    "ExpirationDate",
    "TerminatedDate",
    "SuspendedDate",
    "UnavailableDate",
    "TransactionType",
    "Cooling",
    "Basement",
    "WaterSource",
    "Sewer",
    "FireplaceYN",
    "LotSizeDimensions",
    # What the seller allows us to show (mls/services/display_rules.py).
    "InternetAddressDisplayYN",
    "InternetEntireListingDisplayYN",
]

# Optional enrichment; on 400 we retry SELECT_FIELDS_CORE.
# Every name below was checked against query.ampre.ca/odata/$metadata on
# 2026-12-06. TRREB uses its own names for several facts the UI shows
# (HeatType, KitchensTotal, LivingAreaRange, LotWidth/LotDepth,
# WashroomsType1..5, RentalItems, DenFamilyroomYN), so without these the
# AMPRE overlay left those columns empty.
SELECT_FIELDS_EXTENDED = [
    *SELECT_FIELDS_CORE,
    "CoveredSpaces",
    "GarageType",
    "GarageParkingSpaces",
    "NumberOfKitchens",
    "KitchensTotal",
    "HeatType",
    "HeatSource",
    "LivingAreaRange",
    "LotWidth",
    "LotDepth",
    "LotSizeUnits",
    "RoomsAboveGrade",
    "RoomsBelowGrade",
    "DenFamilyroomYN",
    "LaundryLevel",
    "Water",
    "RentalItems",
    "PossessionDetails",
    "PossessionType",
    "PossessionDate",
    "VirtualTourURLUnbranded",
    "StreetNumber",
    "StreetName",
    "StreetSuffix",
    "UnitNumber",
    "PoolFeatures",
    "LotFeatures",
    "TaxYear",
    "WashroomsType1",
    "WashroomsType1Pcs",
    "WashroomsType1Level",
    "WashroomsType2",
    "WashroomsType2Pcs",
    "WashroomsType2Level",
    "WashroomsType3",
    "WashroomsType3Pcs",
    "WashroomsType3Level",
    "WashroomsType4",
    "WashroomsType4Pcs",
    "WashroomsType4Level",
    "WashroomsType5",
    "WashroomsType5Pcs",
    "WashroomsType5Level",
    # Board attribution for the property-detail "Data source" row.
    "OriginatingSystemName",
    "ListAOR",
]

# Local gaps that mean detail is still on a thin DDF snapshot.
# (washrooms_json is intentionally omitted — AMPRE Property rarely has it.)
OVERLAY_GAP_FIELDS = (
    "garages",
    "list_office_name",
    "original_list_price",
    "direction_faces",
    "cross_street",
    # origin_system_name is filled by AMPRE map/enrich + bulk overlay command.
    # Do NOT treat it as a request-path gap — that made every thin detail view
    # wait on a live AMPRE call just to populate Data source.
)

# Back-compat alias used by tests / callers.
SELECT_FIELDS = SELECT_FIELDS_EXTENDED


def _dec(value):
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _int(value):
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _dt(value):
    """Parse AMPRE timestamps as timezone-aware UTC.

    Offsetless strings are treated as UTC. Returning naive datetimes
    triggers Django RuntimeWarnings under USE_TZ and pollutes
    PropertySnapshot.source_modification_timestamp writes.
    """
    if not value:
        return None
    if isinstance(value, str):
        parsed = parse_datetime(value.replace("Z", "+00:00"))
    elif isinstance(value, datetime):
        parsed = value
    else:
        return None
    if parsed is None:
        return None
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, dt_timezone.utc)
    return parsed.astimezone(dt_timezone.utc)


def _date(value):
    if not value:
        return None
    if isinstance(value, str):
        return parse_date(value[:10])
    return value


# The date field that says when a listing left the market, by status.
_AMPRE_END_DATE_FIELDS = {
    "expired": ("ExpirationDate", "UnavailableDate"),
    "terminated": ("TerminatedDate", "UnavailableDate"),
    "canceled": ("TerminatedDate", "UnavailableDate"),
    "cancelled": ("TerminatedDate", "UnavailableDate"),
    "withdrawn": ("UnavailableDate", "TerminatedDate"),
    "suspended": ("SuspendedDate", "UnavailableDate"),
    "hold": ("SuspendedDate", "UnavailableDate"),
    "delete": ("UnavailableDate",),
}
_TORONTO = ZoneInfo("America/Toronto")


def _ampre_status_date(row):
    """When the current status began: the board's own end date for an
    off-market listing (e.g. ExpirationDate for Expired), else the record's
    last modification. A date is pinned to noon Toronto so it shows as that day."""
    status = str(row.get("StandardStatus") or "").strip().lower()
    for field in _AMPRE_END_DATE_FIELDS.get(status, ()):
        day = _date(row.get(field))
        if day:
            return datetime.combine(day, dt_time(12), tzinfo=_TORONTO)
    return _dt(row.get("ModificationTimestamp"))


def _ampre_sold_date(row):
    """The day the home sold: PurchaseContractDate (the firm deal), the date
    the board and HouseSigma show. TRREB's CloseDate is the closing, often
    months later ("Sold: Jan 2027" for a home sold in Nov 2026), so it is used
    only when it has already passed."""
    if not (row.get("CloseDate") or row.get("PurchaseContractDate")):
        return None
    sold = _date(row.get("PurchaseContractDate"))
    if sold:
        return sold
    closing = _date(row.get("CloseDate"))
    if closing and closing <= timezone.localdate():
        return closing
    return _date(row.get("UnavailableDate")) or closing


def last_confirmed_on_ddf(prop: Property):
    """Latest moment a listing is known to have still been on DDF: its last
    DDF change, or the last nightly check that found it. DDF gives no expiry
    date, so this is the end date for a listing that has left the feed."""
    from mls.models import ListingSyncStatus

    now = timezone.now()
    seen = [prop.modification_timestamp]
    status = ListingSyncStatus.objects.filter(key="ddf_reconcile").only("last_successful_at").first()
    if status:
        seen.append(status.last_successful_at)
    seen = [value for value in seen if value]
    return min(max(seen), now) if seen else now


def _str_or_join(value, limit=2000):
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        text = ", ".join(str(item) for item in value if item not in (None, ""))
    else:
        text = str(value)
    text = text.strip()
    return text[:limit] if text else None


def _year_from_age(raw):
    age = _int(raw)
    if age is None or age < 0 or age >= 300:
        return None
    return timezone.now().year - age


def _approximate_age(raw) -> str | None:
    """ApproximateAge as the board writes it ("6-15", "New", "100+"), trimmed."""
    if raw is None:
        return None
    text = " ".join(str(raw).split())[:50]
    return text or None


def _yn_bool(value):
    raw = str(value or "").strip().lower()
    if raw in {"y", "yes", "true", "1"}:
        return True
    if raw in {"n", "no", "false", "0"}:
        return False
    if isinstance(value, bool):
        return value
    return None


def _map_washrooms_json(row: dict) -> list[dict] | None:
    """REALM-style washroom pieces table when AMPRE exposes Washrooms[]."""
    raw = row.get("Washrooms") or row.get("BathroomDetails") or []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        return None
    rows: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        pieces = _int(
            item.get("WashroomsPieces")
            or item.get("Pieces")
            or item.get("BathroomPieces")
        )
        level = _str_or_join(
            item.get("WashroomsLevel")
            or item.get("Level")
            or item.get("BathroomLevel")
        )
        count = _int(
            item.get("WashroomsNumberOf")
            or item.get("NumberOf")
            or item.get("Count")
        ) or 1
        if pieces is None and not level:
            continue
        rows.append({"count": count, "pieces": pieces, "level": level})
    return rows or None


_RANGE_RE = re.compile(r"(\d[\d,]*)\s*(?:-|–|to)\s*(\d[\d,]*)")
_BOUND_RE = re.compile(r"([<>])?\s*(\d[\d,]*)\s*(\+)?")


def parse_living_area_range(value) -> tuple[Decimal | None, Decimal | None]:
    """TRREB LivingAreaRange ("1500-2000", "< 700", "5000+") → (min, max)."""
    text = _str_or_join(value)
    if not text:
        return None, None
    match = _RANGE_RE.search(text)
    if match:
        return (
            _dec(match.group(1).replace(",", "")),
            _dec(match.group(2).replace(",", "")),
        )
    match = _BOUND_RE.search(text)
    if not match:
        return None, None
    number = _dec(match.group(2).replace(",", ""))
    if match.group(1) == "<":
        return None, number
    if match.group(1) == ">" or match.group(3) == "+":
        return number, None
    return number, number


def map_trreb_washrooms(row: dict) -> list[dict] | None:
    """TRREB WashroomsType1..5 (count) + Pcs + Level → washroom_info rows."""
    rows: list[dict] = []
    for n in range(1, 6):
        count = _int(row.get(f"WashroomsType{n}"))
        pieces = _int(row.get(f"WashroomsType{n}Pcs"))
        level = _str_or_join(row.get(f"WashroomsType{n}Level"))
        if not count and pieces is None and not level:
            continue
        rows.append({"count": count or 1, "pieces": pieces, "level": level})
    return rows or None


def _lot_dimensions(row: dict) -> str | None:
    width = _dec(row.get("LotWidth"))
    depth = _dec(row.get("LotDepth"))
    if width is None or depth is None or width <= 0 or depth <= 0:
        return None
    units = (_str_or_join(row.get("LotSizeUnits")) or "Feet").lower()
    unit = "m" if units.startswith("met") else "ft"
    return f"{width.normalize():f} x {depth.normalize():f} {unit}"


def _heating(row: dict) -> str | None:
    parts = []
    for key in ("HeatType", "HeatSource"):
        text = _str_or_join(row.get(key))
        if text and text.lower() not in {"none", "unknown", "other"}:
            parts.append(text)
    return ", ".join(parts) or None


def _possession(row: dict) -> str | None:
    parts = [
        _str_or_join(row.get("PossessionType"), 100),
        _str_or_join(row.get("PossessionDetails"), 100),
        _str_or_join(row.get("PossessionDate"), 20),
    ]
    text = " · ".join(dict.fromkeys(p for p in parts if p))
    return text[:255] or None


def _http_url(value) -> str | None:
    text = _str_or_join(value, 200)
    if not text:
        return None
    if not text.lower().startswith(("http://", "https://")):
        text = f"https://{text}"
    return text


def _rooms_total(row: dict) -> int | None:
    total = _int(row.get("RoomsTotal"))
    if total:
        return total
    above = _int(row.get("RoomsAboveGrade")) or 0
    below = _int(row.get("RoomsBelowGrade")) or 0
    return (above + below) or None


def _ampre_city(row: dict) -> str | None:
    """City as the site names it. A city TRREB files by neighbourhood (see
    CITIES_BY_COUNTY) becomes "Ottawa (Kanata)", so Ottawa's filters match it."""
    from mls.services.query_helpers import CITIES_BY_COUNTY

    city = _str_or_join(row.get("City"))
    parent = CITIES_BY_COUNTY.get(str(row.get("CountyOrParish") or "").strip().lower())
    if parent and city and not city.lower().startswith(parent.lower()):
        return f"{parent} ({city})"
    return city or parent


def map_ampre_row(row: dict) -> dict:
    living = _dec(row.get("LivingArea"))
    living_min = _dec(row.get("LivingAreaMinimum"))
    living_max = _dec(row.get("LivingAreaMaximum"))
    if living_min is None and living_max is None:
        living_min, living_max = parse_living_area_range(row.get("LivingAreaRange"))
    # Same convention as the DDF mapper: when only a band is known, the floor
    # doubles as living_area because valuation / comparables size-match on
    # it. The detail UI detects living_area == minimum and shows the band.
    if living is None:
        living = living_min or living_max

    structure = row.get("StructureType")
    if isinstance(structure, list):
        structure = structure[0] if structure else None

    garage_type = row.get("GarageType")
    if isinstance(garage_type, list):
        garage_type = ", ".join(str(x) for x in garage_type if x) or None

    mapped = {
        "listing_id": (_str_or_join(row.get("ListingId") or row.get("ListingKey"), 50)),
        "standard_status": (_str_or_join(row.get("StandardStatus"), 50) or "Active"),
        "mls_status": _str_or_join(row.get("MlsStatus"), 50),
        "list_price": _dec(row.get("ListPrice")),
        "original_list_price": _dec(row.get("OriginalListPrice")),
        "close_price": _dec(row.get("ClosePrice")),
        "close_date": _ampre_sold_date(row),
        "previous_list_price": _dec(row.get("PreviousListPrice")),
        "price_change_timestamp": _dt(row.get("PriceChangeTimestamp")),
        "unparsed_address": _str_or_join(row.get("UnparsedAddress")),
        "city": _ampre_city(row),
        "city_region": _str_or_join(row.get("CityRegion")),
        "state_or_province": _str_or_join(row.get("StateOrProvince"), 100) or "Ontario",
        "postal_code": _str_or_join(row.get("PostalCode"), 20),
        "property_sub_type": _str_or_join(row.get("PropertySubType"), 100),
        "structure_type": _str_or_join(structure, 100),
        "property_attached_yn": row.get("PropertyAttachedYN"),
        "bedrooms_total": _int(row.get("BedroomsTotal")),
        "bedrooms_above_grade": _int(row.get("BedroomsAboveGrade")),
        "bedrooms_below_grade": _int(row.get("BedroomsBelowGrade")),
        "bathrooms_total_integer": _int(row.get("BathroomsTotalInteger")),
        "bathrooms_partial": _int(row.get("BathroomsPartial")),
        "appliances": _str_or_join(row.get("Appliances")),
        # TRREB "RentalItems" (Hot Water Tank, Furnace) is what the UI labels
        # "Under contract"; OtherEquipment is the RESO fallback.
        "other_equipment": _str_or_join(row.get("RentalItems"))
        or _str_or_join(row.get("OtherEquipment")),
        "inclusions": _str_or_join(row.get("Inclusions")),
        "interior_features": _str_or_join(
            row.get("InteriorFeatures") or row.get("Features")
        ),
        "living_area": living,
        "living_area_minimum": living_min,
        "living_area_maximum": living_max,
        "above_grade_finished_area": _dec(row.get("AboveGradeFinishedArea")),
        "building_area_total": _dec(row.get("BuildingAreaTotal")),
        "year_built": _int(row.get("YearBuilt")) or _year_from_age(row.get("ApproximateAge")),
        "approximate_age": _approximate_age(row.get("ApproximateAge")),
        "tax_annual_amount": _dec(row.get("TaxAnnualAmount")),
        "association_fee": _dec(row.get("AssociationFee")),
        "association_fee_frequency": _str_or_join(row.get("AssociationFeeFrequency"), 50),
        "association_fee_includes": _str_or_join(row.get("AssociationFeeIncludes")),
        "parking_total": _int(row.get("ParkingTotal")),
        "parking_features": _str_or_join(row.get("ParkingFeatures")),
        "garages": _int(
            row.get("GarageParkingSpaces")
            if row.get("GarageParkingSpaces") is not None
            else row.get("CoveredSpaces")
            if row.get("CoveredSpaces") is not None
            else row.get("GarageSpaces")
        ),
        "garage_size": _str_or_join(garage_type),
        "garage_yn": _yn_bool(row.get("GarageYN")),
        "open_parking_spaces": _int(
            row.get("ParkingSpaces")
            if row.get("ParkingSpaces") is not None
            else row.get("OpenParkingSpaces")
        ),
        "kitchens": _int(
            row.get("KitchensTotal")
            if row.get("KitchensTotal") is not None
            else row.get("NumberOfKitchens")
        ),
        "rooms_total": _rooms_total(row),
        "family_room_yn": _yn_bool(row.get("DenFamilyroomYN")),
        "direction_faces": _str_or_join(row.get("DirectionFaces"), 50),
        "cross_street": _str_or_join(row.get("CrossStreet")),
        "tax_legal_description": _str_or_join(row.get("TaxLegalDescription")),
        "tax_year": _int(row.get("TaxYear")),
        # The UI's "Laundry level" reads laundry_features; TRREB's LaundryLevel
        # ("Lower Level") is the direct answer, LaundryFeatures the fallback.
        "laundry_features": _str_or_join(row.get("LaundryLevel"))
        or _str_or_join(row.get("LaundryFeatures")),
        "heating": _heating(row),
        "possession": _possession(row),
        "virtual_tour_url": _http_url(row.get("VirtualTourURLUnbranded")),
        "pool_features": _str_or_join(row.get("PoolFeatures")),
        "lot_features": _str_or_join(row.get("LotFeatures")),
        "street_number": _str_or_join(row.get("StreetNumber"), 50),
        "street_name": _str_or_join(row.get("StreetName"), 255),
        "street_suffix": _str_or_join(row.get("StreetSuffix"), 50),
        "unit_number": _str_or_join(row.get("UnitNumber"), 50),
        "latitude": _dec(row.get("Latitude")),
        "longitude": _dec(row.get("Longitude")),
        "frontage_length_numeric": _dec(row.get("LotWidth")),
        "frontage_length_numeric_units": (
            "feet" if _dec(row.get("LotWidth")) is not None else None
        ),
        "locker": _str_or_join(row.get("Locker"), 120),
        "link_yn": _yn_bool(row.get("LinkYN")),
        "property_features": _str_or_join(row.get("PropertyFeatures")),
        "architectural_style": _str_or_join(row.get("ArchitecturalStyle")),
        "construction_materials": _str_or_join(row.get("ConstructionMaterials")),
        "exterior_features": _str_or_join(row.get("ExteriorFeatures")),
        "roof": _str_or_join(row.get("Roof")),
        "foundation_details": _str_or_join(row.get("FoundationDetails")),
        "list_office_name": _str_or_join(row.get("ListOfficeName"), 2000),
        "list_office_key": _str_or_join(row.get("ListOfficeKey")),
        # AMPRE is TRREB/PropTx — always fill Data source when the feed omits it.
        "origin_system_name": _str_or_join(row.get("OriginatingSystemName"), 2000)
        or "Toronto Regional Real Estate Board",
        "list_aor": _str_or_join(row.get("ListAOR"), 2000),
        "cooling": _str_or_join(row.get("Cooling")),
        "basement": _str_or_join(row.get("Basement")),
        "water_source": _str_or_join(row.get("WaterSource"))
        or _str_or_join(row.get("Water")),
        "sewer": _str_or_join(row.get("Sewer")),
        "fireplace_yn": _yn_bool(row.get("FireplaceYN")),
        "lot_size_dimensions": _str_or_join(row.get("LotSizeDimensions"), 2000)
        or _lot_dimensions(row),
        # Keep None when AMPRE omits remarks so we do not wipe a good DDF blurb.
        "public_remarks": (
            row.get("PublicRemarks")
            if row.get("PublicRemarks") not in (None, "")
            else None
        ),
        "original_entry_timestamp": _dt(row.get("OriginalEntryTimestamp")),
        "modification_timestamp": _dt(row.get("ModificationTimestamp")),
        "status_change_timestamp": _ampre_status_date(row),
    }
    mapped["board_property_type"] = mapped["property_sub_type"]
    # Only when the row carries them: a missing permission is not a "yes".
    if row.get("InternetAddressDisplayYN") is not None:
        mapped["board_hide_address"] = row["InternetAddressDisplayYN"] is False
    if row.get("InternetEntireListingDisplayYN") is not None:
        mapped["board_hide_listing"] = row["InternetEntireListingDisplayYN"] is False
    from mls.services.listing_classify import transaction_from_ampre

    txn = transaction_from_ampre(row.get("TransactionType"))
    if txn:
        mapped["txn_type"] = txn
        mapped["board_txn_type"] = txn
    washrooms = _map_washrooms_json(row) or map_trreb_washrooms(row)
    if washrooms is not None:
        mapped["washrooms_json"] = washrooms
    return mapped


def listing_is_stale_active(prop: Property, *, hours: int = STALE_ACTIVE_HOURS) -> bool:
    status = (prop.standard_status or "").strip().lower()
    if status != "active":
        return False
    mod = prop.modification_timestamp
    if mod is None:
        return True
    return timezone.now() - mod >= timedelta(hours=hours)


def listing_needs_ampre_overlay(prop: Property) -> bool:
    """True when detail still looks like a thin DDF snapshot."""
    if not ((prop.listing_id or "").strip() or (prop.listing_key or "").strip()):
        return False
    for field in OVERLAY_GAP_FIELDS:
        value = getattr(prop, field, None)
        if value is None:
            return True
        if isinstance(value, str) and not value.strip():
            return True
        if isinstance(value, (list, dict)) and not value:
            return True
    return False


def refresh_listing_from_ampre(prop: Property) -> Property | None:
    """
    Re-fetch one listing from AMPRE by ListingId / ListingKey and apply updates.

    Returns the saved property, or None when AMPRE has no row / is unavailable.
    AMPRE only carries TRREB/PropTx boards, so a miss says nothing about a
    listing from another board: it is left alone, and the nightly
    reconcile_ddf_listings (which checks DDF) retires listings that are gone.
    """
    keys = []
    for raw in (prop.listing_id, prop.listing_key):
        value = (raw or "").strip()
        if value and value not in keys:
            keys.append(value)
    if not keys:
        return None

    clauses = []
    for key in keys:
        safe = key.replace("'", "''")
        clauses.append(f"ListingId eq '{safe}'")
        clauses.append(f"ListingKey eq '{safe}'")
    filter_expression = " or ".join(clauses)

    fetch_kwargs = dict(
        filter_expression=filter_expression,
        top=5,
        max_rows=5,
        raw=True,
    )
    try:
        try:
            rows = fetch_property_page(
                select_fields=SELECT_FIELDS_EXTENDED,
                **fetch_kwargs,
            )
        except AmpreClientError as exc:
            msg = str(exc).lower()
            if "400" not in msg and "bad request" not in msg and "select" not in msg:
                raise
            logger.warning(
                "AMPRE refresh extended $select rejected for %s; retrying core: %s",
                prop.listing_key,
                exc,
            )
            rows = fetch_property_page(
                select_fields=SELECT_FIELDS_CORE,
                **fetch_kwargs,
            )
    except AmpreClientError as exc:
        logger.warning("AMPRE refresh skipped for %s: %s", prop.listing_key, exc)
        return None

    if not rows:
        return None

    row = rows[0]
    defaults = map_ampre_row(row)
    old_price = prop.list_price
    new_price = defaults.get("list_price")
    if (
        old_price is not None
        and new_price is not None
        and old_price != new_price
        and not defaults.get("previous_list_price")
    ):
        defaults["previous_list_price"] = old_price
        defaults["price_change_timestamp"] = (
            defaults.get("modification_timestamp") or timezone.now()
        )

    from mls.services.listing_events import (
        clear_reverted_sale,
        record_change,
        status_update_allowed,
        tracked_state,
    )
    from mls.services.listing_merge import (
        apply_primary,
        apply_supplement,
    )

    before = tracked_state(prop)
    # TRREB is the source board, so its status/price/timestamps are the most
    # current and move the row forward. Descriptive fields follow the shared
    # rule: DDF stays primary, AMPRE fills gaps and its TRREB-only facts.
    status_fields = (
        "standard_status",
        "list_price",
        "previous_list_price",
        "price_change_timestamp",
        "close_price",
        "close_date",
        "modification_timestamp",
        "status_change_timestamp",
    )
    # ...unless this record is older than the row's off-market status
    # (status precedence: mls/services/listing_events.py).
    if status_update_allowed(
        prop, defaults.get("standard_status"), defaults.get("modification_timestamp"), source="ampre"
    ):
        changed = apply_primary(prop, {k: defaults.get(k) for k in status_fields})
        # Not sold any more (a sale that fell through): drop the old sale.
        changed += clear_reverted_sale(prop, defaults)
        board_price = defaults.get("list_price")
    else:
        changed = []
        board_price = None
    changed += apply_supplement(
        prop,
        {k: v for k, v in defaults.items() if k not in status_fields},
    )
    from mls.services.listing_classify import classify_property, sync_board_rent

    changed += classify_property(prop)
    changed += sync_board_rent(prop, board_price)
    if changed:
        prop.save(update_fields=sorted(set(changed)))
        record_change(prop, before, source="ampre")
    # Room dimensions live on PropertyRooms — fill when DDF left rooms empty.
    try:
        from mls.services.ampre_rooms import refresh_property_rooms_from_ampre

        refresh_property_rooms_from_ampre(prop, only_if_empty=True)
    except Exception:
        logger.exception("AMPRE rooms backfill failed for %s", prop.listing_key)
    return prop


#: How long one listing waits before the detail page asks AMPRE again.
OVERLAY_RETRY_SECONDS = 6 * 60 * 60


def maybe_backfill_rooms_from_ampre(prop: Property) -> Property:
    """Fill empty Rooms from AMPRE PropertyRooms (throttled on detail views)."""
    if prop.rooms.exists():
        return prop
    from mls.services.ampre_media import is_trreb_property

    if not is_trreb_property(prop):
        return prop
    from django.core.cache import cache

    attempt_key = f"ampre-rooms-tried:{prop.pk}:{prop.listing_key or prop.listing_id or ''}"
    if not cache.add(attempt_key, 1, timeout=OVERLAY_RETRY_SECONDS):
        return prop
    try:
        from mls.services.ampre_rooms import refresh_property_rooms_from_ampre

        refresh_property_rooms_from_ampre(prop, only_if_empty=True)
    except Exception:
        logger.exception("AMPRE rooms backfill failed for %s", prop.listing_key)
    return prop


def maybe_refresh_stale_listing(prop: Property, *, force: bool = False) -> Property:
    """Overlay AMPRE when forced, stale Active, or thin DDF gaps remain.

    Runs inside the property detail request, so an unforced overlay is tried
    at most once per listing every OVERLAY_RETRY_SECONDS. Many listings never
    get the "gap" fields from any source; without this every single view of
    them waited on a live AMPRE call (30s timeout) that changed nothing.
    """
    if not force:
        from mls.services.ampre_media import is_trreb_property

        # AMPRE only has TRREB listings: other boards' rows never match.
        if not is_trreb_property(prop):
            return prop
    if force or listing_is_stale_active(prop) or listing_needs_ampre_overlay(prop):
        if force:
            refreshed = refresh_listing_from_ampre(prop) or prop
        else:
            from django.core.cache import cache

            attempt_key = (
                f"ampre-overlay-tried:{prop.pk}:{prop.listing_key or prop.listing_id or ''}"
            )
            if cache.add(attempt_key, 1, timeout=OVERLAY_RETRY_SECONDS):
                refreshed = refresh_listing_from_ampre(prop) or prop
            else:
                refreshed = prop
        return maybe_backfill_rooms_from_ampre(refreshed)
    return maybe_backfill_rooms_from_ampre(prop)

# Explicit alias for callers / management commands.
overlay_listing_from_ampre = refresh_listing_from_ampre


TRREB_MLS_NUMBER = re.compile(r"^[A-Z]\d{6,9}$")


def internet_display_allowed(row: dict) -> bool:
    """False for a live listing whose seller opted out of internet display."""
    status = str(row.get("StandardStatus") or "").strip().lower()
    return status != "active" or row.get("InternetEntireListingDisplayYN") is not False


MLS_LOOKUP_RETRY_SECONDS = 10 * 60


def import_searched_listing(text) -> None:
    """Someone searched an MLS number we may not have: fetch it from TRREB, so
    the search finds it at once. Any other text is ignored. Never raises."""
    from django.core.cache import cache

    key = str(text or "").strip().upper()
    if not TRREB_MLS_NUMBER.match(key):
        return
    try:
        if cache.add(f"mls-number-lookup:{key}", 1, MLS_LOOKUP_RETRY_SECONDS):
            import_listings_from_ampre([key])
    except Exception:  # the search itself must still answer
        logger.exception("MLS number lookup failed for %s", key)


def import_listings_from_ampre(keys, *, with_media: bool = True) -> list[Property]:
    """Save TRREB listings we don't have yet, straight from AMPRE.

    The Sold-below / Profitable rails list homes from AMPRE's sold history,
    and the full AMPRE import may not have saved them all. Without a local
    row their detail page says "not found" and their card has no brokerage.
    Keys already saved (as listing_key or listing_id) are left alone.
    Returns the rows created.
    """
    from django.db import IntegrityError
    from django.db.models import Q

    from mls.services.listing_merge import fetch_ampre_rows

    wanted = list(
        dict.fromkeys(
            str(k).strip().upper()
            for k in keys
            if k and TRREB_MLS_NUMBER.match(str(k).strip().upper())
        )
    )
    if not wanted:
        return []
    have: set[str] = set()
    for listing_key, listing_id in Property.objects.filter(
        Q(listing_key__in=wanted) | Q(listing_id__in=wanted)
    ).values_list("listing_key", "listing_id"):
        have.update(k for k in (listing_key, listing_id) if k)
    missing = [k for k in wanted if k not in have]
    if not missing:
        return []

    rows = fetch_ampre_rows(missing)
    created: list[Property] = []
    for key in missing:
        row = rows.get(key)
        if not row or not internet_display_allowed(row):
            continue
        values = map_ampre_row(row)
        values["standard_status"] = (values.get("standard_status") or "Closed")[:50]
        values["category_type"] = Property.DDF
        try:
            from mls.services.listing_classify import classify_property

            prop = Property(listing_key=key, **values)
            classify_property(prop)
            prop.save(force_insert=True)
        except IntegrityError:
            continue  # saved meanwhile by another request or the sync
        created.append(prop)
        from mls.services.listing_events import record_change

        record_change(prop, None, source="ampre")
        if with_media:
            try:
                from mls.services.ampre_media import refresh_property_media_from_ampre

                refresh_property_media_from_ampre(prop)
            except Exception:  # photos are optional; the row is what matters
                logger.exception("AMPRE media import failed for %s", key)
        try:
            from mls.services.ampre_rooms import refresh_property_rooms_from_ampre

            refresh_property_rooms_from_ampre(prop, only_if_empty=True)
        except Exception:
            logger.exception("AMPRE rooms import failed for %s", key)
    return created