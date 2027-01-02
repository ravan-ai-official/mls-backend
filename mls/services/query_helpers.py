import hashlib
import json
import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from difflib import get_close_matches

from django.db.models import F, Q, Value
from django.db.models.functions import Coalesce, Replace, Trim, Upper
from django.utils import timezone


def bbox_q(lat_min, lat_max, lng_min, lng_max) -> Q:
    """Viewport filter on the raw DecimalFields.

    Casting latitude/longitude to float in SQL (the old approach) hid both
    columns from every index, so each map/bbox search scanned the whole table.
    Comparing the decimals directly is the same test and can use the
    (latitude, longitude) index. Raises ValueError on a bad number, like the
    float() calls it replaces.
    """
    try:
        bounds = [Decimal(str(float(value))) for value in (lat_min, lat_max, lng_min, lng_max)]
    except (InvalidOperation, TypeError) as error:
        raise ValueError(str(error)) from error
    return Q(
        latitude__gte=bounds[0],
        latitude__lte=bounds[1],
        longitude__gte=bounds[2],
        longitude__lte=bounds[3],
    )


MAP_FILTER_KEYS = {
    "price_min",
    "price_max",
    "bedrooms",
    "bathrooms",
    "city",
    "province",
    "postal_code",
    "property_type",
    "property_type_group",
    "building_type",
    "structure_type",
    "common_interest",
    "property_attached_yn",
    "status",
    "keywords",
    "search",
    "has_lease",
    "has_photos",
    "status_group",
    "modified_within_days",
    "parking_min",
    "garage",
    "transaction_type",
    "building_area_min",
    "building_area_max",
    "lot_size_min",
    "lot_size_max",
    "community_slug",
    "stories_min",
    "stories_max",
    "year_built_min",
    "year_built_max",
    "association_fee_min",
    "association_fee_max",
    "tax_min",
    "tax_max",
    "listed_since",
    "open_house",
    "has_open_house",
    "has_livestream",
    "livestream",
    "events",
    "openHouse",
    "hasOpenHouse",
    "hasLivestream",
    "sold_within_days",
    "sold_from",
    "sold_to",
    "garages_min",
    "basement",
}

def _iso_day(value):
    """A YYYY-MM-DD param as a date; None when missing or malformed."""
    from django.utils.dateparse import parse_date

    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return parse_date(text)
    except ValueError:
        return None


# REALTOR.ca Property Type group → TREB PropertySubType / keyword filters.
PROPERTY_TYPE_GROUP_FILTERS: dict[str, Q] = {
    "residential": (
        Q(property_sub_type__icontains="Detached")
        | Q(property_sub_type__icontains="Semi")
        | Q(property_sub_type__icontains="Town")
        | Q(property_sub_type__icontains="Att/Row")
        | Q(property_sub_type__icontains="Link")
        | Q(property_sub_type__icontains="Rural")
    ),
    "condo": (
        Q(property_sub_type__icontains="Condo")
        | Q(property_sub_type__icontains="Co-Op")
        | Q(property_sub_type__icontains="Coop")
        | Q(common_interest__icontains="Condo")
    ),
    "vacant_land": (
        Q(property_sub_type__icontains="Vacant")
        | Q(property_sub_type__icontains="Land")
        | Q(property_sub_type__icontains="Lot")
    ),
    "recreational": (
        Q(property_sub_type__icontains="Recreational")
        | Q(property_sub_type__icontains="Cottage")
        | Q(property_sub_type__icontains="Seasonal")
    ),
    "multi_family": (
        Q(property_sub_type__icontains="Multiplex")
        | Q(property_sub_type__icontains="Duplex")
        | Q(property_sub_type__icontains="Triplex")
        | Q(property_sub_type__icontains="Fourplex")
        | Q(property_sub_type__icontains="Multi")
    ),
    "agriculture": (
        Q(property_sub_type__icontains="Farm")
        | Q(property_sub_type__icontains="Agriculture")
    ),
    "parking": (
        Q(property_sub_type__icontains="Parking")
        | Q(property_sub_type__icontains="Locker")
    ),
}

BUILDING_TYPE_TO_SUBTYPES: dict[str, list[str]] = {
    "House": ["Detached", "Semi-Detached", "Semi Detached"],
    "Row / Townhouse": ["Att/Row/Twnhouse", "Townhouse", "Townhome", "Row/Townhouse"],
    "Apartment": ["Condo Apt", "Condo Apartment", "Apartment", "Condo"],
    "Duplex": ["Duplex"],
    "Triplex": ["Triplex"],
    "Fourplex": ["Fourplex", "Multiplex"],
}

# Short location / identity fields the search box matches. Long free text
# (public remarks, directions, zoning description, co-tenants, common
# interest) is left to the Keywords filter: an ILIKE over the remarks read
# the whole 10 GB table on every search and stalled the database.
SEARCH_TEXT_FIELDS = [
    "unparsed_address",
    "city",
    "postal_code",
    "listing_id",
    "listing_key",
    "street_name",
    "street_number",
    "unit_number",
    "subdivision_name",
    "property_sub_type",
    "list_aor",
    "zoning",
    "parcel_number",
    "water_body_name",
]
# The fields as ONE upper-cased text, plus the postal code without its space
# ("M5V2T6" finds "M5V 2T6"). Migration 0089 indexes exactly this expression
# with a trigram GIN index, so a substring search uses the index instead of
# scanning every row. Keep the two in step: a different expression here
# means no index.
SEARCH_BLOB_SEPARATOR = " | "


