import re
from datetime import date

from mls.models import Property
from mls.services.ddf.converters import (
    safe_bool,
    safe_datetime,
    safe_decimal,
    safe_int,
    safe_list,
    safe_str,
)


_PROVINCE_CODES = {
    "alberta": "AB",
    "british columbia": "BC",
    "manitoba": "MB",
    "new brunswick": "NB",
    "newfoundland & labrador": "NL",
    "newfoundland and labrador": "NL",
    "northwest territories": "NT",
    "nova scotia": "NS",
    "nunavut": "NU",
    "ontario": "ON",
    "prince edward island": "PE",
    "quebec": "QC",
    "saskatchewan": "SK",
    "yukon": "YT",
}
_POSTAL_RE = re.compile(r"^([A-Za-z]\d[A-Za-z])\s*(\d[A-Za-z]\d)$")


def format_postal_code(value) -> str:
    """'L6X5E7' → 'L6X 5E7'. Anything that is not a Canadian code is kept."""
    text = safe_str(value)
    match = _POSTAL_RE.match(text)
    if not match:
        return text
    return f"{match.group(1)} {match.group(2)}".upper()


def _smart_title(text: str) -> str:
    """Title-case ALL-CAPS words ("ALBRIGHT"); leave mixed case (McDonald),
    numbered words (2ND) and short codes like directions (NW) alone."""
    if not text:
        return text
    return " ".join(
        word.capitalize()
        if word.isupper() and len(word) > 2 and not any(ch.isdigit() for ch in word)
        else word
        for word in text.split()
    )


def clean_city(value) -> str:
    """DDF City often carries the community: 'Brampton (Fletcher's Creek)'."""
    return re.sub(r"\s*\(.*\)\s*$", "", safe_str(value)).strip()


def build_full_address(data) -> str:
    """
    '222 Albright Road, Brampton, ON L6X 5E7' from DDF address parts.

    DDF UnparsedAddress is street-only and often upper-case ("222 ALBRIGHT
    ROAD"), unlike TRREB's full form, so cards and the detail heading looked
    different depending on which feed wrote the row.
    """
    number = safe_str(data.get("StreetNumber"))
    name = safe_str(data.get("StreetName"))
    if not (number and name):
        return _smart_title(safe_str(data.get("UnparsedAddress")))
    street = " ".join(
        part
        for part in (
            safe_str(data.get("StreetDirPrefix")),
            name,
            safe_str(data.get("StreetSuffix")),
            safe_str(data.get("StreetDirSuffix")),
        )
        if part
    )
    unit = safe_str(data.get("UnitNumber")).lstrip("#")
    line = f"{unit}-{number} {_smart_title(street)}" if unit else f"{number} {_smart_title(street)}"
    province_raw = safe_str(data.get("StateOrProvince"))
    province = _PROVINCE_CODES.get(province_raw.lower(), province_raw)
    tail = " ".join(p for p in (province, format_postal_code(data.get("PostalCode"))) if p)
    return ", ".join(p for p in (line, clean_city(data.get("City")), tail) if p)


def _year_from_approximate_age(raw) -> int | None:
    """RESO ApproximateAge is often age-in-years; convert to a calendar year."""
    age = safe_int(raw)
    if age is None or age < 0 or age >= 300:
        return None
    return date.today().year - age


def _year_from_remarks(remarks) -> int | None:
    """Parse '4-year-new' / 'built in 2022' from PublicRemarks when YearBuilt is blank."""
    text = safe_str(remarks)
    if not text:
        return None
    built_in = re.search(r"\bbuilt\s+in\s+(\d{4})\b", text, re.I)
    if built_in:
        year = int(built_in.group(1))
        current = date.today().year
        if 1800 <= year <= current + 1:
            return year
    age_new = re.search(r"(\d+)\s*[- ]?\s*year(?:s)?[ -]?new\b", text, re.I)
    if age_new:
        age = int(age_new.group(1))
        if 0 <= age < 300:
            return date.today().year - age
    return None


def _living_area_fields(data) -> dict:
    """Map LivingArea plus the min/max band DDF uses when exact sqft is absent."""
    living = safe_decimal(data.get("LivingArea"))
    living_min = safe_decimal(data.get("LivingAreaMinimum"))
    living_max = safe_decimal(data.get("LivingAreaMaximum"))
    if living is None and living_min is not None:
        living = living_min
    elif living is None and living_max is not None:
        living = living_max
    return {
        "living_area": living,
        "living_area_units": safe_str(data.get("LivingAreaUnits")),
        "living_area_source": safe_str(data.get("LivingAreaSource")),
        "living_area_minimum": living_min,
        "living_area_maximum": living_max,
    }


