"""
REALTOR.ca-aligned search + advanced filter schema for HomeAtlas.

Primary bar (always visible) + Filters panel (advanced). No Buy/Rent/Sold
page tabs — transaction type is a control inside search, like realtor.ca.
Reference: https://www.realtor.ca/map
"""

from __future__ import annotations

from typing import Any


# Sale price presets (CAD) — mirrors realtor.ca Min/Max Price lists.
_SALE_PRICE_STEPS = [
    25_000,
    50_000,
    75_000,
    100_000,
    125_000,
    150_000,
    175_000,
    200_000,
    225_000,
    250_000,
    275_000,
    300_000,
    325_000,
    350_000,
    375_000,
    400_000,
    425_000,
    450_000,
    475_000,
    500_000,
    550_000,
    600_000,
    650_000,
    700_000,
    750_000,
    800_000,
    850_000,
    900_000,
    950_000,
    1_000_000,
    1_100_000,
    1_200_000,
    1_300_000,
    1_400_000,
    1_500_000,
    1_600_000,
    1_700_000,
    1_800_000,
    1_900_000,
    2_000_000,
    2_500_000,
    3_000_000,
    4_000_000,
    5_000_000,
]

# Rent presets (CAD / month).
_RENT_PRICE_STEPS = [
    100,
    200,
    300,
    400,
    500,
    600,
    700,
    800,
    900,
    1_000,
    1_200,
    1_400,
    1_600,
    1_800,
    2_000,
    2_500,
    3_000,
    3_500,
    4_000,
    4_500,
    5_000,
    6_000,
    7_000,
    8_000,
    9_000,
    10_000,
]

_BED_BATH = [0, 1, 2, 3, 4, 5, 6]

_SQFT_STEPS = [
    500,
    750,
    1000,
    1250,
    1500,
    1750,
    2000,
    2250,
    2500,
    2750,
    3000,
    3500,
    4000,
    5000,
    7500,
]

_LAND_STEPS = [0, 25, 50, 75, 100, 150, 200, 250, 500, 1000]  # feet frontage / area band

_STOREYS = [1, 1.5, 2, 2.5, 3, 4]

_YEAR_BUILT = [
    2025,
    2020,
    2015,
    2010,
    2000,
    1990,
    1980,
    1970,
    1960,
    1950,
    1940,
    1920,
    1900,
]

_TAX_YEARLY = [
    1_000,
    2_000,
    3_000,
    4_000,
    5_000,
    6_000,
    7_500,
    10_000,
    15_000,
    20_000,
    30_000,
]

_MAINTENANCE_MONTHLY = [
    100,
    200,
    300,
    400,
    500,
    600,
    700,
    800,
    900,
    1_000,
    1_250,
    1_500,
    2_000,
    2_500,
    3_000,
]

_SOLD_WITHIN = [
    {"value": 7, "label": "7 days"},
    {"value": 14, "label": "14 days"},
    {"value": 30, "label": "30 days"},
    {"value": 90, "label": "90 days"},
    {"value": 180, "label": "6 months"},
    {"value": 365, "label": "1 year"},
]

# Building types → property_sub_type / structure filters (TREB-oriented).
BUILDING_TYPES = [
    {"value": "House", "label": "House", "params": {"property_type": "Detached,Semi-Detached"}},
    {"value": "Row / Townhouse", "label": "Row / Townhouse", "params": {"property_type": "Att/Row/Twnhouse,Townhouse,Townhome"}},
    {"value": "Apartment", "label": "Apartment", "params": {"property_type": "Condo Apt,Condo Apartment,Apartment"}},
    {"value": "Duplex", "label": "Duplex", "params": {"property_type": "Duplex"}},
    {"value": "Triplex", "label": "Triplex", "params": {"property_type": "Triplex"}},
    {"value": "Fourplex", "label": "Fourplex", "params": {"property_type": "Fourplex,Multiplex"}},
    {"value": "Mobile Home", "label": "Mobile / Manufactured", "params": {"keywords": "Mobile"}},
    {"value": "Other", "label": "Other", "params": {}},
]

PROPERTY_TYPE_GROUPS = [
    {"value": "", "label": "Any"},
    {"value": "residential", "label": "Residential"},
    {"value": "condo", "label": "Condo/Strata"},
    {"value": "vacant_land", "label": "Vacant Land"},
    {"value": "recreational", "label": "Recreational"},
    {"value": "multi_family", "label": "Multi Family"},
    {"value": "agriculture", "label": "Agriculture"},
    {"value": "parking", "label": "Parking"},
]

OWNERSHIP_OPTIONS = [
    {"value": "", "label": "Any"},
    {"value": "Freehold", "label": "Freehold"},
    {"value": "Condominium", "label": "Condominium"},
    {"value": "Leasehold", "label": "Leasehold"},
    {"value": "Timeshare", "label": "Timeshare"},
]

TRANSACTION_OPTIONS = [
    {"value": "sale", "label": "For sale", "params": {"transaction_type": "sale", "status_group": "active"}},
    {"value": "rent", "label": "For rent", "params": {"transaction_type": "rent", "status_group": "active"}},
    {"value": "sold", "label": "Sold", "params": {"transaction_type": "sale", "status_group": "sold"}},
    {"value": "precon", "label": "Preconstruction", "params": {"transaction_type": "precon"}},
    {"value": "assignment", "label": "Assignments", "params": {"transaction_type": "assignment"}},
]