def search_blob_sql(table: str = "") -> str:
    prefix = f'"{table}".' if table else ""
    parts = [f"COALESCE({prefix}{field}, '')" for field in SEARCH_TEXT_FIELDS]
    parts.append(f"REPLACE(COALESCE({prefix}postal_code, ''), ' ', '')")
    return "UPPER(" + f" || '{SEARCH_BLOB_SEPARATOR}' || ".join(parts) + ")"


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_text_q(search_term: str) -> Q:
    """Rows whose search fields contain ``search_term`` (any case)."""
    from django.db.models import BooleanField
    from django.db.models.expressions import RawSQL

    pattern = "%" + _like_escape(search_term.strip().upper()) + "%"
    condition = RawSQL(
        search_blob_sql("mls_property") + " LIKE %s ESCAPE '\\'",
        (pattern,),
        output_field=BooleanField(),
    )
    return Q(condition)


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().lower())


def _normalize_postal(value: str) -> str:
    return re.sub(r"\s+", "", (value or "").strip().upper())


def _split_csv(value: str) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


# ``common_interest`` value for listings whose feed gives no ownership.
OWNERSHIP_UNSPECIFIED = "unspecified"


def common_interest_q(values) -> Q:
    """Any of the picked ownership values, including "unspecified" (blank)."""
    q = Q()
    for value in values:
        if value.lower() == OWNERSHIP_UNSPECIFIED:
            q |= Q(common_interest__isnull=True) | Q(common_interest="")
        else:
            q |= Q(common_interest__iexact=value)
    return q


# One-character keywords match too broadly in ILIKE. No count cap: every
# remaining term is applied, including past 30.
MIN_KEYWORD_LENGTH = 2


def keyword_terms(value: str) -> list[str]:
    """Comma-separated keywords for a description ILIKE.

    Blanks and terms shorter than ``MIN_KEYWORD_LENGTH`` are dropped.
    ``%`` and ``_`` are left as the user typed them. ``__icontains`` escapes
    both before they reach LIKE, so they match literally.
    """
    return [term for term in _split_csv(value or "") if len(term) >= MIN_KEYWORD_LENGTH]


# Towns TRREB files as communities (CityRegion) of a larger city, while CREA
# DDF may use the town as the city: TRREB sells "Stoney Creek" homes as city
# "Hamilton", community "Stoney Creek" (or "Stoney Creek Mountain"), and
# Beamsville as "Lincoln", "982 - Beamsville". Sold data comes only from
# TRREB, so without this a town's active listings matched but its sales did
# not. lower-case name -> (parent city, text its community name contains).
# Used by every city filter, the /communities list (mls/site_communities.py)
# and the sold sync (which fetches the parent city).
TOWNS_WITHIN_CITIES: dict[str, tuple[str, str]] = {
    "bolton": ("Caledon", "Bolton"),
    "stoney creek": ("Hamilton", "Stoney Creek"),
    "binbrook": ("Hamilton", "Binbrook"),
    "mount hope": ("Hamilton", "Mount Hope"),
    "ancaster": ("Hamilton", "Ancaster"),
    "dundas": ("Hamilton", "Dundas"),
    "flamborough": ("Hamilton", "Flamborough"),
    "waterdown": ("Hamilton", "Waterdown"),
    "beamsville": ("Lincoln", "Beamsville"),
    "caledonia": ("Haldimand", "Caledonia"),
    "paris": ("Brant", "Paris"),
}

# Towns TRREB files under their parent with only a generic community: its
# Caledonia sales read city "Haldimand", community "Haldimand". The postal
# area (FSA) is what tells them apart. lower-case town -> FSA prefixes.
TOWN_POSTAL_PREFIXES: dict[str, tuple[str, ...]] = {
    "caledonia": ("N3W",),
}

# Cities TRREB files by neighbourhood, naming the city only as the county:
# Ottawa's sales read City "Kanata" / "Barrhaven", CountyOrParish "Ottawa".
# lower-case county -> the city. The sold sync fetches them by county and
# the AMPRE mapper stores them as "Ottawa (Kanata)", like "Brampton (Central Park)".
CITIES_BY_COUNTY: dict[str, str] = {
    "ottawa": "Ottawa",
}


def city_match_q(city: str) -> Q:
    """A city and its neighbourhood-qualified variants.

    DDF stores most listings as "Toronto (Annex)" or "Oakville (CO Central)",
    so an exact match on "Toronto" found 6 of its ~2,500 listings. The
    parenthesised prefix keeps "Richmond Hill" from matching "Richmond".
    """
    city = (city or "").strip()
    town = TOWNS_WITHIN_CITIES.get(city.lower())
    if town:
        # The town under its own name (DDF's "Stoney Creek") or as a community
        # of its parent city (TRREB's Hamilton / "Stoney Creek Mountain", DDF's
        # "Caledon (Bolton West)").
        parent, community = town
        named = Q(city_region__icontains=community) | Q(city__icontains=f"({community}")
        for prefix in TOWN_POSTAL_PREFIXES.get(city.lower(), ()):
            named |= Q(postal_code__istartswith=prefix)
        in_parent = (_base_city_q(parent) | Q(city__istartswith=f"{parent} (")) & named
        return in_parent | _base_city_q(city) | Q(city__istartswith=f"{city} (")
    # TRREB also codes cities by district or part of town: "Toronto C01",
    # "Toronto W05", "London East". Those belong to the city too; without them
    # "Toronto" counted barely half its listings. The prefix test can use the
    # city index; the regex then keeps "Richmond Hill" out of "Richmond".
    # "Clarington (Courtice)" is a city and its community. DDF writes it that
    # way; AMPRE writes city "Clarington" with CityRegion "Courtice". Match both.
    qualified = re.match(r"^(.+?)\s*\((.+)\)$", city)
    if qualified:
        base, community = qualified.group(1).strip(), qualified.group(2).strip()
        return Q(city__iexact=city) | (_base_city_q(base) & Q(city_region__iexact=community))
    q = _base_city_q(city) | Q(city__istartswith=f"{city} (")
    if city and not _is_city_name(city):
        # A community on its own ("Courtice"): its listings under either spelling.
        q |= Q(city__iendswith=f"({city})") | Q(city_region__iexact=city)
    return q