def _yn_bool(value) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"y", "yes", "true", "1"}:
        return True
    if text in {"n", "no", "false", "0"}:
        return False
    return safe_bool(value)


def _map_washrooms_json(data) -> list[dict]:
    """
    REALM Washroom Info table: count × pieces × level.

    Feeds vary: Washrooms[] array, or Bathroom* flat fields.
    """
    rows: list[dict] = []
    raw = data.get("Washrooms") or data.get("BathroomDetails") or []
    if isinstance(raw, dict):
        raw = [raw]
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            pieces = (
                safe_int(item.get("WashroomsPieces"))
                or safe_int(item.get("Pieces"))
                or safe_int(item.get("BathroomPieces"))
            )
            level = (
                safe_str(item.get("WashroomsLevel"))
                or safe_str(item.get("Level"))
                or safe_str(item.get("BathroomLevel"))
            )
            count = (
                safe_int(item.get("WashroomsNumberOf"))
                or safe_int(item.get("NumberOf"))
                or safe_int(item.get("Count"))
                or 1
            )
            if pieces is None and level is None:
                continue
            rows.append(
                {
                    "count": count or 1,
                    "pieces": pieces,
                    "level": level,
                }
            )
    return rows


def map_property_defaults(data):
    """
    Convert one raw DDF property dictionary into values understood
    by the Django Property model.

    This function does not save anything to the database.
    """
    return {
        # Category
        "category_type": Property.DDF,

        # Core property information
        "list_price": safe_decimal(data.get("ListPrice")),
        "original_list_price": safe_decimal(data.get("OriginalListPrice")),
        "property_sub_type": safe_str(data.get("PropertySubType")),
        "documents_available": safe_list(data.get("DocumentsAvailable")),
        "lease_amount": safe_decimal(data.get("LeaseAmount")),
        "lease_amount_frequency": safe_str(
            data.get("LeaseAmountFrequency")
        ),
        "business_type": safe_list(data.get("BusinessType")),
        "lease_per_unit": safe_str(data.get("LeasePerUnit")),
        "price_per_unit": safe_str(data.get("PricePerUnit")),
        "water_body_name": safe_str(data.get("WaterBodyName")),
        "view": safe_list(data.get("View")),
        "number_of_buildings": safe_int(data.get("NumberOfBuildings")),
        "number_of_units_total": safe_int(
            data.get("NumberOfUnitsTotal")
        ),

        # Lot and exterior
        "lot_features": safe_list(data.get("LotFeatures")),
        "lot_size_area": safe_decimal(data.get("LotSizeArea")),
        "lot_size_dimensions": safe_str(data.get("LotSizeDimensions")),
        "lot_size_units": safe_str(data.get("LotSizeUnits")),
        "pool_features": safe_list(data.get("PoolFeatures")),
        "road_surface_type": safe_list(data.get("RoadSurfaceType")),
        "current_use": safe_list(data.get("CurrentUse")),
        "possible_use": safe_list(data.get("PossibleUse")),
        "anchors_co_tenants": safe_str(data.get("AnchorsCoTenants")),
        "waterfront_features": safe_list(
            data.get("WaterfrontFeatures")
        ),
        "community_features": safe_list(data.get("CommunityFeatures")),
        "frontage_length_numeric": safe_decimal(
            data.get("FrontageLengthNumeric")
        ),
        "frontage_length_numeric_units": safe_str(
            data.get("FrontageLengthNumericUnits")
        ),
        "fencing": safe_list(data.get("Fencing")),

        # Equipment and features
        "appliances": safe_list(data.get("Appliances")),
        "other_equipment": safe_list(data.get("OtherEquipment")),
        "security_features": safe_list(data.get("SecurityFeatures")),
        # Inclusions = chattels text; InteriorFeatures = interior chips;
        # property_features (below) = REALM "Features" (Family Room, Fireplace).
        "inclusions": safe_str(data.get("Inclusions"))
        or safe_list(data.get("Inclusions")),
        "interior_features": safe_list(data.get("InteriorFeatures")),

        # Financial and association information
        "total_actual_rent": safe_decimal(data.get("TotalActualRent")),
        "existing_lease_type": safe_list(data.get("ExistingLeaseType")),
        "association_fee": safe_decimal(data.get("AssociationFee")),
        "association_fee_frequency": safe_str(
            data.get("AssociationFeeFrequency")
        ),
        "association_name": safe_str(data.get("AssociationName")),
        "association_fee_includes": safe_list(
            data.get("AssociationFeeIncludes")
        ),

        # Listing timestamps and status
        "original_entry_timestamp": safe_datetime(
            data.get("OriginalEntryTimestamp")
        ),
        "modification_timestamp": safe_datetime(
            data.get("ModificationTimestamp")
        ),
        "availability_date": safe_datetime(data.get("AvailabilityDate")),
        "listing_id": safe_str(data.get("ListingId")),
        "internet_entire_listing_display_yn": safe_bool(
            data.get("InternetEntireListingDisplayYN")
        ),
        "internet_address_display_yn": safe_bool(
            data.get("InternetAddressDisplayYN")
        ),
        "standard_status": safe_str(data.get("StandardStatus")),
        "status_change_timestamp": safe_datetime(
            data.get("StatusChangeTimestamp")
        ),
        "public_remarks": safe_str(data.get("PublicRemarks")),
        "listing_url": safe_str(data.get("ListingURL")),
        "origin_system_name": safe_str(data.get("OriginatingSystemName")),
        "photos_count": safe_int(data.get("PhotosCount")),
        "photos_change_timestamp": safe_datetime(
            data.get("PhotosChangeTimestamp")
        ),
        "common_interest": safe_str(data.get("CommonInterest")),
        "list_aor": safe_str(data.get("ListAOR")),
        "list_office_key": safe_str(data.get("ListOfficeKey")),
        "list_office_name": safe_str(data.get("ListOfficeName")),
        "colist_office_key": safe_str(data.get("CoListOfficeKey")),
        "list_agent_key": safe_str(data.get("ListAgentKey")),

        # Address and location
        "unparsed_address": build_full_address(data),
        "postal_code": format_postal_code(data.get("PostalCode")),
        "subdivision_name": safe_str(data.get("SubdivisionName")),
        "state_or_province": safe_str(data.get("StateOrProvince")),
        "street_dir_prefix": safe_str(data.get("StreetDirPrefix")),
        "street_dir_suffix": safe_str(data.get("StreetDirSuffix")),
        "street_name": safe_str(data.get("StreetName")),
        "street_number": safe_str(data.get("StreetNumber")),
        "street_suffix": safe_str(data.get("StreetSuffix")),
        "unit_number": safe_str(data.get("UnitNumber")),
        "country": safe_str(data.get("Country")),
        "city": safe_str(data.get("City")),
        "directions": safe_str(data.get("Directions")),
        "latitude": safe_decimal(data.get("Latitude")),
        "longitude": safe_decimal(data.get("Longitude")),
        "city_region": safe_str(data.get("CityRegion")),
        "map_coordinate_verified_yn": safe_bool(
            data.get("MapCoordinateVerifiedYN")
        ),
        "geocode_manual_yn": safe_bool(data.get("GeocodeManualYN")),

        # Building measurements
        "parking_total": safe_int(data.get("ParkingTotal")),
        "garages": safe_int(
            data.get("GarageSpaces")
            if data.get("GarageSpaces") is not None
            else data.get("CoveredSpaces")
        ),
        "garage_size": safe_str(data.get("GarageType"))
        or safe_list(data.get("GarageType")),
        "garage_yn": _yn_bool(data.get("GarageYN")),
        "open_parking_spaces": safe_int(
            data.get("OpenParkingSpaces")
            if data.get("OpenParkingSpaces") is not None
            else data.get("ParkingSpaces")
        ),
        "kitchens": safe_int(
            data.get("NumberOfKitchens")
            if data.get("NumberOfKitchens") is not None
            else data.get("KitchensTotalInteger")
        ),
        "rooms_total": safe_int(data.get("RoomsTotal")),
        "family_room_yn": _yn_bool(data.get("FamilyRoomYN")),
        "direction_faces": safe_str(data.get("DirectionFaces"))
        or safe_str(data.get("FrontageDirection")),
        "cross_street": safe_str(data.get("CrossStreet")),
        "tax_legal_description": safe_str(data.get("TaxLegalDescription"))
        or safe_str(data.get("LegalDescription")),
        "possession": safe_str(data.get("Possession"))
        or safe_str(data.get("PossessionDate"))
        or safe_str(data.get("PossessionRemarks")),
        "laundry_features": safe_list(data.get("LaundryFeatures"))
        or safe_str(data.get("LaundryLevel")),
        "locker": safe_str(data.get("Locker"))
        or safe_str(data.get("LockerLevel")),
        "link_yn": _yn_bool(data.get("LinkYN")),
        "property_features": safe_list(data.get("PropertyFeatures"))
        or safe_list(data.get("Features")),
        "washrooms_json": _map_washrooms_json(data),
        "year_built": safe_int(data.get("YearBuilt"))
        or _year_from_approximate_age(data.get("ApproximateAge"))
        or _year_from_approximate_age(data.get("PropertyAge"))
        or _year_from_remarks(data.get("PublicRemarks")),
        "bathrooms_partial": safe_int(data.get("BathroomsPartial")),
        "bathrooms_total_integer": safe_int(
            data.get("BathroomsTotalInteger")
        ),
        "bedrooms_total": safe_int(data.get("BedroomsTotal")),
        "building_area_total": safe_decimal(
            data.get("BuildingAreaTotal")
        ),
        "building_area_units": safe_str(data.get("BuildingAreaUnits")),
        "building_features": safe_list(data.get("BuildingFeatures")),

        # Finished and living area
        "above_grade_finished_area": safe_decimal(
            data.get("AboveGradeFinishedArea")
        ),
        "above_grade_finished_area_units": safe_str(
            data.get("AboveGradeFinishedAreaUnits")
        ),
        "above_grade_finished_area_source": safe_str(
            data.get("AboveGradeFinishedAreaSource")
        ),
        "below_grade_finished_area": safe_decimal(
            data.get("BelowGradeFinishedArea")
        ),
        "below_grade_finished_area_units": safe_str(
            data.get("BelowGradeFinishedAreaUnits")
        ),
        "below_grade_finished_area_source": safe_str(
            data.get("BelowGradeFinishedAreaSource")
        ),
        # TRREB/DDF often leave LivingArea null and only fill the min/max
        # band (e.g. 800–899). Persist the band and use the floor as the
        # displayable living_area so cards/Key Facts are not blank.
        **_living_area_fields(data),

        # Interior and construction
        "fireplaces_total": safe_int(data.get("FireplacesTotal")),
        "fireplace_yn": safe_bool(data.get("FireplaceYN")),
        "fireplace_features": safe_list(data.get("FireplaceFeatures")),
        "architectural_style": safe_list(
            data.get("ArchitecturalStyle")
        ),
        "heating": safe_list(data.get("Heating")),
        "foundation_details": safe_list(data.get("FoundationDetails")),
        "basement": safe_list(data.get("Basement")),
        "exterior_features": safe_list(data.get("ExteriorFeatures")),
        "flooring": safe_list(data.get("Flooring")),
        "parking_features": safe_list(data.get("ParkingFeatures")),
        "cooling": safe_list(data.get("Cooling")),
        "property_condition": safe_list(data.get("PropertyCondition")),
        "roof": safe_list(data.get("Roof")),
        "construction_materials": safe_list(
            data.get("ConstructionMaterials")
        ),
        "stories": safe_int(data.get("Stories"))
        or safe_int(data.get("StoriesTotal")),
        # Exact value (1.5 storeys); ``stories`` above is an integer column.
        "storeys": safe_decimal(data.get("Stories"))
        or safe_decimal(data.get("StoriesTotal")),
        "property_attached_yn": safe_bool(data.get("PropertyAttachedYN")),
        "accessibility_features": safe_list(
            data.get("AccessibilityFeatures")
        ),
        "bedrooms_above_grade": safe_int(
            data.get("BedroomsAboveGrade")
        ),
        "bedrooms_below_grade": safe_int(
            data.get("BedroomsBelowGrade")
        ),

        # Zoning and taxes
        "zoning": safe_str(data.get("Zoning")),
        "zoning_description": safe_str(data.get("ZoningDescription")),
        "tax_annual_amount": safe_decimal(data.get("TaxAnnualAmount")),
        "tax_block": safe_str(data.get("TaxBlock")),
        "tax_lot": safe_str(data.get("TaxLot")),
        "tax_year": safe_int(data.get("TaxYear")),

        # Structure and utilities
        "structure_type": safe_list(data.get("StructureType")),
        "parcel_number": safe_str(data.get("ParcelNumber")),
        "utilities": safe_list(data.get("Utilities")),
        "irrigation_source": safe_list(data.get("IrrigationSource")),
        "water_source": safe_list(data.get("WaterSource")),
        "sewer": safe_list(data.get("Sewer")),
        "electric": safe_list(data.get("Electric")),
    }