# Level 2: HomeAtlas individual property types (multi-select via `home_type`).
# Preserves Detached, Semi-Detached, Townhome, and Condo as separate choices
# rather than collapsing the first three into Realtor.ca's "Residential".
HOME_TYPE_OPTIONS = [
    {"value": "detached", "label": "Detached", "realtor_group": "residential"},
    {"value": "semi", "label": "Semi-Detached", "realtor_group": "residential"},
    {"value": "townhouse", "label": "Townhome", "realtor_group": "residential"},
    {"value": "condo", "label": "Condo", "realtor_group": "condo"},
]

SUPPORTED_HOME_TYPE_VALUES = [opt["value"] for opt in HOME_TYPE_OPTIONS]

# Pre-construction uses the client's form vocabulary: "condo" reads as Condo
# Apartment and townhomes split into freehold / condo / stacked.
PRECON_HOME_TYPE_OPTIONS = [
    {"value": "detached", "label": "Detached", "realtor_group": "residential"},
    {"value": "semi", "label": "Semi-Detached", "realtor_group": "residential"},
    {"value": "townhouse", "label": "Townhome", "realtor_group": "residential"},
    {"value": "freehold_townhouse", "label": "Freehold Townhome", "realtor_group": "residential"},
    {"value": "condo_townhouse", "label": "Condo Townhome", "realtor_group": "residential"},
    {"value": "stacked_townhouse", "label": "Stacked Townhome", "realtor_group": "residential"},
    {"value": "condo", "label": "Condo Apartment", "realtor_group": "condo"},
]
PRECON_HOME_TYPE_VALUES = [opt["value"] for opt in PRECON_HOME_TYPE_OPTIONS]

_MLS_ONLY_SHEET_FIELDS = [
    "property_type_group",
    "lot_size_min",
    "lot_size_max",
    "listed_since",
    "structure_type",
    "stories_min",
    "stories_max",
    "common_interest",
    "association_fee_min",
    "association_fee_max",
    "tax_min",
    "tax_max",
    "year_built_min",
    "year_built_max",
    "events",
    "open_house_only",
    "sold_within_days",
]

# Two-level filter configuration (Transaction Type -> Property Type intersection).
# Every field listed here maps to a real backend-supported filter on Property,
# PreComProperty, or ListingSubmission.
_SALE_PROPERTY_TYPE_FILTERS: dict[str, list[str]] = {
    "detached": [
        "garages",
        "stories_min",
        "stories_max",
        "basement",
        "lot_size_min",
        "lot_size_max",
    ],
    "semi": [
        "garages",
        "stories_min",
        "stories_max",
        "basement",
        "lot_size_min",
        "lot_size_max",
    ],
    "townhouse": [
        "garages",
        "stories_min",
        "stories_max",
        "basement",
        "lot_size_min",
        "lot_size_max",
        "association_fee_min",
        "association_fee_max",
    ],
    "condo": [
        "garages",
        "association_fee_min",
        "association_fee_max",
    ],
}

_RENT_PROPERTY_TYPE_FILTERS: dict[str, list[str]] = {
    "detached": [
        "garages",
        "stories_min",
        "stories_max",
        "basement",
    ],
    "semi": [
        "garages",
        "stories_min",
        "stories_max",
        "basement",
    ],
    "townhouse": [
        "garages",
        "stories_min",
        "stories_max",
        "basement",
        "association_fee_min",
        "association_fee_max",
    ],
    "condo": [
        "garages",
        "association_fee_min",
        "association_fee_max",
    ],
}

_PRECON_PROPERTY_TYPE_FILTERS: dict[str, list[str]] = {
    "detached": [
        "garages",
        "lot_size_min",
        "lot_size_max",
        "stories_min",
        "stories_max",
        "basement",
    ],
    "semi": [
        "garages",
        "lot_size_min",
        "lot_size_max",
        "stories_min",
        "stories_max",
        "basement",
    ],
    "townhouse": [
        "garages",
        "lot_size_min",
        "lot_size_max",
        "stories_min",
        "stories_max",
        "basement",
        "association_fee_min",
        "association_fee_max",
    ],
    "condo": ["garages", "association_fee_min", "association_fee_max", "has_parking", "has_locker"],
}

# Townhome refinements share the townhome filters.
for _key in ("freehold_townhouse", "condo_townhouse", "stacked_townhouse"):
    _PRECON_PROPERTY_TYPE_FILTERS[_key] = list(_PRECON_PROPERTY_TYPE_FILTERS["townhouse"])
# The form asks every home type about parking; lockers come with condo ownership.
for _key, _fields in _PRECON_PROPERTY_TYPE_FILTERS.items():
    if "has_parking" not in _fields:
        _fields.append("has_parking")
for _key in ("condo_townhouse", "stacked_townhouse"):
    _PRECON_PROPERTY_TYPE_FILTERS[_key].append("has_locker")