def _is_city_name(name: str) -> bool:
    """True when listings use this name as their city ("Toronto"), so it is
    not read as a community (CityRegion) of some other city."""
    from django.core.cache import cache

    from mls.models import Property

    # A region search sends a hundred cities or more, each needing this
    # answer; it rarely changes, so ask the database once a day per name.
    key = f"is-city-name:v1:{re.sub(r'[^a-z0-9]+', '-', name.strip().lower())[:180]}"
    cached = cache.get(key)
    if cached is not None:
        return bool(cached)
    found = Property.objects.filter(Q(city__iexact=name) | Q(city__istartswith=f"{name} (")).exists()
    cache.set(key, int(found), 24 * 60 * 60)
    return found


def _base_city_q(city: str) -> Q:
    """The city itself and its TRREB district spellings ("Toronto C01")."""
    district = rf"^{re.escape(city)} ({_district_pattern(city)})( \(.*\))?$"
    return Q(city__iexact=city) | (Q(city__istartswith=f"{city} ") & Q(city__iregex=district))


# District codes TRREB appends to a city name: "Toronto C01", "Toronto W05".
_DISTRICT_CODE = r"[A-Za-z]{1,2}[0-9]{1,2}"
# Cities the board also splits by part of town ("London East"). Kept to a
# list: elsewhere "Perth East" or "Huron East" is its own municipality.
_PART_OF_TOWN = r"east|west|north|south|central"
_PART_OF_TOWN_CITIES = {"london"}


def _district_pattern(city: str) -> str:
    if city.strip().lower() in _PART_OF_TOWN_CITIES:
        return f"{_DISTRICT_CODE}|{_PART_OF_TOWN}"
    return _DISTRICT_CODE


def city_base_name(raw: str) -> str:
    """The city a catalogue spelling belongs to.

    'Toronto (Annex)' → 'Toronto', 'Toronto C01' → 'Toronto',
    'London East' → 'London'. Anything else is returned trimmed.
    """
    value = (raw or "").strip()
    if " (" in value:
        value = value.split(" (", 1)[0].strip()
    match = re.match(rf"^(.+?)\s+({_DISTRICT_CODE}|{_PART_OF_TOWN})$", value, re.IGNORECASE)
    if match:
        base, suffix = match.group(1).strip(), match.group(2)
        if re.fullmatch(_DISTRICT_CODE, suffix) or base.lower() in _PART_OF_TOWN_CITIES:
            return base
    return value


def with_rent_amount(qs):
    """Annotate ``rent_amount``: the monthly rent, wherever the feed put it.

    DDF rentals carry it in ``total_actual_rent`` (1,172 of 1,215 rows at the
    time of writing); a few use ``lease_amount``. None have a ``list_price``.
    Idempotent, so every filter stage can call it safely.
    """
    if "rent_amount" in qs.query.annotations:
        return qs
    return qs.annotate(rent_amount=Coalesce("lease_amount", "total_actual_rent"))


# Homepage Luxury tile / search: living area must be *more than* this (not a price floor).
LUXURY_MIN_SQFT = 3500
# Luxury also requires a detached house with this many garage/parking spaces.
LUXURY_MIN_GARAGES = 2


def with_effective_sqft(qs, annotation_name: str = "effective_sqft"):
    """Living size: above-grade → living_area → building_area_total.

    Matches how featured rails and property cards resolve sqft. Idempotent.
    """
    if annotation_name in qs.query.annotations:
        return qs
    return qs.annotate(
        **{
            annotation_name: Coalesce(
                "above_grade_finished_area",
                "living_area",
                "building_area_total",
            )
        }
    )


def luxury_sqft_q(annotation_name: str = "effective_sqft") -> Q:
    """Q for Luxury size only: effective living area strictly greater than ``LUXURY_MIN_SQFT``."""
    return Q(**{f"{annotation_name}__gt": LUXURY_MIN_SQFT})


def price_field_for(qs, params):
    """The field price filters and price sorting use: rent for Rent, else list price."""
    if params.get("transaction_type") == "rent":
        return with_rent_amount(qs), "rent_amount"
    return qs, "list_price"


def cities_match_q(cities) -> Q:
    q = Q()
    for city in cities:
        q |= city_match_q(city)
    return q


# Feed status words per status group. Shared by the `status_group` filter and
# the facets endpoint's grouped counts, so a tab count always matches the
# result set its link returns. Statuses outside every group (junk or test rows)
# are deliberately unreachable through a group.
STATUS_GROUPS: dict[str, set[str]] = {
    "active": {"active", "a", "active under contract", "coming soon", "pending"},
    "sold": {"sold", "closed", "leased", "rented"},
    "de-listed": {
        "delisted",
        "de-listed",
        "expired",
        "terminated",
        "suspended",
        "cancelled",
        "canceled",
        "withdrawn",
        "hold",
        "off market",
    },
}


def viewer_can_see_delisted(user) -> bool:
    """Expired / withdrawn / terminated rows need the same access as sold ones."""
    from mls.services.sold_access import viewer_can_view_sold

    return viewer_can_view_sold(user)


def is_delisted_status(value: str | None) -> bool:
    if not value:
        return False
    return value.strip().lower() in STATUS_GROUPS["de-listed"]


def delisted_status_q() -> Q:
    q = Q()
    for status_value in STATUS_GROUPS["de-listed"]:
        q |= Q(standard_status__iexact=status_value)
    return q


def _sanitize_status_group_for_viewer(
    raw_value: str | None, *, allow_delisted: bool
) -> tuple[str | None, bool]:
    """Strip ``de-listed`` for public viewers.

    Returns ``(sanitized_csv_or_none, force_empty)``. ``force_empty`` is True when
    the only requested group was de-listed and the viewer cannot see it.
    """
    groups = [item.strip() for item in _split_csv(raw_value or "") if item.strip()]
    if not groups:
        return None, False
    if allow_delisted:
        return ",".join(groups), False
    kept = [group for group in groups if group.lower() != "de-listed"]
    if not kept:
        return None, True
    return ",".join(kept), False


