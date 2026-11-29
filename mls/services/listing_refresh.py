"""
On-demand refresh of a single listing from AMPRE.

Used when the rolling DDF cache is stale (Celery not running, or a listing
left the Active-only DDF feed without a status write). Soft-fails so detail
pages still render from the local row.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone as dt_timezone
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
    "ListPrice",
    "OriginalListPrice",
    "ClosePrice",
    "CloseDate",
    "PreviousListPrice",
    "PriceChangeTimestamp",
    "UnparsedAddress",
    "City",
    "CityRegion",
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
    "TransactionType",
    "Cooling",
    "Basement",
    "WaterSource",
    "Sewer",
    "FireplaceYN",
    "LotSizeDimensions",
]

# Optional enrichment; on 400 we retry SELECT_FIELDS_CORE.
SELECT_FIELDS_EXTENDED = [
    *SELECT_FIELDS_CORE,
    "CoveredSpaces",
    "GarageType",
    "NumberOfKitchens",
]

# Local gaps that mean detail is still on a thin DDF snapshot.
# (washrooms_json is intentionally omitted — AMPRE Property rarely has it.)
OVERLAY_GAP_FIELDS = (
    "garages",
    "list_office_name",
    "original_list_price",
    "direction_faces",
    "cross_street",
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


def map_ampre_row(row: dict) -> dict:
    living = _dec(row.get("LivingArea"))
    living_min = _dec(row.get("LivingAreaMinimum"))
    living_max = _dec(row.get("LivingAreaMaximum"))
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
        "list_price": _dec(row.get("ListPrice")),
        "original_list_price": _dec(row.get("OriginalListPrice")),
        "close_price": _dec(row.get("ClosePrice")),
        "close_date": _date(row.get("CloseDate")),
        "previous_list_price": _dec(row.get("PreviousListPrice")),
        "price_change_timestamp": _dt(row.get("PriceChangeTimestamp")),
        "unparsed_address": _str_or_join(row.get("UnparsedAddress")),
        "city": _str_or_join(row.get("City")),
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
        "other_equipment": _str_or_join(row.get("OtherEquipment")),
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
        "tax_annual_amount": _dec(row.get("TaxAnnualAmount")),
        "association_fee": _dec(row.get("AssociationFee")),
        "association_fee_frequency": _str_or_join(row.get("AssociationFeeFrequency"), 50),
        "association_fee_includes": _str_or_join(row.get("AssociationFeeIncludes")),
        "parking_total": _int(row.get("ParkingTotal")),
        "parking_features": _str_or_join(row.get("ParkingFeatures")),
        "garages": _int(
            row.get("CoveredSpaces")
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
        "kitchens": _int(row.get("NumberOfKitchens")),
        "rooms_total": _int(row.get("RoomsTotal")),
        "direction_faces": _str_or_join(row.get("DirectionFaces"), 50),
        "cross_street": _str_or_join(row.get("CrossStreet")),
        "tax_legal_description": _str_or_join(row.get("TaxLegalDescription")),
        "laundry_features": _str_or_join(row.get("LaundryFeatures")),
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
        "cooling": _str_or_join(row.get("Cooling")),
        "basement": _str_or_join(row.get("Basement")),
        "water_source": _str_or_join(row.get("WaterSource")),
        "sewer": _str_or_join(row.get("Sewer")),
        "fireplace_yn": _yn_bool(row.get("FireplaceYN")),
        "lot_size_dimensions": _str_or_join(row.get("LotSizeDimensions"), 2000),
        # Keep None when AMPRE omits remarks so we do not wipe a good DDF blurb.
        "public_remarks": (
            row.get("PublicRemarks")
            if row.get("PublicRemarks") not in (None, "")
            else None
        ),
        "original_entry_timestamp": _dt(row.get("OriginalEntryTimestamp")),
        "modification_timestamp": _dt(row.get("ModificationTimestamp")),
        "status_change_timestamp": _dt(row.get("ModificationTimestamp")),
    }
    washrooms = _map_washrooms_json(row)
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
    When AMPRE has no match for a stale Active row, mark it Expired so the
    site stops advertising it as For Sale.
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
        # Gone from AMPRE too — treat as off-market rather than forever-Active.
        if listing_is_stale_active(prop):
            prop.standard_status = "Expired"
            prop.status_change_timestamp = timezone.now()
            prop.save(
                update_fields=["standard_status", "status_change_timestamp"]
            )
            return prop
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

    changed = []
    for field, value in defaults.items():
        if value is None:
            continue
        if getattr(prop, field, None) != value:
            setattr(prop, field, value)
            changed.append(field)
    if changed:
        prop.save(update_fields=changed)
    return prop


def maybe_refresh_stale_listing(prop: Property, *, force: bool = False) -> Property:
    """Overlay AMPRE when forced, stale Active, or thin DDF gaps remain."""
    if not force and not listing_is_stale_active(prop) and not listing_needs_ampre_overlay(prop):
        return prop
    return refresh_listing_from_ampre(prop) or prop


# Explicit alias for callers / management commands.
overlay_listing_from_ampre = refresh_listing_from_ampre