_ASSIGNMENT_PROPERTY_TYPE_FILTERS: dict[str, list[str]] = {
    "detached": ["stories_min", "stories_max"],
    "semi": ["stories_min", "stories_max"],
    "townhouse": [
        "stories_min",
        "stories_max",
        "association_fee_min",
        "association_fee_max",
    ],
    "condo_townhouse": [
        "stories_min",
        "stories_max",
        "association_fee_min",
        "association_fee_max",
    ],
    "condo": ["association_fee_min", "association_fee_max"],
    "multiplex": ["stories_min", "stories_max"],
}

# Mirrors the public assignment form (components/sell/form.ts).
ASSIGNMENT_PROPERTY_TYPES = [
    "Detached home",
    "Semi-detached home",
    "Townhouse",
    "Condo apartment",
    "Condo townhouse",
    "Multiplex",
    "Vacant land",
    "Commercial",
    "Other",
]
ASSIGNMENT_OWNERSHIP_TITLES = ["Freehold", "Condo / Strata", "Leasehold", "Other"]
# Assignment home-type chips, one per form property type (vacant land and
# "Other" aside), keyed like the shared home types.
ASSIGNMENT_HOME_TYPE_OPTIONS = [
    {"value": "detached", "label": "Detached", "realtor_group": "residential"},
    {"value": "semi", "label": "Semi-Detached", "realtor_group": "residential"},
    {"value": "townhouse", "label": "Townhouse", "realtor_group": "residential"},
    {"value": "condo_townhouse", "label": "Condo Townhouse", "realtor_group": "residential"},
    {"value": "condo", "label": "Condo Apartment", "realtor_group": "condo"},
    {"value": "multiplex", "label": "Multiplex", "realtor_group": "residential"},
    {"value": "land", "label": "Vacant Land", "realtor_group": "land"},
    {"value": "commercial", "label": "Commercial", "realtor_group": "commercial"},
]
ASSIGNMENT_HOME_TYPE_VALUES = [opt["value"] for opt in ASSIGNMENT_HOME_TYPE_OPTIONS]

_PRECON_OWNERSHIP_TITLES = ["Freehold", "Condominium", "Leasehold", "POTL"]

_BASEMENT_OPTIONS = [
    {"value": None, "label": "Any"},
    {"value": "yes", "label": "Has basement"},
    {"value": "finished", "label": "Finished"},
    {"value": "unfinished", "label": "Unfinished"},
    {"value": "walkout", "label": "Walk-out"},
    {"value": "none", "label": "No basement"},
]

_OCCUPANCY_YEARS = list(range(2025, 2034))

_SALES_STAGE_OPTIONS = [
    {"value": None, "label": "Any"},
    {"value": "coming_soon", "label": "Coming Soon"},
    {"value": "registering_now", "label": "Registering Now"},
    {"value": "vip_release", "label": "VIP Launch"},
    {"value": "now_selling", "label": "Now Selling"},
    {"value": "under_construction", "label": "Under Construction"},
    {"value": "move_in_ready", "label": "Move-in Ready"},
    {"value": "sold_out", "label": "Sold Out"},
]

SORT_OPTIONS = [
    {"value": "newest", "label": "Newest"},
    {"value": "price_asc", "label": "Price (low to high)"},
    {"value": "price_desc", "label": "Price (high to low)"},
    {"value": "beds_desc", "label": "Bedrooms"},
    {"value": "sqft_desc", "label": "Square footage"},
]


def _num_options(steps: list, *, include_any: bool = True) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if include_any:
        out.append({"value": None, "label": "Any"})
    for n in steps:
        out.append({"value": n, "label": f"{n}+" if include_any else str(n)})
    return out


def _price_options(steps: list[int], *, prefix: str = "$") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"value": None, "label": "No min"}]
    for n in steps:
        label = f"{prefix}{n:,}"
        out.append({"value": n, "label": label})
    out.append({"value": None, "label": "No max", "role": "max_sentinel"})
    return out