def _build_status_group_q(raw_value: str | None):
    groups = {item.strip().lower() for item in _split_csv(raw_value or "")}
    if not groups:
        return None

    q = Q()
    for group in groups:
        statuses = STATUS_GROUPS.get(group)
        if not statuses:
            continue
        for status_value in statuses:
            q |= Q(standard_status__iexact=status_value)
    return q


def _apply_status_filters(qs, params, *, allow_delisted: bool = False):
    """Apply ``status`` / ``standard_status`` / ``status_group`` with delisted gating."""
    # Copies of a home listed on another board (see services/cross_listings)
    # are never shown; the kept row stands for the home.
    # Withheld: the seller does not allow the listing online.
    qs = qs.exclude(standard_status__in=("Duplicate", "Withheld"))
    exact_status = (params.get("status") or params.get("standard_status") or "").strip()
    if exact_status:
        if not allow_delisted and is_delisted_status(exact_status):
            return qs.none()
        # Preserve prior behavior: ``status`` and ``standard_status`` both exact-match.
        if params.get("status"):
            qs = qs.filter(standard_status=params.get("status").strip())
        if params.get("standard_status"):
            qs = qs.filter(standard_status=params.get("standard_status"))

    sanitized_group, force_empty = _sanitize_status_group_for_viewer(
        params.get("status_group"), allow_delisted=allow_delisted
    )
    if force_empty:
        return qs.none()
    status_group_q = _build_status_group_q(sanitized_group)
    if status_group_q is not None:
        qs = qs.filter(status_group_q)
    elif not exact_status and not allow_delisted:
        qs = qs.exclude(delisted_status_q())
    return qs


# An MLS number as boards write it: TRREB "C12594932", other boards "40712345"
# or "H4201234". Never a street number, postal code or word.
MLS_NUMBER_RE = re.compile(r"^[A-Za-z]{0,2}\d{6,}$")


def looks_like_mls_number(term: str) -> bool:
    return bool(MLS_NUMBER_RE.match((term or "").strip()))


def _build_search_q(search_term: str) -> Q:
    term = (search_term or "").strip()
    if looks_like_mls_number(term):
        # Exact match on the indexed UPPER(listing_id) / UPPER(listing_key):
        # the contains-search below reads every row's remarks (seconds).
        return Q(listing_id__iexact=term) | Q(listing_key__iexact=term)
    # One indexed substring match. It covers the old postal_code exact
    # matches too: the text holds the code with and without its space.
    return search_text_q(term)


def _candidate_cities(base_qs, hint: str, limit: int = 8) -> list[str]:
    normalized_hint = _normalize_text(hint)
    if not normalized_hint:
        return []
    all_cities = [
        row["city"]
        for row in base_qs.exclude(city__isnull=True)
        .exclude(city__exact="")
        .values("city")
        .distinct()[:600]
        if row.get("city")
    ]
    if not all_cities:
        return []
    norm_to_city: dict[str, str] = {}
    for city in all_cities:
        key = _normalize_text(city)
        if key and key not in norm_to_city:
            norm_to_city[key] = city
    fuzzy_hits = get_close_matches(normalized_hint, list(norm_to_city.keys()), n=limit, cutoff=0.5)
    contains_hits = [
        key
        for key in norm_to_city.keys()
        if normalized_hint in key or key in normalized_hint
    ][:limit]
    ordered_keys: list[str] = []
    for key in contains_hits + fuzzy_hits:
        if key not in ordered_keys:
            ordered_keys.append(key)
    return [norm_to_city[key] for key in ordered_keys][:limit]


def _apply_location_filters(qs, params, *, relaxed_city: bool = False, city_candidates: list[str] | None = None):
    if params.get("city"):
        cities = _split_csv(params.get("city", ""))
        if cities:
            city_q = Q()
            for city in cities:
                if relaxed_city:
                    city_q |= Q(city__icontains=city)
                else:
                    city_q |= city_match_q(city)
            qs = qs.filter(city_q)
    if city_candidates:
        qs = qs.filter(city__in=city_candidates)
    if params.get("province"):
        provinces = [p.upper() for p in _split_csv(params.get("province", ""))]
        if provinces:
            qs = qs.filter(state_or_province__in=provinces)
    if params.get("postal_code"):
        codes = [_normalize_postal(c) for c in _split_csv(params.get("postal_code", ""))]
        codes = [c for c in codes if c]
        if codes:
            qs = qs.annotate(
                postal_compact=Upper(Replace("postal_code", Value(" "), Value("")))
            )
            # GAP-39: branch on FSA (3 chars) vs full postal (6 chars).
            # Same param accepts a CSV mixing both, so we OR the two clauses.
            full_codes = [c for c in codes if len(c) == 6]
            fsa_codes = [c for c in codes if len(c) == 3]
            other_codes = [c for c in codes if len(c) not in (3, 6)]
            postal_q = Q()
            if full_codes:
                postal_q |= Q(postal_compact__in=full_codes)
            for fsa in fsa_codes:
                postal_q |= Q(postal_compact__startswith=fsa)
            if other_codes:
                # Preserve the previous exact-match behavior for anything
                # that is neither an FSA nor a full postal.
                postal_q |= Q(postal_compact__in=other_codes)
            if postal_q:
                qs = qs.filter(postal_q)
    return qs


def with_bed_split(qs):
    """TRREB-style bedrooms: ``beds_main`` (above grade) + ``beds_extra`` (the "+1").

    Rows without the above-grade figure fall back to the total less any
    below-grade rooms, so a 3+1 still reads as 3 main bedrooms.
    """
    return qs.annotate(
        beds_main=Coalesce(
            F("bedrooms_above_grade"),
            F("bedrooms_total") - Coalesce(F("bedrooms_below_grade"), 0),
        ),
        beds_extra=Coalesce(F("bedrooms_below_grade"), 0),
    )


def _apply_common_filters(
    qs,
    params,
    *,
    include_search: bool = True,
    include_location: bool = True,
    relaxed_city: bool = False,
    city_candidates: list[str] | None = None,
    allow_delisted: bool = False,
):
    if include_search and params.get("search"):
        search_term = params.get("search", "").strip()
        if search_term:
            qs = qs.filter(_build_search_q(search_term))
    qs, price_field = price_field_for(qs, params)
    if params.get("price_min"):
        qs = qs.filter(**{f"{price_field}__gte": float(params.get("price_min"))})
    if params.get("price_max"):
        qs = qs.filter(**{f"{price_field}__lte": float(params.get("price_max"))})
    from mls.services.listing_search import transaction_q

    txn = (params.get("transaction_type") or "").strip().lower()
    txn_q = transaction_q(txn)
    if txn_q is not None:
        qs = qs.filter(txn_q)
    if params.get("has_lease") in ("true", "1", "True"):
        qs = qs.filter(transaction_q("rent"))
    # REALTOR.ca Sold control → closed statuses when no explicit status_group.
    effective_status_group = params.get("status_group")
    if txn == "sold" and not effective_status_group:
        effective_status_group = "sold"
    if params.get("bedrooms") or params.get("beds_plus"):
        qs = with_bed_split(qs)
    if params.get("bedrooms"):
        qs = qs.filter(beds_main__gte=int(params.get("bedrooms")))
    if params.get("beds_plus"):
        qs = qs.filter(beds_extra__gte=int(params.get("beds_plus")))
    if params.get("bathrooms"):
        qs = qs.filter(bathrooms_total_integer__gte=int(params.get("bathrooms")))
    if params.get("property_type_group"):
        group_q = PROPERTY_TYPE_GROUP_FILTERS.get(
            str(params.get("property_type_group")).strip().lower()
        )
        if group_q is not None:
            qs = qs.filter(group_q)
    if params.get("building_type"):
        building = str(params.get("building_type")).strip()
        subtypes = BUILDING_TYPE_TO_SUBTYPES.get(building)
        if subtypes:
            type_q = Q()
            for subtype in subtypes:
                type_q |= Q(property_sub_type__icontains=subtype)
            qs = qs.filter(type_q)
    if params.get("property_type"):
        types = _split_csv(params.get("property_type", ""))
        if types:
            type_q = Q()
            for item in types:
                type_q |= Q(property_sub_type__iexact=item) | Q(
                    property_sub_type__icontains=item
                )
            qs = qs.filter(type_q)
    if params.get("structure_type"):
        structure_types = _split_csv(params.get("structure_type", ""))
        if structure_types:
            structure_q = Q()

            for structure_type in structure_types:
                structure_q |= Q(structure_type__iexact=structure_type)

            qs = qs.filter(structure_q)

    if params.get("common_interest"):
        common_interests = _split_csv(params.get("common_interest", ""))
        if common_interests:
            qs = qs.filter(common_interest_q(common_interests))

    if params.get("property_attached_yn") is not None:
        attached_value = str(params.get("property_attached_yn")).strip().lower()

        if attached_value in {"true", "1", "yes"}:
            qs = qs.filter(property_attached_yn=True)
        elif attached_value in {"false", "0", "no"}:
            qs = qs.filter(property_attached_yn=False)
    if include_location:
        qs = _apply_location_filters(
            qs,
            params,
            relaxed_city=relaxed_city,
            city_candidates=city_candidates,
        )
    if all(k in params for k in ["latitude_min", "latitude_max", "longitude_min", "longitude_max"]):
        qs = qs.filter(
            bbox_q(
                params.get("latitude_min"),
                params.get("latitude_max"),
                params.get("longitude_min"),
                params.get("longitude_max"),
            )
        )
    # Square footage uses effective living area (above-grade → living → building).
    if params.get("building_area_min") or params.get("building_area_max"):
        qs = with_effective_sqft(qs)
        if params.get("building_area_min"):
            qs = qs.filter(effective_sqft__gte=float(params.get("building_area_min")))
        if params.get("building_area_max"):
            qs = qs.filter(effective_sqft__lte=float(params.get("building_area_max")))
    if params.get("lot_size_min"):
        qs = qs.filter(lot_size_area__gte=float(params.get("lot_size_min")))
    if params.get("lot_size_max"):
        qs = qs.filter(lot_size_area__lte=float(params.get("lot_size_max")))
    if params.get("year_built_min"):
        qs = qs.filter(year_built__gte=int(params.get("year_built_min")))
    if params.get("year_built_max"):
        qs = qs.filter(year_built__lte=int(params.get("year_built_max")))
    if params.get("association_fee_min"):
        qs = qs.filter(association_fee__gte=float(params.get("association_fee_min")))
    if params.get("association_fee_max"):
        qs = qs.filter(association_fee__lte=float(params.get("association_fee_max")))
    if params.get("tax_min"):
        qs = qs.filter(tax_annual_amount__gte=float(params.get("tax_min")))
    if params.get("tax_max"):
        qs = qs.filter(tax_annual_amount__lte=float(params.get("tax_max")))
    if params.get("listed_since"):
        # Accept YYYY-MM-DD (preferred) or mm/dd/yyyy from REALTOR.ca UI.
        raw = str(params.get("listed_since")).strip()
        from django.utils.dateparse import parse_date

        parsed = parse_date(raw)
        if parsed is None and "/" in raw:
            try:
                month, day, year = raw.split("/")
                parsed = parse_date(f"{year}-{month.zfill(2)}-{day.zfill(2)}")
            except ValueError:
                parsed = None
        if parsed is not None:
            qs = qs.filter(
                Q(original_entry_timestamp__date__gte=parsed)
                | Q(modification_timestamp__date__gte=parsed)
            )
    # Events: open house / livestream. has_livestream is stricter and wins
    # when both open_house and has_livestream are sent.
    qs = _apply_open_house_event_filters(qs, params)
    if params.get("sold_within_days") and (
        txn == "sold" or "sold" in (params.get("status_group") or "").lower()
    ):
        days = int(params.get("sold_within_days"))
        qs = qs.filter(close_date__gte=(timezone.localdate() - timedelta(days=days)))
    # Sold date range (inclusive YYYY-MM-DD days), sold queries only.
    if txn == "sold" or "sold" in (params.get("status_group") or "").lower():
        sold_from = _iso_day(params.get("sold_from"))
        sold_to = _iso_day(params.get("sold_to"))
        if sold_from:
            qs = qs.filter(close_date__gte=sold_from)
        if sold_to:
            qs = qs.filter(close_date__lte=sold_to)
    if params.get("keywords"):
        terms = keyword_terms(params.get("keywords", ""))
        if terms:
            kw_q = Q()
            for kw in terms:
                kw_q |= (
                    Q(public_remarks__icontains=kw)
                    | Q(unparsed_address__icontains=kw)
                    | Q(appliances__icontains=kw)
                    | Q(parking_features__icontains=kw)
                    | Q(lot_features__icontains=kw)
                    | Q(interior_features__icontains=kw)
                    | Q(property_features__icontains=kw)
                )
            qs = qs.filter(kw_q)
    if params.get("has_photos") in ("true", "1", "True"):
        qs = qs.filter(photos_count__gt=0)
    if params.get("new_listings_days"):
        days = int(params.get("new_listings_days"))
        cutoff = timezone.now() - timedelta(days=days)
        qs = qs.filter(modification_timestamp__gte=cutoff)
    status_params = params
    if effective_status_group and not params.get("status_group"):
        # Avoid mutating QueryDict; pass a thin overlay for status only.
        status_params = {**{k: params.get(k) for k in ("status", "standard_status")}, "status_group": effective_status_group}
    elif effective_status_group:
        status_params = params
    qs = _apply_status_filters(qs, status_params, allow_delisted=allow_delisted)
    if params.get("modified_within_days"):
        days = int(params.get("modified_within_days"))
        qs = qs.filter(modification_timestamp__gte=timezone.now() - timedelta(days=days))
    if params.get("parking_min"):
        qs = qs.filter(parking_total__gte=int(params.get("parking_min")))
    if params.get("garage"):
        garage = params.get("garage", "").strip().lower()
        if garage == "none":
            qs = qs.filter(Q(parking_total=0) | Q(parking_total__isnull=True))
        elif garage in {"attached", "detached"}:
            qs = qs.filter(parking_features__icontains=garage)
    qs = apply_structure_filters(qs, params)
    if params.get("community_slug"):
        qs = qs.filter(
            community_listings__community_slug__in=_split_csv(params.get("community_slug", ""))
        )
    return qs