def get_search_filters_schema() -> dict[str, Any]:
    """Payload for FE to render primary bar + Filters panel (no status tabs)."""
    from mls.services.listing_search import FILTER_GROUPS

    return {
        "version": 5,
        # MLS (sale / rent / sold) filter groups and the home types each
        # belongs to; option counts come from GET /properties/facets/?v=2.
        "mls_filter_groups": [
            {
                "key": group.key,
                "params": list(group.params),
                "applies_to": list(group.applies_to) if group.applies_to else None,
            }
            for group in FILTER_GROUPS.values()
        ],
        "mls_options": {
            "storeys": [
                {"value": "1", "label": "Bungalow (1)"},
                {"value": "1.5", "label": "1.5 storey"},
                {"value": "2", "label": "2 storey"},
                {"value": "2.5", "label": "2.5 storey"},
                {"value": "3+", "label": "3+ storey"},
                {"value": "split", "label": "Split level"},
            ],
            "unit_floor": [
                {"value": "1-5", "label": "Floors 1-5"},
                {"value": "6-10", "label": "Floors 6-10"},
                {"value": "11-20", "label": "Floors 11-20"},
                {"value": "21-30", "label": "Floors 21-30"},
                {"value": "31+", "label": "Floor 31+"},
                {"value": "ph", "label": "Penthouse"},
            ],
            "units": [
                {"value": "2", "label": "Duplex (2)"},
                {"value": "3", "label": "Triplex (3)"},
                {"value": "4", "label": "Fourplex (4)"},
                {"value": "5+", "label": "5+ units"},
            ],
            "lot_acres": [
                {"value": "0-1", "label": "Under 1 acre"},
                {"value": "1-5", "label": "1-5 acres"},
                {"value": "5-10", "label": "5-10 acres"},
                {"value": "10-50", "label": "10-50 acres"},
                {"value": "50+", "label": "50+ acres"},
            ],
            # Home types the MLS search offers; commercial shows only when picked.
            "home_types": ["detached", "semi", "townhouse", "condo", "multiplex", "land", "commercial"],
        },
        "reference": "https://www.realtor.ca/map",
        "property_types": HOME_TYPE_OPTIONS,
        "ui": {
            "keep_existing_layout": True,
            "eliminate_tabs": True,
            "notes": (
                "Keep the current search layout. Only remove Buy/Rent tabs and "
                "the secondary For Sale / For Lease / Sold (etc.) tab strip on "
                "the listings/map search UI. Do NOT hide homepage Explore by "
                "Property Type. Two-level categorization: Level 1 Transaction "
                "Type (sale|rent|sold|precon|assignment) -> Level 2 multi-select "
                "Property Type (home_type: detached|semi|townhouse|condo). "
                "precon queries PreComProperty; assignment queries approved "
                "assignment submissions. Compute visible sheet filters as "
                "common_filters U Intersection(property_type_filters[t]) for "
                "selected home_type values (or common_filters alone when none "
                "selected). Save Search persists transaction_type (including "
                "precon/assignment) and home_type in filters_json."
            ),
            "remove": [
                "Buy tab (listings search only)",
                "Rent tab (listings search only)",
                "For Sale tab",
                "For Lease / For Rent secondary tab",
                "Sold / status tab strip under search",
            ],
            "keep": [
                "Homepage Explore by Property Type section",
            ],
            "sold_login_required": True,
            "sold_gate_notes": (
                "Sold / closed / delisted (expired, withdrawn, terminated) data "
                "requires login. Anonymous sold filter requests return an empty "
                "locked stub (sold_locked=true, count=0). Sold detail/history/"
                "comparables/trends redact VOW fields and set access=login_required. "
                "FE must hide sold UI and show Sign in for those surfaces."
            ),
            "primary_controls": [
                "transaction_type (dropdown)",
                "home_type (multi-select dropdown)",
                "price_min (dropdown)",
                "price_max (dropdown)",
                "bedrooms (dropdown)",
                "bathrooms (dropdown)",
            ],
            "home_type": {
                "param": "home_type",
                "multi_select": True,
                "encoding": "repeatable_or_csv",
                "options": HOME_TYPE_OPTIONS,
            },
        },
        "primary_bar": [
            {
                "id": "search",
                "type": "search",
                "param": "search",
                "placeholder": "City, Neighbourhood, Address or MLS® number",
            },
            {
                "id": "transaction_type",
                "type": "select",
                "param": "transaction_type",
                "label": "Transaction Type",
                "options": TRANSACTION_OPTIONS,
                "default": "sale",
            },
            {
                "id": "home_type",
                "type": "multi_select",
                "param": "home_type",
                "label": "Property Type",
                "options": HOME_TYPE_OPTIONS,
                "default": [],
            },
            {
                "id": "price_min",
                "type": "select",
                "param": "price_min",
                "label": "Min Price",
                "options_key": "price",
                "options_by_transaction": {
                    "sale": "price_sale",
                    "sold": "price_sale",
                    "rent": "price_rent",
                    "precon": "price_sale",
                    "assignment": "price_sale",
                },
            },
            {
                "id": "price_max",
                "type": "select",
                "param": "price_max",
                "label": "Max Price",
                "options_key": "price",
                "options_by_transaction": {
                    "sale": "price_sale",
                    "sold": "price_sale",
                    "rent": "price_rent",
                    "precon": "price_sale",
                    "assignment": "price_sale",
                },
            },
            {
                "id": "bedrooms",
                "type": "select",
                "param": "bedrooms",
                "label": "Beds",
                "options": _num_options(_BED_BATH),
            },
            {
                "id": "bathrooms",
                "type": "select",
                "param": "bathrooms",
                "label": "Baths",
                "options": _num_options(_BED_BATH),
            },
            {"id": "search_submit", "type": "button", "label": "Search"},
            {"id": "filters_open", "type": "button", "label": "Filters"},
            {"id": "save_search", "type": "button", "label": "Save Search"},
        ],
        "sheet_visibility_by_transaction": {
            "sale": {
                "show": [
                    "property_type_group",
                    "city",
                    "postal_code",
                    "building_area_min",
                    "building_area_max",
                    "lot_size_min",
                    "lot_size_max",
                    "listed_since",
                    "structure_type",
                    "stories_min",
                    "stories_max",
                    "garages",
                    "basement",
                    "common_interest",
                    "association_fee_min",
                    "association_fee_max",
                    "tax_min",
                    "tax_max",
                    "year_built_min",
                    "year_built_max",
                    "events",
                    "open_house_only",
                    "keywords",
                ],
                "hide": ["sold_within_days", "sales_stage", "developer_name", "precon_property"],
                "supported_property_types": list(SUPPORTED_HOME_TYPE_VALUES),
                "common_filters": [
                    "city",
                    "postal_code",
                    "building_area_min",
                    "building_area_max",
                    "year_built_min",
                    "year_built_max",
                    "listed_since",
                    "common_interest",
                    "tax_min",
                    "tax_max",
                    "events",
                    "open_house_only",
                    "keywords",
                ],
                "property_type_filters": _SALE_PROPERTY_TYPE_FILTERS,
                "price_options": "price_sale",
                "price_label": "Price",
                "property_type_applicable": True,
                "inventory_kind": "mls",
            },
            "rent": {
                "show": [
                    "property_type_group",
                    "city",
                    "postal_code",
                    "building_area_min",
                    "building_area_max",
                    "listed_since",
                    "structure_type",
                    "stories_min",
                    "stories_max",
                    "garages",
                    "basement",
                    "common_interest",
                    "association_fee_min",
                    "association_fee_max",
                    "year_built_min",
                    "year_built_max",
                    "events",
                    "open_house_only",
                    "keywords",
                ],
                "hide": [
                    "sold_within_days",
                    "tax_min",
                    "tax_max",
                    "lot_size_min",
                    "lot_size_max",
                    "sales_stage",
                    "developer_name",
                    "precon_property",
                ],
                "supported_property_types": list(SUPPORTED_HOME_TYPE_VALUES),
                "common_filters": [
                    "city",
                    "postal_code",
                    "building_area_min",
                    "building_area_max",
                    "year_built_min",
                    "year_built_max",
                    "listed_since",
                    "common_interest",
                    "events",
                    "open_house_only",
                    "keywords",
                ],
                "property_type_filters": _RENT_PROPERTY_TYPE_FILTERS,
                "price_options": "price_rent",
                "price_label": "Rent",
                "property_type_applicable": True,
                "inventory_kind": "mls",
            },
            "sold": {
                "show": [
                    "sold_within_days",
                    "property_type_group",
                    "city",
                    "postal_code",
                    "building_area_min",
                    "building_area_max",
                    "lot_size_min",
                    "lot_size_max",
                    "structure_type",
                    "stories_min",
                    "stories_max",
                    "garages",
                    "basement",
                    "common_interest",
                    "association_fee_min",
                    "association_fee_max",
                    "tax_min",
                    "tax_max",
                    "year_built_min",
                    "year_built_max",
                    "keywords",
                ],
                "hide": ["events", "open_house_only", "listed_since", "sales_stage", "developer_name", "precon_property"],
                "supported_property_types": list(SUPPORTED_HOME_TYPE_VALUES),
                "common_filters": [
                    "sold_within_days",
                    "city",
                    "postal_code",
                    "building_area_min",
                    "building_area_max",
                    "year_built_min",
                    "year_built_max",
                    "common_interest",
                    "tax_min",
                    "tax_max",
                    "keywords",
                ],
                "property_type_filters": _SALE_PROPERTY_TYPE_FILTERS,
                "price_options": "price_sale",
                "price_label": "Sold Price",
                "property_type_applicable": True,
                "inventory_kind": "mls",
            },
            "precon": {
                "show": [
                    "city",
                    "neighbourhood",
                    "building_area_min",
                    "building_area_max",
                    "garages",
                    "lot_size_min",
                    "lot_size_max",
                    "stories_min",
                    "stories_max",
                    "basement",
                    "association_fee_min",
                    "association_fee_max",
                    "sales_stage",
                    "developer_name",
                    "occupancy_year_min",
                    "occupancy_year_max",
                    "common_interest",
                    "keywords",
                    "has_parking",
                    "has_locker",
                ],
                "hide": [
                    *[
                        f
                        for f in _MLS_ONLY_SHEET_FIELDS
                        if f
                        not in {
                            "lot_size_min",
                            "lot_size_max",
                            "stories_min",
                            "stories_max",
                            "common_interest",
                            "association_fee_min",
                            "association_fee_max",
                        }
                    ],
                    "precon_property",
                    "builder_name",
                ],
                "property_type_applicable": True,
                "supported_property_types": list(PRECON_HOME_TYPE_VALUES),
                "property_type_options": PRECON_HOME_TYPE_OPTIONS,
                "common_filters": [
                    "city",
                    "neighbourhood",
                    "building_area_min",
                    "building_area_max",
                    "sales_stage",
                    "developer_name",
                    "occupancy_year_min",
                    "occupancy_year_max",
                    "common_interest",
                    "keywords",
                ],
                "property_type_filters": _PRECON_PROPERTY_TYPE_FILTERS,
                "price_options": "price_sale",
                "price_label": "Price",
                "inventory_kind": "precon",
            },
            "assignment": {
                "show": [
                    "city",
                    "postal_code",
                    "building_area_min",
                    "building_area_max",
                    "stories_min",
                    "stories_max",
                    "association_fee_min",
                    "association_fee_max",
                    "occupancy_year_min",
                    "occupancy_year_max",
                    "builder_name",
                    "has_parking",
                    "has_locker",
                    "precon_property",
                    "keywords",
                ],
                "hide": [
                    *[
                        f
                        for f in _MLS_ONLY_SHEET_FIELDS
                        if f
                        not in {
                            "stories_min",
                            "stories_max",
                            "association_fee_min",
                            "association_fee_max",
                        }
                    ],
                    "sales_stage",
                    "developer_name",
                    "neighbourhood",
                    "garages",
                    "basement",
                    # The assignment form no longer asks for ownership.
                    "common_interest",
                ],
                "property_type_applicable": True,
                "supported_property_types": list(ASSIGNMENT_HOME_TYPE_VALUES),
                "property_type_options": ASSIGNMENT_HOME_TYPE_OPTIONS,
                "common_filters": [
                    "city",
                    "postal_code",
                    "building_area_min",
                    "building_area_max",
                    "occupancy_year_min",
                    "occupancy_year_max",
                    "builder_name",
                    "precon_property",
                    "has_parking",
                    "has_locker",
                    "keywords",
                ],
                "property_type_filters": _ASSIGNMENT_PROPERTY_TYPE_FILTERS,
                "price_options": "price_sale",
                "price_label": "Asking Price",
                "inventory_kind": "assignment",
            },
        },
        "advanced_panel": {
            "title": "Filters",
            "market_toggle": [
                {"value": "residential", "label": "Residential"},
                {"value": "commercial", "label": "Commercial"},
            ],
            "sections": [
                {
                    "id": "location",
                    "fields": [
                        {
                            "id": "search",
                            "type": "search",
                            "param": "search",
                            "placeholder": "City, Neighbourhood, Address or MLS® number",
                        }
                    ],
                },
                {
                    "id": "transaction",
                    "label": "Transaction Type",
                    "fields": [
                        {
                            "id": "transaction_type",
                            "type": "radio",
                            "param": "transaction_type",
                            "options": TRANSACTION_OPTIONS,
                        },
                        {
                            "id": "sold_within_days",
                            "type": "select",
                            "param": "sold_within_days",
                            "label": "Sold in Last",
                            "visible_when": {"transaction_type": "sold"},
                            "options": [{"value": None, "label": "Any"}, *_SOLD_WITHIN],
                        },
                    ],
                },
                {
                    "id": "property",
                    "fields": [
                        {
                            "id": "property_type_group",
                            "type": "select",
                            "param": "property_type_group",
                            "label": "Property Type",
                            "options": PROPERTY_TYPE_GROUPS,
                        },
                        {
                            "id": "price_min",
                            "type": "select",
                            "param": "price_min",
                            "label": "Price",
                            "options_key": "price",
                        },
                        {
                            "id": "price_max",
                            "type": "select",
                            "param": "price_max",
                            "label": "Price",
                            "options_key": "price",
                        },
                        {
                            "id": "bedrooms",
                            "type": "select",
                            "param": "bedrooms",
                            "label": "Beds",
                            "options": _num_options(_BED_BATH),
                        },
                        {
                            "id": "bathrooms",
                            "type": "select",
                            "param": "bathrooms",
                            "label": "Baths",
                            "options": _num_options(_BED_BATH),
                        },
                        {
                            "id": "building_area_min",
                            "type": "select",
                            "param": "building_area_min",
                            "label": "Square Footage",
                            "options": [{"value": None, "label": "No min"}]
                            + [{"value": n, "label": f"{n:,}+"} for n in _SQFT_STEPS],
                        },
                        {
                            "id": "building_area_max",
                            "type": "select",
                            "param": "building_area_max",
                            "label": "Square Footage",
                            "options": [{"value": None, "label": "No max"}]
                            + [{"value": n, "label": f"{n:,}"} for n in _SQFT_STEPS],
                        },
                        {
                            "id": "lot_size_min",
                            "type": "select",
                            "param": "lot_size_min",
                            "label": "Land Size",
                            "options": [{"value": None, "label": "No min"}]
                            + [{"value": n, "label": str(n)} for n in _LAND_STEPS],
                        },
                        {
                            "id": "lot_size_max",
                            "type": "select",
                            "param": "lot_size_max",
                            "label": "Land Size",
                            "options": [{"value": None, "label": "No max"}]
                            + [{"value": n, "label": str(n)} for n in _LAND_STEPS],
                        },
                        {
                            "id": "listed_since",
                            "type": "date",
                            "param": "listed_since",
                            "label": "Listed Since",
                            "placeholder": "mm/dd/yyyy",
                        },
                        {
                            "id": "structure_type",
                            "type": "select",
                            "param": "building_type",
                            "label": "Building Type",
                            "options": [{"value": "", "label": "Any"}, *BUILDING_TYPES],
                        },
                        {
                            "id": "stories_min",
                            "type": "select",
                            "param": "stories_min",
                            "label": "Storeys",
                            "options": [{"value": None, "label": "No min"}]
                            + [{"value": n, "label": str(n)} for n in _STOREYS],
                        },
                        {
                            "id": "stories_max",
                            "type": "select",
                            "param": "stories_max",
                            "label": "Storeys",
                            "options": [{"value": None, "label": "No max"}]
                            + [{"value": n, "label": str(n)} for n in _STOREYS],
                        },
                        {
                            "id": "common_interest",
                            "type": "select",
                            "param": "common_interest",
                            "label": "Ownership/Title",
                            "options": OWNERSHIP_OPTIONS,
                        },
                        {
                            "id": "association_fee_min",
                            "type": "select",
                            "param": "association_fee_min",
                            "label": "Maintenance Fees - Monthly",
                            "options": [{"value": None, "label": "No min"}]
                            + [{"value": n, "label": f"${n:,}"} for n in _MAINTENANCE_MONTHLY],
                        },
                        {
                            "id": "association_fee_max",
                            "type": "select",
                            "param": "association_fee_max",
                            "label": "Maintenance Fees - Monthly",
                            "options": [{"value": None, "label": "No max"}]
                            + [{"value": n, "label": f"${n:,}"} for n in _MAINTENANCE_MONTHLY],
                        },
                        {
                            "id": "tax_min",
                            "type": "select",
                            "param": "tax_min",
                            "label": "Property Tax - Yearly",
                            "options": [{"value": None, "label": "No min"}]
                            + [{"value": n, "label": f"${n:,}"} for n in _TAX_YEARLY],
                        },
                        {
                            "id": "tax_max",
                            "type": "select",
                            "param": "tax_max",
                            "label": "Property Tax - Yearly",
                            "options": [{"value": None, "label": "No max"}]
                            + [{"value": n, "label": f"${n:,}"} for n in _TAX_YEARLY],
                        },
                        {
                            "id": "year_built_min",
                            "type": "select",
                            "param": "year_built_min",
                            "label": "Year Built",
                            "options": [{"value": None, "label": "No min"}]
                            + [{"value": n, "label": str(n)} for n in _YEAR_BUILT],
                        },
                        {
                            "id": "year_built_max",
                            "type": "select",
                            "param": "year_built_max",
                            "label": "Year Built",
                            "options": [{"value": None, "label": "No max"}]
                            + [{"value": n, "label": str(n)} for n in _YEAR_BUILT],
                        },
                        {
                            "id": "events",
                            "type": "select",
                            "param": "events",
                            "label": "Events",
                            "options": [
                                {"value": None, "label": "Any", "params": {}},
                                {
                                    "value": "open_house",
                                    "label": "Open houses only",
                                    "params": {"has_open_house": "1", "events": "open_house"},
                                },
                                {
                                    "value": "livestream",
                                    "label": "Livestreams only",
                                    "params": {"has_livestream": "1", "events": "livestream"},
                                },
                            ],
                            "note": (
                                "Sale/rent only. Sold hides this control. "
                                "If both has_open_house and has_livestream are "
                                "sent, livestream-only (stricter) wins."
                            ),
                        },
                        {
                            "id": "open_house_only",
                            "type": "checkbox",
                            "param": "open_house",
                            "label": "Open Houses Only",
                            "true_value": "1",
                        },
                        {
                            "id": "keywords",
                            "type": "text",
                            "param": "keywords",
                            "label": "Keywords",
                            "placeholder": "Waterfront, Garage, Pool…",
                        },
                        {
                            "id": "sales_stage",
                            "type": "select",
                            "param": "sales_stage",
                            "label": "Sales Stage",
                            "options": _SALES_STAGE_OPTIONS,
                            "visible_when": {"transaction_type": "precon"},
                        },
                        {
                            "id": "developer_name",
                            "type": "text",
                            "param": "developer_name",
                            "label": "Developer",
                            "placeholder": "Builder or developer name",
                            "visible_when": {"transaction_type": "precon"},
                        },
                        {
                            "id": "precon_property",
                            "type": "text",
                            "param": "precon_property",
                            "label": "Project ID",
                            "placeholder": "Linked preconstruction project id",
                            "visible_when": {"transaction_type": "assignment"},
                        },
                        {
                            "id": "neighbourhood",
                            "type": "text",
                            "param": "neighbourhood",
                            "label": "Neighbourhood",
                            "placeholder": "Neighbourhood",
                            "visible_when": {"transaction_type": "precon"},
                        },
                        {
                            "id": "occupancy_year_min",
                            "type": "select",
                            "param": "occupancy_year_min",
                            "label": "Occupancy From",
                            "options": [{"value": None, "label": "Any"}]
                            + [{"value": n, "label": str(n)} for n in _OCCUPANCY_YEARS],
                            "visible_when": {"transaction_type": ["precon", "assignment"]},
                        },
                        {
                            "id": "occupancy_year_max",
                            "type": "select",
                            "param": "occupancy_year_max",
                            "label": "Occupancy To",
                            "options": [{"value": None, "label": "Any"}]
                            + [{"value": n, "label": str(n)} for n in _OCCUPANCY_YEARS],
                            "visible_when": {"transaction_type": ["precon", "assignment"]},
                        },
                        {
                            "id": "builder_name",
                            "type": "text",
                            "param": "builder_name",
                            "label": "Builder",
                            "placeholder": "Builder name",
                            "visible_when": {"transaction_type": "assignment"},
                        },
                        {
                            "id": "has_parking",
                            "type": "checkbox",
                            "param": "has_parking",
                            "label": "Parking included",
                            "true_value": "1",
                            "visible_when": {"transaction_type": ["precon", "assignment"]},
                        },
                        {
                            "id": "has_locker",
                            "type": "checkbox",
                            "param": "has_locker",
                            "label": "Locker included",
                            "true_value": "1",
                            "visible_when": {"transaction_type": ["precon", "assignment"]},
                        },
                        {
                            "id": "basement",
                            "type": "multi_select",
                            "param": "basement",
                            "label": "Basement",
                            "options": _BASEMENT_OPTIONS,
                            "visible_when": {"transaction_type": "precon"},
                        },
                    ],
                },
            ],
            "actions": [
                {"id": "reset", "label": "Reset"},
                {"id": "search", "label": "Search"},
            ],
        },
        "option_sets": {
            "price_sale": _price_options(_SALE_PRICE_STEPS),
            "price_rent": _price_options(_RENT_PRICE_STEPS),
            "assignment_property_types": [
                {"value": v, "label": v} for v in ASSIGNMENT_PROPERTY_TYPES
            ],
            "assignment_ownership_titles": [
                {"value": v, "label": v} for v in ASSIGNMENT_OWNERSHIP_TITLES
            ],
            "precon_ownership_titles": [
                {"value": v, "label": v} for v in _PRECON_OWNERSHIP_TITLES
            ],
            "precon_basement": _BASEMENT_OPTIONS,
            "occupancy_years": [{"value": n, "label": str(n)} for n in _OCCUPANCY_YEARS],
        },
        "sort": SORT_OPTIONS,
        "query_param_map": {
            "transaction_type": "sale | rent | sold | precon | assignment",
            "status_group": "active | sold (set automatically from MLS sale/sold)",
            "sales_stage": "coming_soon|vip_release|now_selling|sold_out (precon)",
            "developer_name": "text (precon)",
            "neighbourhood": "text (precon)",
            "builder_name": "text (assignment)",
            "occupancy_year_min": "year (precon, assignment)",
            "occupancy_year_max": "year (precon, assignment)",
            "has_parking": "1 = parking included (assignment)",
            "has_locker": "1 = locker included (assignment)",
            "basement": "CSV, any of: yes|finished|unfinished|apartment|walkout|none (MLS and precon)",
            "precon_property": "PreComProperty id (assignment)",
            "exclude_stage": "CSV of sales_stage to drop (precon; default sold_out)",
            "price_min": "number",
            "price_max": "number",
            "bedrooms": "min beds",
            "bathrooms": "min baths",
            "building_area_min": "sqft min (effective living area)",
            "building_area_max": "sqft max",
            "lot_size_min": "number",
            "lot_size_max": "number",
            "listed_since": "YYYY-MM-DD",
            "property_type_group": "residential|condo|vacant_land|recreational|multi_family|agriculture|parking",
            "building_type": "House|Row / Townhouse|Apartment|…",
            "home_type": "repeatable or CSV: detached|semi|townhouse|condo (frontend-owned static options)",
            "property_type": "CSV of PropertySubType",
            "stories_min": "number",
            "stories_max": "number",
            "common_interest": "Freehold|Condominium|…",
            "association_fee_min": "monthly condo fee",
            "association_fee_max": "monthly condo fee",
            "tax_min": "yearly tax",
            "tax_max": "yearly tax",
            "year_built_min": "year",
            "year_built_max": "year",
            "open_house": "1 (upcoming open house; alias has_open_house)",
            "has_open_house": "1|true — upcoming open house",
            "has_livestream": (
                "1|true — upcoming open house with non-empty livestream_url; "
                "alias livestream=1; wins over has_open_house when both set"
            ),
            "keywords": "CSV or free text",
            "sold_within_days": "7|14|30|90|180|365",
            "search": "location / MLS text",
            "sort": "newest|price_asc|price_desc|…",
        },
    }