# Basement kinds a buyer can pick, several at once (OR). "apartment" and
# "walkout" are separate: a walk-out basement is not a rental suite.
BASEMENT_KINDS = ("yes", "finished", "unfinished", "apartment", "walkout", "none")
BASEMENT_APARTMENT_Q = (
    Q(basement__icontains="apartment")
    | Q(basement__icontains="separate entrance")
    | Q(basement__icontains="in-law")
    | Q(basement__icontains="in law")
)
BASEMENT_WALKOUT_Q = (
    Q(basement__icontains="walk-out")
    | Q(basement__icontains="walkout")
    | Q(basement__icontains="walk out")
)


def basement_kind_q(kind: str) -> Q | None:
    """One basement kind as a filter on a `basement` text column; None if unknown."""
    kind = (kind or "").strip().lower()
    if kind == "yes":
        return ~Q(basement__isnull=True) & ~Q(basement="") & ~Q(basement__icontains="none")
    if kind == "finished":
        return Q(basement__icontains="finished") & ~Q(basement__icontains="unfinished")
    if kind == "unfinished":
        return Q(basement__icontains="unfinished")
    if kind == "apartment":
        return BASEMENT_APARTMENT_Q
    if kind == "walkout":
        return BASEMENT_WALKOUT_Q
    if kind == "none":
        return Q(basement__isnull=True) | Q(basement="") | Q(basement__icontains="none")
    return None


def split_basement_kinds(values) -> list[str]:
    """`"finished,walkout"`, a list, or repeated values -> known kinds, de-duplicated."""
    if values is None:
        return []
    items = [values] if isinstance(values, str) else list(values)
    out: list[str] = []
    for raw in items:
        for part in str(raw or "").split(","):
            kind = part.strip().lower()
            if kind in BASEMENT_KINDS and kind not in out:
                out.append(kind)
    return out


def basements_q(values) -> Q | None:
    """Any of the picked kinds (OR); None when nothing valid was picked."""
    combined = None
    for kind in split_basement_kinds(values):
        q = basement_kind_q(kind)
        combined = q if combined is None else combined | q
    return combined


def apply_structure_filters(qs, params):
    """
    Garages, floors (stories), basement and year-built — shared by
    PropertyFilterView and PropertyFacets so tab counts match results.
    """
    try:
        if params.get("garages_min"):
            # MLS Property stores garage/parking count on parking_total
            # (EstateProperty has a separate `garages` field).
            qs = qs.filter(parking_total__gte=int(params.get("garages_min")))
        if params.get("stories_min"):
            qs = qs.filter(stories__gte=float(params.get("stories_min")))
        if params.get("stories_max"):
            qs = qs.filter(stories__lte=float(params.get("stories_max")))
        if params.get("year_built_min"):
            qs = qs.filter(year_built__gte=int(params.get("year_built_min")))
        if params.get("year_built_max"):
            qs = qs.filter(year_built__lte=int(params.get("year_built_max")))
    except (TypeError, ValueError):
        pass

    getlist = getattr(params, "getlist", None)
    raw = getlist("basement") if callable(getlist) else params.get("basement")
    basement = basements_q(raw)
    if basement is not None:
        qs = qs.filter(basement)
    return qs