def visible_fields_for(
    transaction_type: str,
    home_types: list[str] | tuple[str, ...] | None = None,
    available_fields: list[str] | tuple[str, ...] | set[str] | None = None,
) -> list[str]:
    """Compute visible advanced-sheet fields for ``(transaction_type, home_types)``.

    Formula:
    - 0 selected property types: ``common_filters`` only.
    - 1 selected property type: ``common_filters U property_type_filters[t]``.
    - 2+ selected property types: ``common_filters U Intersection(property_type_filters[t])``.

    When ``available_fields`` (from ``/properties/facets/``) is given, fields
    with no data are dropped, so an empty inventory never shows dead filters.
    """
    schema = get_search_filters_schema()
    txn = (transaction_type or "sale").strip().lower()
    vis = schema["sheet_visibility_by_transaction"].get(
        txn, schema["sheet_visibility_by_transaction"]["sale"]
    )
    common: list[str] = list(vis.get("common_filters") or [])
    prop_map: dict[str, list[str]] = vis.get("property_type_filters") or {}

    selected = [
        str(ht).strip().lower()
        for ht in (home_types or [])
        if str(ht).strip().lower() in prop_map
    ]
    if not selected:
        fields = common
    else:
        intersected: set[str] = set(prop_map[selected[0]])
        for ht in selected[1:]:
            intersected &= set(prop_map[ht])

        # Preserve deterministic order from the first selected type.
        ordered_extra = [f for f in prop_map[selected[0]] if f in intersected and f not in common]
        fields = common + ordered_extra

    if available_fields is not None:
        allowed = set(available_fields)
        fields = [f for f in fields if f in allowed]
    return fields