def _is_truthy(value) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _is_falsy(value) -> bool:
    return str(value).strip().lower() in {"0", "false", "no", "off"}


def _apply_fallback_pipeline(
    base_qs, params, order_by: tuple[str, ...], *, allow_delisted: bool = False
):
    """Apply listing filters.

    Fallback (relaxed city → nearby cities → whole catalogue) is opt-in via
    ``allow_fallback=true``. Default is strict: no matches means an empty page.
    """
    strict = _apply_common_filters(
        base_qs,
        params,
        include_search=True,
        include_location=True,
        relaxed_city=False,
        allow_delisted=allow_delisted,
    )
    strict = strict.order_by(*order_by)
    if strict.exists():
        return strict, {
            "fallback_applied": False,
            "fallback_stage": None,
            "suggested_locations": [],
        }

    # Default off: empty beats substitute listings that look like matches.
    allow_fallback_raw = params.get("allow_fallback")
    if allow_fallback_raw is None or not _is_truthy(allow_fallback_raw):
        return strict, {
            "fallback_applied": False,
            "fallback_stage": None,
            "suggested_locations": [],
        }

    relaxed = _apply_common_filters(
        base_qs,
        params,
        include_search=True,
        include_location=True,
        relaxed_city=True,
        allow_delisted=allow_delisted,
    )
    relaxed = relaxed.order_by(*order_by)
    if relaxed.exists():
        return relaxed, {
            "fallback_applied": True,
            "fallback_stage": "relaxed_location",
            "suggested_locations": [],
        }

    location_hint = params.get("search") or params.get("city") or params.get("postal_code") or ""
    suggestions = _candidate_cities(base_qs, location_hint)
    if suggestions:
        nearby = _apply_common_filters(
            base_qs,
            params,
            include_search=False,
            include_location=False,
            city_candidates=suggestions,
            allow_delisted=allow_delisted,
        ).order_by(*order_by)
        if nearby.exists():
            return nearby, {
                "fallback_applied": True,
                "fallback_stage": "nearby_suggestions",
                "suggested_locations": suggestions,
            }

    # Never substitute the full catalogue for an events-only search
    # (open house / livestream). Empty beats unrelated homes.
    if _wants_livestream_only(params) or _wants_open_house_only(params):
        return strict, {
            "fallback_applied": False,
            "fallback_stage": None,
            "suggested_locations": suggestions,
        }

    # Safety net still respects delisted visibility for public viewers.
    safety = base_qs
    if not allow_delisted:
        safety = safety.exclude(delisted_status_q())
    safety = safety.order_by(*order_by)
    return safety, {
        "fallback_applied": True,
        "fallback_stage": "safety_net",
        "suggested_locations": suggestions,
    }


def _upcoming_open_house_date_gte(params) -> object:
    """Lower bound for 'upcoming' open houses (matches has_open_house)."""
    open_from = (params.get("open_house_from") or "").strip()
    if open_from:
        return open_from
    return timezone.localdate()


def _upcoming_livestream_property_ids(date_gte, date_lte=None):
    """Property IDs with an upcoming open house that has a real livestream URL.

    Uses a plain ``IN`` subquery (same join family as open-house filters).
    Avoid ``__regex`` with ``\\s`` — PostgreSQL POSIX rejects it — and avoid
    ``Exists``+``annotate`` which was matching every listing in production.
    """
    from mls.models import OpenHouse

    sub = OpenHouse.objects.filter(date__gte=date_gte)
    if date_lte:
        sub = sub.filter(date__lte=date_lte)
    return (
        sub.annotate(_livestream_trim=Trim("livestream_url"))
        .filter(_livestream_trim__gt="")
        .values("property_id")
    )


def _param_truthy(params, *keys) -> bool:
    for key in keys:
        raw = params.get(key)
        if raw is None:
            continue
        text = str(raw).strip().lower()
        if _is_truthy(text):
            return True
        # Accept the Events select option values as well as 1/true.
        if text in {"livestream", "open_house", "openhouse"}:
            return True
    return False


def _wants_livestream_only(params) -> bool:
    events = str(params.get("events") or "").strip().lower()
    if events == "livestream":
        return True
    return _param_truthy(
        params,
        "has_livestream",
        "livestream",
        "hasLivestream",
    )


def _wants_open_house_only(params) -> bool:
    events = str(params.get("events") or "").strip().lower()
    if events == "open_house":
        return True
    return _param_truthy(
        params,
        "open_house",
        "has_open_house",
        "openHouse",
        "hasOpenHouse",
    )


def _apply_open_house_event_filters(qs, params):
    """Apply upcoming open-house / livestream event filters.

    Precedence: ``has_livestream`` / ``livestream=1`` is stricter and wins
    when combined with ``has_open_house`` / ``open_house=1``.
    """
    open_to = (params.get("open_house_to") or "").strip()
    wants_live = _wants_livestream_only(params)
    wants_oh = _wants_open_house_only(params)

    if not wants_live and not wants_oh:
        # Date-only bounds without an event flag still narrow open-house joins.
        open_from = (params.get("open_house_from") or "").strip()
        if not open_from and not open_to:
            return qs
        filter_kwargs: dict = {}
        if open_from:
            filter_kwargs["open_houses__date__gte"] = open_from
        if open_to:
            filter_kwargs["open_houses__date__lte"] = open_to
        return qs.filter(**filter_kwargs).distinct()

    date_gte = _upcoming_open_house_date_gte(params)
    if wants_live:
        return qs.filter(
            pk__in=_upcoming_livestream_property_ids(date_gte, open_to or None)
        )

    filter_kwargs = {"open_houses__date__gte": date_gte}
    if open_to:
        filter_kwargs["open_houses__date__lte"] = open_to
    return qs.filter(**filter_kwargs).distinct()


def _apply_open_house_filters(qs, params):
    """GAP-01: has_open_house / has_livestream + open_house_from/to.

    Applied on the caller side (PropertyFilterView) so it composes with
    the existing fallback pipeline. Uses the reverse ``open_houses`` FK
    on Property. .distinct() is required because the join across
    open_houses can duplicate rows.

    When both ``has_open_house`` and ``has_livestream`` are truthy,
    livestream-only (stricter) wins.
    """
    return _apply_open_house_event_filters(qs, params)


def _parse_bbox(params):
    lat_min = params.get("latitude_min", params.get("lat_min"))
    lat_max = params.get("latitude_max", params.get("lat_max"))
    lng_min = params.get("longitude_min", params.get("lng_min"))
    lng_max = params.get("longitude_max", params.get("lng_max"))

    if None in (lat_min, lat_max, lng_min, lng_max):
        raise ValueError(
            "Bounding box params are required: latitude_min, latitude_max, longitude_min, longitude_max"
        )

    return {
        "latitude_min": float(lat_min),
        "latitude_max": float(lat_max),
        "longitude_min": float(lng_min),
        "longitude_max": float(lng_max),
    }


def _has_map_filters(params):
    return any(
        params.get(k) not in (None, "", "null", "undefined")
        for k in MAP_FILTER_KEYS
    )


def _build_map_aggregate_cache_key(params, *, allow_delisted: bool = False) -> str:
    key_payload = {
        "lat_min": params.get("latitude_min", params.get("lat_min")),
        "lat_max": params.get("latitude_max", params.get("lat_max")),
        "lng_min": params.get("longitude_min", params.get("lng_min")),
        "lng_max": params.get("longitude_max", params.get("lng_max")),
        "zoom": params.get("zoom", ""),
        "allow_delisted": bool(allow_delisted),
        "filters": {
            key: params.get(key)
            for key in sorted(MAP_FILTER_KEYS)
            if params.get(key) not in (None, "", "null", "undefined")
        },
    }
    digest = hashlib.md5(
        json.dumps(key_payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    return f"map-aggregates:{digest}"


def _build_property_filter_cache_key(request) -> str:
    """Stable cache key for GET /properties/filter/ (map + search share this view)."""
    from mls.services.sold_access import viewer_can_view_sold

    items: list[tuple[str, str]] = []
    for key in sorted(request.GET.keys()):
        for value in request.GET.getlist(key):
            items.append((key, value))
    # Staff and public must not share a cache entry when delisted visibility differs.
    items.append(("allow_delisted", "1" if viewer_can_see_delisted(request.user) else "0"))
    # Sold redaction differs for anonymous vs authenticated — never share cache.
    items.append(("sold_view", "1" if viewer_can_view_sold(request.user) else "0"))
    digest = hashlib.md5(
        json.dumps(items, default=str).encode("utf-8")
    ).hexdigest()
    return f"property-filter:{digest}"


def _build_query_params_cache_key(prefix: str, params) -> str:
    items: list[tuple[str, str]] = []
    for key in sorted(params.keys()):
        for value in params.getlist(key):
            items.append((key, value))
    digest = hashlib.md5(
        json.dumps(items, default=str).encode("utf-8")
    ).hexdigest()
    return f"{prefix}:{digest}"


# UI home types -> DDF fields. The feed's property_sub_type is "Single Family"
# for almost every home, so it cannot tell a condo from a detached house;
# structure_type + property_attached_yn can (House/unattached 2,079,
# House/attached 214, Apartment 1,007, Row / Townhouse 662 on 2026-09-25).
# Sub-type / style fallbacks catch rows where StructureType was blank but the
# feed still labelled Semi-Detached or Condo Apartment explicitly.
HOME_TYPE_Q = {
    "detached": Q(structure_type__iexact="House", property_attached_yn=False),
    "semi": (
        Q(structure_type__iexact="House", property_attached_yn=True)
        | Q(property_sub_type__icontains="Semi-Detached")
        | Q(property_sub_type__icontains="Semi Detached")
        | Q(architectural_style__icontains="Semi-Detached")
        | Q(architectural_style__icontains="Semi Detached")
    ),
    "condo": (
        Q(structure_type__iexact="Apartment")
        | Q(structure_type__icontains="Apartment")
        | Q(property_sub_type__icontains="Condo Apartment")
        | Q(property_sub_type__icontains="Co-op Apartment")
        | Q(property_sub_type__icontains="Coop Apartment")
    ),
    "townhouse": (
        Q(structure_type__iexact="Row / Townhouse")
        | Q(structure_type__icontains="Townhouse")
        | Q(property_sub_type__icontains="Att/Row")
        | Q(property_sub_type__icontains="Townhouse")
        | Q(property_sub_type__icontains="Townhome")
    ),
}


def luxury_listing_q(annotation_name: str = "effective_sqft") -> Q:
    """Homepage Luxury: >3500 sqft, detached house, and 2+ garage/parking spaces.

    Garage count uses ``parking_total`` (same field as ``garages_min`` filters).
    """
    return (
        luxury_sqft_q(annotation_name)
        & HOME_TYPE_Q["detached"]
        & Q(parking_total__gte=LUXURY_MIN_GARAGES)
    )


def home_type_q(params):
    """OR of the requested ``home_type`` values (repeatable or CSV); None when absent.

    Uses the classified ``home_type`` column, with the text rules above for
    rows not classified yet.
    """
    from mls.services.listing_classify import HOME_TYPES

    raw_values = params.getlist("home_type") if hasattr(params, "getlist") else [params.get("home_type", "")]
    types: list[str] = []
    for raw in raw_values:
        for value in str(raw or "").split(","):
            value = value.strip().lower()
            if value in HOME_TYPES and value != "other" and value not in types:
                types.append(value)
    if not types:
        return None
    from mls.services.listing_search import home_type_in

    return home_type_in(types)
