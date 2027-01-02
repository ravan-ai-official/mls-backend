"""The one MLS listing filter: list, tab counts, facets and map use it.

Before this, ``/properties/filter/``, ``/properties/facets/`` and the map
each applied their own copy of the filters and the copies disagreed, so a
tab count, the result count and the map could show three different numbers.

Rules (also what the listings page UI follows):

1. ``transaction_type`` is a tab (sale / rent / sold), not a filter.
2. Some filters belong to home types (``FILTER_GROUPS[...].applies_to``):
   unit floor, parking and locker to condos; storeys, basement and garages
   to houses; maintenance fee to condos and townhouses.
3. With several home types selected, such a filter narrows only the types it
   belongs to: Condo + Detached with "unit floor 20+" returns condos on 20+
   and every detached house.
4. Filters for types that are not selected do nothing.
5. Facet options are counted with every other filter applied ("disjunctive"),
   so each count is what the result count becomes if the option is picked.
"""
from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db import close_old_connections, connection
from django.db.models import Count, Max, Min, Q
from django.utils import timezone
from django.utils.dateparse import parse_date

from mls.models import Property
from mls.services.listing_classify import FLOOR_BUCKETS, HOME_TYPES, NON_HOME_TYPES, STOREY_LABELS
from mls.services.property_types import (
    group_of,
    group_of_row,
    group_q,
    label_expression,
    labels_q,
    parse_home_type,
    type_options,
)
from mls.services.query_helpers import (
    with_bed_split,
    basements_q,
    HOME_TYPE_Q,
    OWNERSHIP_UNSPECIFIED,
    _apply_common_filters,
    _apply_open_house_event_filters,
    _split_csv,
    _wants_livestream_only,
    _wants_open_house_only,
    STATUS_GROUPS,
    bbox_q,
    is_delisted_status,
    price_field_for,
    with_effective_sqft,
)

HOUSE_TYPES = ("detached", "semi", "townhouse", "multiplex")
# "other" is everything the classifier could not place, so no listing is unreachable.
SEARCH_HOME_TYPES = ("detached", "semi", "townhouse", "condo", "multiplex", "land", "commercial", "other")

# Multiplex units: TRREB names the building, DDF gives a unit count.
UNIT_OPTIONS = ("2", "3", "4", "5+")
_UNITS_BY_NAME = {"2": "duplex", "3": "triplex", "4": "fourplex"}

# Lot size in acres (land); feeds give square feet, acres, hectares or m2.
LOT_ACRE_BUCKETS = (("0-1", 0, 1), ("1-5", 1, 5), ("5-10", 5, 10), ("10-50", 10, 50), ("50+", 50, None))
_SQFT_PER_ACRE = Decimal("43560")
_M2_PER_ACRE = Decimal("4046.86")
_ACRES_PER_HECTARE = Decimal("2.47105")


class SearchParamError(ValueError):
    """A filter value the API cannot use (400)."""


@dataclass(frozen=True)
class FilterGroup:
    key: str
    params: tuple[str, ...]
    applies_to: tuple[str, ...] | None = None  # None: every home type


# Every filter the listings page offers, by group. ``params`` lists the
# canonical name first, then the older names still accepted.
FILTER_GROUPS: dict[str, FilterGroup] = {
    g.key: g
    for g in (
        FilterGroup("price", ("price_min", "price_max")),
        FilterGroup("beds", ("bedrooms", "beds_min")),
        FilterGroup("beds_plus", ("beds_plus",)),
        FilterGroup("baths", ("bathrooms", "baths_min")),
        FilterGroup("sqft", ("sqft_min", "sqft_max", "building_area_min", "building_area_max")),
        FilterGroup("home_type", ("home_type",)),
        FilterGroup("storeys", ("storeys", "stories_min", "stories_max"), HOUSE_TYPES),
        FilterGroup("basement", ("basement",), HOUSE_TYPES),
        FilterGroup("garages", ("garages_min",), HOUSE_TYPES),
        FilterGroup("unit_floor", ("unit_floor",), ("condo",)),
        FilterGroup("parking", ("parking_min",), ("condo",)),
        FilterGroup("locker", ("has_locker",), ("condo",)),
        FilterGroup(
            "maintenance_fee",
            ("maintenance_fee_min", "maintenance_fee_max", "association_fee_min", "association_fee_max"),
            ("condo", "townhouse"),
        ),
        FilterGroup("year_built", ("year_built_min", "year_built_max")),
        FilterGroup("listed_since", ("listed_since",)),
        FilterGroup("keywords", ("keywords",)),
        FilterGroup(
            "open_house",
            ("has_open_house", "has_livestream", "open_house", "livestream", "events", "open_house_from", "open_house_to"),
        ),
        FilterGroup("units", ("units",), ("multiplex",)),
        FilterGroup("lot_acres", ("lot_acres",), ("land",)),
        FilterGroup("structure_type", ("structure_type",)),
        FilterGroup("common_interest", ("common_interest",)),
        FilterGroup("sold_within_days", ("sold_within_days",)),
        FilterGroup("sold_date", ("sold_from", "sold_to")),
        FilterGroup("location", ("search", "city", "postal_code", "polygon", "lat_min", "lat_max", "lng_min", "lng_max")),
    )
}

# Groups this module applies itself; the rest go through _apply_common_filters.
_OWN_GROUPS = (
    "price", "beds", "beds_plus", "baths", "sqft", "home_type", "storeys", "basement", "garages",
    "unit_floor", "parking", "locker", "maintenance_fee", "year_built", "listed_since",
    "open_house", "units", "lot_acres",
)
_OWN_PARAMS = frozenset(p for key in _OWN_GROUPS for p in FILTER_GROUPS[key].params)
SCOPED_GROUPS = tuple(key for key, group in FILTER_GROUPS.items() if group.applies_to)

UNIT_FLOOR_OPTIONS = tuple(key for key, _, _ in FLOOR_BUCKETS) + ("ph",)
BASEMENT_OPTIONS = ("finished", "unfinished", "apartment", "walkout", "none")
GARAGE_OPTIONS = (1, 2, 3)
BED_OPTIONS = (1, 2, 3, 4, 5)
BEDS_PLUS_OPTIONS = (1, 2, 3)
BATH_OPTIONS = (1, 2, 3, 4)


class Params:
    """Read-only view of request params with some keys dropped or replaced."""

    def __init__(self, source, *, drop=(), overrides=None):
        self._source = source
        self._drop = frozenset(drop)
        self._overrides = dict(overrides or {})

    def _raw_list(self, key) -> list:
        if key in self._overrides:
            value = self._overrides[key]
            return [] if value is None else (list(value) if isinstance(value, (list, tuple)) else [value])
        if key in self._drop:
            return []
        if hasattr(self._source, "getlist"):
            return list(self._source.getlist(key))
        value = self._source.get(key)
        if value is None:
            return []
        return list(value) if isinstance(value, (list, tuple)) else [value]

    def get(self, key, default=None):
        values = self._raw_list(key)
        return values[-1] if values else default

    def getlist(self, key):
        return self._raw_list(key)

    def __contains__(self, key):
        return bool(self._raw_list(key))

    def keys(self):
        keys = set(self._source.keys()) | set(self._overrides)
        return sorted(k for k in keys if self._raw_list(k))

    def without(self, keys):
        return Params(self._source, drop=self._drop | frozenset(keys), overrides=self._overrides)

    def with_values(self, **values):
        return Params(self._source, drop=self._drop, overrides={**self._overrides, **values})

    def values_csv(self, key) -> list[str]:
        out: list[str] = []
        for raw in self.getlist(key):
            for item in str(raw or "").split(","):
                item = item.strip().lower()
                if item and item not in out:
                    out.append(item)
        return out


def as_params(params) -> Params:
    return params if isinstance(params, Params) else Params(params)


def drop_groups(params: Params, groups) -> Params:
    keys = [p for g in groups for p in FILTER_GROUPS[g].params]
    return params.without(keys)


_BBOX_PARAMS = frozenset({"lat_min", "lat_max", "lng_min", "lng_max"})


def has_listing_filters(params) -> bool:
    """True when any listings-page filter (not just the map viewport) is set."""
    p = as_params(params)
    return any(
        param in p
        for group in FILTER_GROUPS.values()
        for param in group.params
        if param not in _BBOX_PARAMS
    ) or "transaction_type" in p


def group_is_set(params: Params, key: str) -> bool:
    return any(p in params for p in FILTER_GROUPS[key].params)


# --------------------------------------------------------------------------
# Column-aware Q builders (fall back to the old text rules for rows the
# classifier has not reached yet, so search works during the backfill).
# --------------------------------------------------------------------------


def home_type_in(types) -> Q:
    """Listings of any of these groups ("detached") or property types
    ("other.Modular Home", see property_types.py)."""
    picked = labels_q(types)
    types = [t for t in types if t in HOME_TYPES]
    if not types:
        return picked
    legacy = Q()
    for t in types:
        if t in HOME_TYPE_Q:
            legacy |= HOME_TYPE_Q[t]
    if "other" in types:
        # Not classified yet, and no text rule places it either.
        placed = Q()
        for rule in HOME_TYPE_Q.values():
            placed |= rule
        legacy |= ~placed
    q = picked
    for t in types:
        q |= group_q(t)
    if legacy:
        q |= Q(home_type__isnull=True) & legacy
    return q


def transaction_q(txn: str) -> Q | None:
    if txn == "rent":
        legacy = Q(lease_amount__gt=0) | Q(total_actual_rent__gt=0)
        return Q(txn_type="rent") | (Q(txn_type__isnull=True) & legacy)
    if txn in {"sale", "sold"}:
        legacy = Q(lease_amount__isnull=True, total_actual_rent__isnull=True)
        return Q(txn_type="sale") | (Q(txn_type__isnull=True) & legacy)
    return None


def closed_rental_q() -> Q:
    """A rental that has been leased or rented: in none of the For sale, For
    rent or Sold tabs (Sold is closed sales)."""
    closed = Q()
    for word in STATUS_GROUPS["sold"]:
        closed |= Q(standard_status__iexact=word)
    return transaction_q("rent") & closed


def units_q(values) -> Q | None:
    """Multiplex unit counts ("2", "3", "4", "5+"), from the count or the building name."""
    q = Q()
    for value in values:
        if value == "5+":
            q |= Q(number_of_units_total__gte=5) | (
                Q(structure_type__icontains="multiplex") & Q(number_of_units_total__isnull=True)
            )
        elif value in _UNITS_BY_NAME:
            q |= Q(number_of_units_total=int(value)) | (
                Q(number_of_units_total__isnull=True)
                & (Q(structure_type__icontains=_UNITS_BY_NAME[value]) | Q(property_sub_type__icontains=_UNITS_BY_NAME[value]))
            )
    return q or None


def _acres_between(low, high) -> Q:
    """Lot area within [low, high) acres, whatever unit the feed used."""
    q = Q()
    for unit_q, factor in (
        (Q(lot_size_units__icontains="acre"), Decimal(1)),
        (Q(lot_size_units__icontains="hectare"), _ACRES_PER_HECTARE),
        (Q(lot_size_units__icontains="square f") | Q(lot_size_units__icontains="sq f") | Q(lot_size_units__icontains="sqft"), 1 / _SQFT_PER_ACRE),
        (Q(lot_size_units__icontains="square m") | Q(lot_size_units__icontains="sq m"), 1 / _M2_PER_ACRE),
    ):
        bound = Q()
        if low:
            bound &= Q(lot_size_area__gte=Decimal(low) / factor)
        if high is not None:
            bound &= Q(lot_size_area__lt=Decimal(high) / factor)
        q |= unit_q & bound
    return q & Q(lot_size_area__gt=0)


def lot_acres_q(values) -> Q | None:
    q = Q()
    for key, low, high in LOT_ACRE_BUCKETS:
        if key in values:
            q |= _acres_between(low, high)
    return q or None


def selected_home_types(params: Params) -> list[str]:
    """Picked groups and property types, in order (see property_types.py)."""
    out: list[str] = []
    for raw in params.getlist("home_type"):
        for item in str(raw or "").split(","):
            value = parse_home_type(item)
            if value and value not in out:
                out.append(value)
    return out


def scoped(q: Q, group: str, selected: list[str]) -> Q | None:
    """Rule 3/4: narrow only the selected types the group belongs to."""
    applies_to = FILTER_GROUPS[group].applies_to
    if not applies_to or not selected:
        return q
    own = [t for t in selected if group_of(t) in applies_to]
    if not own:
        return None
    others = [t for t in selected if group_of(t) not in applies_to]
    if not others:
        return q
    return (home_type_in(own) & q) | home_type_in(others)


def _int(params: Params, key: str) -> int | None:
    raw = params.get(key)
    if raw in (None, ""):
        return None
    try:
        return int(Decimal(str(raw).strip().replace(",", "")))
    except Exception as exc:
        raise SearchParamError(f"{key} must be a number.") from exc


def _num(params: Params, key: str) -> Decimal | None:
    raw = params.get(key)
    if raw in (None, ""):
        return None
    try:
        return Decimal(str(raw).strip().replace(",", ""))
    except Exception as exc:
        raise SearchParamError(f"{key} must be a number.") from exc


def _first_num(params: Params, *keys) -> Decimal | None:
    for key in keys:
        value = _num(params, key)
        if value is not None:
            return value
    return None


def storeys_q(params: Params) -> Q | None:
    labels = [v for v in params.values_csv("storeys") if v in STOREY_LABELS]
    q = None
    if labels:
        q = Q(storeys_label__in=labels)
    low, high = _num(params, "stories_min"), _num(params, "stories_max")
    if low is not None or high is not None:
        exact = Q()
        legacy = Q(storeys__isnull=True)
        if low is not None:
            exact &= Q(storeys__gte=low)
            legacy &= Q(stories__gte=low)
        if high is not None:
            exact &= Q(storeys__lte=high)
            legacy &= Q(stories__lte=high)
        range_q = exact | legacy
        q = range_q if q is None else q & range_q
    return q


def unit_floor_q(values) -> Q | None:
    q = Q()
    for value in values:
        if value == "ph":
            q |= Q(is_penthouse=True)
            continue
        for key, low, high in FLOOR_BUCKETS:
            if key == value:
                q |= Q(unit_floor__gte=low, unit_floor__lte=high)
    return q or None


def basement_q(values) -> Q | None:
    """Picked basement kinds (CSV, list or one value), OR'd together."""
    return basements_q(values)


LOCKER_Q = ~Q(locker__isnull=True) & ~Q(locker="") & ~Q(locker__iexact="none") & ~Q(locker__iexact="no")


def polygon_bbox_q(raw) -> Q | None:
    """SQL bounding box of a drawn polygon; the exact test stays in the view."""
    if not raw:
        return None
    try:
        points = json.loads(raw)
        lats = [float(p["lat"]) for p in points]
        lngs = [float(p["lng"]) for p in points]
    except (TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
        raise SearchParamError("polygon must contain at least three lat/lng points") from exc
    if len(lats) < 3:
        raise SearchParamError("polygon must contain at least three lat/lng points")
    return Q(
        latitude__isnull=False,
        longitude__isnull=False,
        latitude__gte=Decimal(str(min(lats))),
        latitude__lte=Decimal(str(max(lats))),
        longitude__gte=Decimal(str(min(lngs))),
        longitude__lte=Decimal(str(max(lngs))),
    )


# --------------------------------------------------------------------------
# The filter
# --------------------------------------------------------------------------


def search_queryset(params, *, allow_delisted: bool, skip=(), ignore_scoped: bool = False):
    """Filtered (unordered) Property queryset and the price field used.

    ``skip``: filter groups to leave out (facet counts). ``ignore_scoped``
    leaves out every home-type-specific filter (home type counts).
    Raises SearchParamError for unusable values.
    """
    p = drop_groups(as_params(params), skip)
    if ignore_scoped:
        p = drop_groups(p, SCOPED_GROUPS)
    selected = selected_home_types(p)

    qs = Property.objects.all()
    status_value = (p.get("status") or "").strip()
    if status_value and is_delisted_status(status_value) and not allow_delisted:
        return qs.none(), "list_price"

    qs, price_field = price_field_for(qs, p)
    txn = (p.get("transaction_type") or "").strip().lower()
    txn_q = transaction_q(txn)
    if txn_q is not None:
        qs = qs.filter(txn_q)
    elif txn == "all":
        # "All" is the For sale, For rent and Sold tabs together, so its count
        # is their sum: sales and rentals only, and no closed rentals.
        qs = qs.filter(transaction_q("sale") | transaction_q("rent")).exclude(closed_rental_q())
    if p.get("has_lease") in ("true", "1", "True"):
        qs = qs.filter(transaction_q("rent"))

    low, high = _num(p, "price_min"), _num(p, "price_max")
    if low is not None:
        qs = qs.filter(**{f"{price_field}__gte": low})
    if high is not None:
        qs = qs.filter(**{f"{price_field}__lte": high})

    beds = _int(p, "bedrooms") if p.get("bedrooms") not in (None, "") else _int(p, "beds_min")
    beds_plus = _int(p, "beds_plus")
    if beds or beds_plus:
        qs = with_bed_split(qs)
    if beds:
        qs = qs.filter(beds_main__gte=beds)
    if beds_plus:
        qs = qs.filter(beds_extra__gte=beds_plus)
    baths = _int(p, "bathrooms") if p.get("bathrooms") not in (None, "") else _int(p, "baths_min")
    if baths:
        qs = qs.filter(bathrooms_total_integer__gte=baths)

    sqft_min = _first_num(p, "sqft_min", "building_area_min")
    sqft_max = _first_num(p, "sqft_max", "building_area_max")
    if sqft_min is not None or sqft_max is not None:
        qs = with_effective_sqft(qs)
        if sqft_min is not None:
            qs = qs.filter(effective_sqft__gte=sqft_min)
        if sqft_max is not None:
            qs = qs.filter(effective_sqft__lte=sqft_max)

    year_min, year_max = _int(p, "year_built_min"), _int(p, "year_built_max")
    if year_min:
        qs = qs.filter(year_built__gte=year_min)
    if year_max:
        qs = qs.filter(year_built__lte=year_max)

    if p.get("listed_since"):
        try:
            since = parse_date(str(p.get("listed_since")).strip())
        except ValueError:
            since = None
        if since is None:
            raise SearchParamError("listed_since must be a date (YYYY-MM-DD).")
        qs = qs.filter(original_entry_timestamp__gte=timezone.make_aware(datetime.combine(since, time.min)))

    if selected:
        qs = qs.filter(home_type_in(selected))
    elif "home_type" not in skip and not (p.get("search") or "").strip():
        # "All" means all homes: commercial listings show only when picked
        # (or found by a text / MLS number search).
        qs = qs.exclude(home_type__in=NON_HOME_TYPES)

    # Home-type-specific filters (rules 2-4).
    scoped_filters: dict[str, Q | None] = {
        "storeys": storeys_q(p),
        "basement": basement_q(p.values_csv("basement")),
        "unit_floor": unit_floor_q(p.values_csv("unit_floor")),
        "locker": LOCKER_Q if str(p.get("has_locker") or "").lower() in {"1", "true", "yes"} else None,
        "units": units_q(p.values_csv("units")),
        "lot_acres": lot_acres_q(p.values_csv("lot_acres")),
    }
    garages = _int(p, "garages_min")
    scoped_filters["garages"] = Q(garages__gte=garages) if garages else None
    parking = _int(p, "parking_min")
    scoped_filters["parking"] = Q(parking_total__gte=parking) if parking else None
    fee_min = _first_num(p, "maintenance_fee_min", "association_fee_min")
    fee_max = _first_num(p, "maintenance_fee_max", "association_fee_max")
    fee_q = None
    if fee_min is not None or fee_max is not None:
        fee_q = Q(association_fee_frequency__iexact="Monthly")
        if fee_min is not None:
            fee_q &= Q(association_fee__gte=fee_min)
        if fee_max is not None:
            fee_q &= Q(association_fee__lte=fee_max)
    scoped_filters["maintenance_fee"] = fee_q
    for group, q in scoped_filters.items():
        if q is None:
            continue
        q = scoped(q, group, selected)
        if q is not None:
            qs = qs.filter(q)

    sub_types = []
    for raw in p.getlist("property_sub_type"):
        sub_types += [v.strip() for v in str(raw).split(",") if v.strip()]
    if sub_types:
        qs = qs.filter(property_sub_type__in=sub_types)

    if all(k in p for k in ("lat_min", "lat_max", "lng_min", "lng_max")):
        qs = qs.filter(bbox_q(p.get("lat_min"), p.get("lat_max"), p.get("lng_min"), p.get("lng_max")))
    poly_q = polygon_bbox_q(p.get("polygon"))
    if poly_q is not None:
        qs = qs.filter(poly_q)
    if p.get("sold_days"):
        days = _int(p, "sold_days")
        qs = qs.filter(status_change_timestamp__gte=timezone.now() - timedelta(days=days))
    if p.get("modified_since"):
        qs = qs.filter(modification_timestamp__gte=p.get("modified_since"))

    # Events: a pk subquery instead of a join + DISTINCT, so counts and
    # GROUP BY facets stay simple.
    if (
        _wants_livestream_only(p)
        or _wants_open_house_only(p)
        or p.get("open_house_from")
        or p.get("open_house_to")
    ):
        event_ids = _apply_open_house_event_filters(Property.objects.all(), p).values("pk")
        qs = qs.filter(pk__in=event_ids)

    # Location, search text, keywords, structure, ownership, status rules.
    # transaction_type is applied above; drop it so the old rent rule there
    # does not run, but keep the sold -> status_group default it implies.
    common = p.without(_OWN_PARAMS | {"transaction_type", "has_lease"})
    if txn == "sold" and not p.get("status_group"):
        common = common.with_values(status_group="sold")
    elif txn == "all" and not any(p.get(k) for k in ("status", "standard_status", "status_group")):
        # "All" with no status means live listings. Only the list view adds
        # sold (services/all_listings.py; locked cards for signed-out viewers).
        common = common.with_values(status_group="active")
    try:
        qs = _apply_common_filters(qs, common, allow_delisted=allow_delisted)
    except (TypeError, ValueError) as exc:
        raise SearchParamError(str(exc)) from exc
    return qs, price_field


# --------------------------------------------------------------------------
# Facets
# --------------------------------------------------------------------------

FACETS_CACHE_TTL = 300
# How long a stale facets payload may still be served while it refreshes.
FACETS_KEEP_SECONDS = 24 * 3600
TAB_STATUS = {"sale": "active", "rent": "active", "sold": "sold"}


def _cache_key(params: Params, allow_delisted: bool, can_view_sold: bool) -> str:
    items = [(k, sorted(str(v) for v in params.getlist(k))) for k in params.keys()]
    raw = json.dumps([items, allow_delisted, can_view_sold], sort_keys=True)
    # "All" totals changed meaning (now the tabs' sum); a new key skips the old ones.
    version = "v6" if (params.get("transaction_type") or "").strip().lower() == "all" else "v6s"
    return f"listing-facets:{version}:" + hashlib.md5(raw.encode()).hexdigest()


def tab_params(params: Params, txn: str) -> Params:
    """Params for one transaction tab: prices are not comparable across tabs."""
    p = drop_groups(params, ["price"]).without(["status", "standard_status"])
    if txn != "sold":
        p = drop_groups(p, ["sold_within_days", "sold_date"])
    return p.with_values(transaction_type=txn, status_group=TAB_STATUS[txn])


def visible_groups(selected: list[str]) -> list[str]:
    """Rule 2: home-type filters show once a matching type is selected."""
    out = []
    for key, group in FILTER_GROUPS.items():
        if group.applies_to is None or any(group_of(t) in group.applies_to for t in selected):
            out.append(key)
    return out


def _count(params: Params, allow_delisted: bool, **kwargs) -> int:
    if not kwargs:
        return cached_count(params, allow_delisted=allow_delisted)
    qs, _ = search_queryset(params, allow_delisted=allow_delisted, **kwargs)
    return qs.count()


# --------------------------------------------------------------------------
# Shared result counts. A count over most of the catalogue reads the whole
# (wide) table: seconds on production. The listings page asks for the same
# number several times (results total, tab count, facets total) and again
# for every page and sort, so one cached count serves them all.
# --------------------------------------------------------------------------

COUNT_FRESH_SECONDS = 300
# A count is served (and refreshed in the background) for up to a day after
# it was built, so a search nobody ran for hours still answers at once.
COUNT_KEEP_SECONDS = 24 * 3600
# Params that never change which homes match.
COUNT_IGNORED_PARAMS = frozenset(
    {"limit", "offset", "orderby", "sort", "page", "compact", "v", "semantic", "allow_fallback", "session_key"}
)


def _count_items(params) -> list:
    p = as_params(params)
    items = []
    for key in p.keys():
        if key in COUNT_IGNORED_PARAMS:
            continue
        values = sorted(str(v) for v in p.getlist(key) if str(v) != "")
        if values:
            items.append((key, values))
    return items


def count_cache_key(params, allow_delisted: bool) -> str:
    raw = json.dumps([_count_items(params), bool(allow_delisted)], sort_keys=True)
    # "All" counts changed meaning (now the tabs' sum); a new key skips the old ones.
    version = "v2" if (as_params(params).get("transaction_type") or "").strip().lower() == "all" else "v1"
    return f"search-count:{version}:" + hashlib.md5(raw.encode()).hexdigest()


# Searches people actually run (keyword pages, popular cities, filters), so
# warm_search_counts can rebuild their counts before they go cold. Learned
# from traffic rather than listed by hand: it matches exactly what the
# website sends, whatever Studio's keyword pages contain.
WARM_REGISTRY_KEY = "search-count:warm-registry:v1"
WARM_REGISTRY_MAX = 300
WARM_SEEN_SECONDS = 60 * 60
WARM_FORGET_SECONDS = 3 * 24 * 3600
WARM_REBUILD_AFTER_SECONDS = 4 * 3600
WARM_MAX_PER_RUN = 80
WARM_RUN_BUDGET_SECONDS = 10 * 60


def _remember_for_warming(key: str, params, allow_delisted: bool) -> None:
    """Note that this search was run (at most once an hour per search)."""
    import time as _time

    from django.core.cache import cache

    try:
        if not cache.add(f"{key}:seen", 1, WARM_SEEN_SECONDS):
            return
        registry = cache.get(WARM_REGISTRY_KEY) or {}
        registry[key] = {
            "params": _count_items(params),
            "allow_delisted": bool(allow_delisted),
            "seen": _time.time(),
        }
        if len(registry) > WARM_REGISTRY_MAX:
            newest = sorted(registry.items(), key=lambda kv: kv[1].get("seen", 0), reverse=True)
            registry = dict(newest[:WARM_REGISTRY_MAX])
        cache.set(WARM_REGISTRY_KEY, registry, WARM_FORGET_SECONDS)
    except Exception:  # noqa: BLE001 - bookkeeping must never fail a search
        pass


def warm_search_counts() -> dict:
    """Rebuild the counts of recently run searches before they would go cold."""
    import time as _time

    from django.core.cache import cache

    from mls.services.swr_cache import store

    started = _time.monotonic()
    now = _time.time()
    registry = cache.get(WARM_REGISTRY_KEY) or {}
    recent = sorted(
        (
            (key, entry) for key, entry in registry.items()
            if now - float(entry.get("seen", 0)) < WARM_FORGET_SECONDS
        ),
        key=lambda kv: kv[1].get("seen", 0),
        reverse=True,
    )
    report = {"known": len(recent), "rebuilt": 0, "fresh": 0, "failed": 0, "skipped": 0}
    for key, entry in recent[:WARM_MAX_PER_RUN]:
        if _time.monotonic() - started > WARM_RUN_BUDGET_SECONDS:
            report["skipped"] += 1
            continue
        cached = cache.get(key)
        if isinstance(cached, dict) and now - float(cached.get("at", 0)) < WARM_REBUILD_AFTER_SECONDS:
            report["fresh"] += 1
            continue
        try:
            params = Params({name: values for name, values in entry["params"]})
            if count_cache_key(params, entry["allow_delisted"]) != key:
                continue
            qs, _ = search_queryset(params, allow_delisted=entry["allow_delisted"])
            store(key, qs.count(), COUNT_KEEP_SECONDS)
            report["rebuilt"] += 1
        except Exception:  # noqa: BLE001 - one bad entry must not stop the rest
            report["failed"] += 1
    return report


MLS_NUMBER_SEARCH = re.compile(r"^[A-Za-z]\d{6,9}$")


def cached_count(params, *, allow_delisted: bool, qs=None) -> int:
    """How many homes match ``params``: cached, refreshed in the background."""
    from time import time as time_now

    from django.core.cache import cache

    from mls.services.swr_cache import store, swr_get

    p = as_params(params)

    def build() -> int:
        query = qs if qs is not None else search_queryset(p, allow_delisted=allow_delisted)[0]
        return query.count()

    # An MLS number: a count cached before the listing arrived would hide it
    # (the page shows no more rows than the count). Indexed, so just count.
    if MLS_NUMBER_SEARCH.match((p.get("search") or "").strip()):
        return build()
    key = count_cache_key(p, allow_delisted)
    _remember_for_warming(key, p, allow_delisted)
    entry = cache.get(key)
    if isinstance(entry, dict) and entry.get("v") == 0 and time_now() - float(entry.get("at", 0)) > COUNT_FRESH_SECONDS:
        # Same reason: never serve an old "0 homes" while it refreshes.
        count = build()
        store(key, count, COUNT_KEEP_SECONDS)
        return count
    return swr_get(key, build, fresh=COUNT_FRESH_SECONDS, keep=COUNT_KEEP_SECONDS)


# Facet queries run side by side (each on its own connection) instead of one
# after another. Small pool per process: the database also serves the sync.
_FACET_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix="facets")


def _run_jobs(jobs: dict) -> dict:
    """Run ``{name: callable}`` and return ``{name: result}``."""
    if len(jobs) < 2 or connection.vendor != "postgresql" or connection.in_atomic_block:
        # SQLite tests share one in-memory connection; a transaction's rows
        # are invisible to other connections.
        return {name: job() for name, job in jobs.items()}

    def run(job):
        close_old_connections()
        try:
            return job()
        finally:
            close_old_connections()

    futures = {name: _FACET_POOL.submit(run, job) for name, job in jobs.items()}
    return {name: future.result() for name, future in futures.items()}


def _totals_by(rows, field: str) -> list[dict]:
    """``rows`` grouped by several fields, added up by one of them."""
    totals: dict = {}
    for row in rows:
        totals[row[field]] = totals.get(row[field], 0) + row["n"]
    return [{field: value, "n": n} for value, n in totals.items()]


def _at_least_counts(rows, field: str, options) -> list[dict]:
    by_value: dict[int, int] = {}
    for row in rows:
        value = row[field]
        if value is not None:
            by_value[int(value)] = by_value.get(int(value), 0) + row["n"]
    return [
        {"value": option, "count": sum(n for v, n in by_value.items() if v >= option)}
        for option in options
    ]


def _conditional_counts(qs, options: dict[str, Q]) -> list[dict]:
    totals = qs.aggregate(**{f"o{i}": Count("id", filter=q) for i, q in enumerate(options.values())})
    return [{"value": key, "count": totals[f"o{i}"] or 0} for i, key in enumerate(options)]


def _ownership_options(rows) -> list[dict]:
    """Every ownership value these listings have, most common first; blanks last."""
    counts: dict[str, int] = {}
    names: dict[str, str] = {}
    blank = 0
    for row in sorted(rows, key=lambda r: -r["n"]):
        value = row["common_interest"] or ""
        if not value:
            blank += row["n"]
            continue
        names.setdefault(value.lower(), value)
        counts[value.lower()] = counts.get(value.lower(), 0) + row["n"]
    out = [{"value": names[k], "count": n} for k, n in sorted(counts.items(), key=lambda kv: -kv[1])]
    if blank:
        out.append({"value": OWNERSHIP_UNSPECIFIED, "count": blank})
    return out


# Same idea as the count registry above, for the listings page's option counts.
FACETS_REGISTRY_KEY = "listing-facets:warm-registry:v1"
FACETS_WARM_MAX = 60


def _remember_facets(key: str, p: Params, allow_delisted: bool, can_view_sold: bool) -> None:
    """Note that this search was run (at most once an hour per search)."""
    import time as _time

    from django.core.cache import cache

    try:
        if not cache.add(f"{key}:seen", 1, WARM_SEEN_SECONDS):
            return
        registry = cache.get(FACETS_REGISTRY_KEY) or {}
        registry[key] = {
            "params": {name: [str(v) for v in p.getlist(name)] for name in p.keys()},
            "allow_delisted": bool(allow_delisted),
            "can_view_sold": bool(can_view_sold),
            "seen": _time.time(),
        }
        newest = sorted(registry.items(), key=lambda kv: kv[1].get("seen", 0), reverse=True)
        cache.set(FACETS_REGISTRY_KEY, dict(newest[:FACETS_WARM_MAX]), WARM_FORGET_SECONDS)
    except Exception:  # noqa: BLE001 - bookkeeping must never fail a search
        pass


def warm_listing_facets() -> dict:
    """Rebuild the option counts of recently run searches before they go cold."""
    import time as _time

    from django.core.cache import cache

    from mls.services.swr_cache import store

    started, now = _time.monotonic(), _time.time()
    registry = cache.get(FACETS_REGISTRY_KEY) or {}
    report = {"known": len(registry), "rebuilt": 0, "fresh": 0, "failed": 0, "skipped": 0}
    for key, entry in sorted(registry.items(), key=lambda kv: kv[1].get("seen", 0), reverse=True):
        if _time.monotonic() - started > WARM_RUN_BUDGET_SECONDS:
            report["skipped"] += 1
            continue
        cached = cache.get(key)
        if isinstance(cached, dict) and now - float(cached.get("at", 0)) < WARM_REBUILD_AFTER_SECONDS:
            report["fresh"] += 1
            continue
        try:
            flags = {"allow_delisted": entry["allow_delisted"], "can_view_sold": entry["can_view_sold"]}
            p = Params(entry["params"])
            if "swr:" + _cache_key(p, **flags) != key:
                continue
            store(key, _build_listing_facets(p, **flags), FACETS_KEEP_SECONDS)
            report["rebuilt"] += 1
        except Exception:  # noqa: BLE001 - one bad entry must not stop the rest
            report["failed"] += 1
    return report


def listing_facets(params, *, allow_delisted: bool, can_view_sold: bool) -> dict:
    """Tab counts, result total and option counts for the listings page.

    Served stale-while-revalidate (services/swr_cache.py): a cold build is
    tens of seconds, so after the first visitor nobody waits for one again.
    """
    from mls.services.swr_cache import swr_get

    p = as_params(params)
    key = "swr:" + _cache_key(p, allow_delisted, can_view_sold)
    _remember_facets(key, p, allow_delisted, can_view_sold)
    return swr_get(
        key,
        lambda: _build_listing_facets(p, allow_delisted=allow_delisted, can_view_sold=can_view_sold),
        fresh=FACETS_CACHE_TTL,
        keep=FACETS_KEEP_SECONDS,
    )


def _by_label(qs) -> list[dict]:
    return list(
        qs.annotate(property_label=label_expression())
        .values("home_type", "property_label")
        .annotate(n=Count("id"))
        .order_by()
    )


def property_type_facet(params, *, allow_delisted: bool, can_view_sold: bool) -> dict:
    """Only the property types of a search, for the Home type dropdown.

    One count over the search instead of the dozens in ``listing_facets``, so
    the dropdown fills at once. Picked types and the filters that belong to
    some types only are left out: picking a type never changes the list.
    """
    from mls.services.swr_cache import swr_get

    p = drop_groups(as_params(params), ("home_type", *SCOPED_GROUPS)).without(["v", "part"])
    if (p.get("transaction_type") or "").strip().lower() == "sold" and not can_view_sold:
        p = drop_groups(p, ["price"])

    def build() -> dict:
        qs, _ = search_queryset(p, allow_delisted=allow_delisted, skip=["home_type"])
        return {"property_types": type_options(_by_label(qs))}

    key = "swr:property-types:" + _cache_key(p, allow_delisted, can_view_sold)
    return swr_get(key, build, fresh=FACETS_CACHE_TTL, keep=FACETS_KEEP_SECONDS)


def _build_listing_facets(p, *, allow_delisted: bool, can_view_sold: bool) -> dict:
    selected = selected_home_types(p)
    txn = (p.get("transaction_type") or "sale").strip().lower()

    # Signed-out viewers see sold listings as locked cards, so they get the
    # counts too, but no sold price range and no price filtering (either would
    # reveal sale prices); the filter view drops their price params the same way.
    locked_sold = txn == "sold" and not can_view_sold
    if locked_sold:
        p = drop_groups(p, ["price"])

    total_qs, price_field = search_queryset(p, allow_delisted=allow_delisted)
    base_qs, _ = search_queryset(p, allow_delisted=allow_delisted, skip=["home_type"], ignore_scoped=True)
    active_scoped = [g for g in SCOPED_GROUPS if group_is_set(p, g)]
    scoped_types = [
        t for t in SEARCH_HOME_TYPES
        if any(t in FILTER_GROUPS[g].applies_to for g in active_scoped)
    ]

    def facet_qs(group):
        qs, _ = search_queryset(p, allow_delisted=allow_delisted, skip=[group])
        applies_to = FILTER_GROUPS[group].applies_to
        if applies_to and selected:
            own = [t for t in selected if group_of(t) in applies_to]
            qs = qs.filter(home_type_in(own)) if own else qs.none()
        return qs

    def grouped(qs, field):
        return list(qs.values(field).annotate(n=Count("id")).order_by())

    visible = visible_groups(selected)
    conditional = {}
    if "unit_floor" in visible:
        conditional["unit_floor"] = {key: unit_floor_q([key]) for key in UNIT_FLOOR_OPTIONS}
    if "basement" in visible:
        conditional["basement"] = {key: basement_q(key) for key in BASEMENT_OPTIONS}
    if "garages" in visible:
        conditional["garages"] = {str(n): Q(garages__gte=n) for n in GARAGE_OPTIONS}
    if "parking" in visible:
        conditional["parking"] = {str(n): Q(parking_total__gte=n) for n in (1, 2)}
    if "units" in visible:
        conditional["units"] = {key: units_q([key]) for key in UNIT_OPTIONS}
    if "lot_acres" in visible:
        conditional["lot_acres"] = {key: lot_acres_q([key]) for key, _, _ in LOT_ACRE_BUCKETS}
    if "locker" in visible:
        conditional["locker"] = {"1": LOCKER_Q}

    def on_results(group) -> bool:
        """True when ``facet_qs(group)`` is simply the results: the filter is
        not set, so leaving it out changes nothing, and every picked type has it."""
        applies_to = FILTER_GROUPS[group].applies_to
        return not group_is_set(p, group) and (
            not applies_to or not selected or all(group_of(t) in applies_to for t in selected)
        )

    # Most options are counted over the results themselves. One pass reads them
    # all: a pass over the table is what costs, tens of seconds when the
    # database has to fetch it from disk.
    shared_fields = {
        "beds": "beds_main",
        "beds_plus": "beds_extra",
        "baths": "bathrooms_total_integer",
        "common_interest": "common_interest",
        **({"storeys": "storeys_label"} if "storeys" in visible else {}),
    }
    shared_fields = {group: name for group, name in shared_fields.items() if on_results(group)}
    shared_options = {
        (group, key): q
        for group, options in conditional.items() if on_results(group)
        for key, q in options.items()
    }

    def shared_rows():
        return list(
            with_bed_split(total_qs)
            .values(*shared_fields.values())
            .annotate(n=Count("id"), low=Min(price_field), high=Max(price_field))
            .order_by()
        )

    def own(group, job):
        """``job`` when the shared pass does not already cover ``group``."""
        return None if group in shared_fields else job

    # Every count this payload needs, run side by side (see _run_jobs).
    jobs = {
        "tab:sale": lambda: _count(tab_params(p, "sale"), allow_delisted),
        "tab:rent": lambda: _count(tab_params(p, "rent"), allow_delisted),
        "total": lambda: cached_count(p, allow_delisted=allow_delisted, qs=total_qs),
        "by_type": lambda: _by_label(base_qs),
        "beds": own("beds", lambda: grouped(with_bed_split(facet_qs("beds")), "beds_main")),
        "beds_plus": own("beds_plus", lambda: grouped(with_bed_split(facet_qs("beds_plus")), "beds_extra")),
        "baths": own("baths", lambda: grouped(facet_qs("baths"), "bathrooms_total_integer")),
        "common_interest": own("common_interest", lambda: grouped(facet_qs("common_interest"), "common_interest")),
        "tab:sold": lambda: _count(tab_params(p, "sold"), allow_delisted),
    }
    for t in scoped_types:
        jobs[f"type:{t}"] = (lambda t=t: _count(p.with_values(home_type=t), allow_delisted))
    if "storeys" in visible:
        jobs["storeys"] = own("storeys", lambda: grouped(facet_qs("storeys"), "storeys_label"))
    for group, options in conditional.items():
        if (group, next(iter(options))) not in shared_options:
            jobs[f"cond:{group}"] = (lambda group=group, options=options: _conditional_counts(facet_qs(group), options))
    price_shared = bool(shared_fields) and on_results("price")
    if not price_shared:
        jobs["price"] = lambda: facet_qs("price").aggregate(min=Min(price_field), max=Max(price_field))
    if shared_fields:
        jobs["shared"] = shared_rows
    if shared_options:
        jobs["shared_options"] = lambda: _conditional_counts(total_qs, shared_options)
    done = _run_jobs({name: job for name, job in jobs.items() if job is not None})
    for group, name in shared_fields.items():
        done[group] = _totals_by(done["shared"], name)
    if price_shared:
        done["price"] = {
            "min": min((r["low"] for r in done["shared"] if r["low"] is not None), default=None),
            "max": max((r["high"] for r in done["shared"] if r["high"] is not None), default=None),
        }
    for option in done.get("shared_options", ()):
        group, value = option["value"]
        done.setdefault(f"cond:{group}", []).append({"value": value, "count": option["count"]})

    tabs = {"sale": done["tab:sale"], "rent": done["tab:rent"], "sold": done["tab:sold"]}
    total = done["total"]
    by_type: dict[str | None, int] = {}
    for row in done["by_type"]:
        group = group_of_row(row["home_type"], row["property_label"])
        by_type[group] = by_type.get(group, 0) + row["n"]
    if by_type.get(None):
        # Rows not classified yet: count them the way the filter finds them.
        by_type = {t: base_qs.filter(home_type_in([t])).count() for t in SEARCH_HOME_TYPES}
    home_types = [
        {"value": t, "count": done[f"type:{t}"] if t in scoped_types else by_type.get(t, 0)}
        for t in SEARCH_HOME_TYPES
    ]
    property_types = type_options(done["by_type"])
    if scoped_types:
        # A filter in use narrows the types it belongs to: count those with it.
        scoped_values = {
            t: [o["value"] for o in property_types if o["group"] == t] for t in scoped_types
        }
        narrowed = _run_jobs(
            {
                t: (lambda values=values: _by_label(
                    search_queryset(p.with_values(home_type=values), allow_delisted=allow_delisted)[0]
                ))
                for t, values in scoped_values.items()
                if values
            }
        )
        counts = {o["value"]: o["count"] for rows in narrowed.values() for o in type_options(rows)}
        for option in property_types:
            if option["group"] in narrowed:
                option["count"] = counts.get(option["value"], 0)
        property_types.sort(key=lambda o: (-o["count"], o["label"]))

    fields: dict[str, dict] = {
        "beds": {"options": _at_least_counts(done["beds"], "beds_main", BED_OPTIONS)},
        "beds_plus": {"options": _at_least_counts(done["beds_plus"], "beds_extra", BEDS_PLUS_OPTIONS)},
        "baths": {"options": _at_least_counts(done["baths"], "bathrooms_total_integer", BATH_OPTIONS)},
    }
    fields["common_interest"] = {"options": _ownership_options(done["common_interest"])}
    price_range = done["price"]
    fields["price"] = {
        "min": float(price_range["min"]) if price_range["min"] is not None and not locked_sold else None,
        "max": float(price_range["max"]) if price_range["max"] is not None and not locked_sold else None,
    }
    if "storeys" in done:
        by_label = {row["storeys_label"]: row["n"] for row in done["storeys"]}
        fields["storeys"] = {"options": [{"value": v, "count": by_label.get(v, 0)} for v in STOREY_LABELS]}
    for group in conditional:
        fields[group] = {"options": done[f"cond:{group}"]}

    # Hide a type filter that has no data for this search (unless in use).
    visible_fields = [
        g for g in visible
        if g not in fields
        or "options" not in fields[g]
        or group_is_set(p, g)
        or any(o["count"] for o in fields[g]["options"])
    ]

    empty_hint = None
    if total == 0:
        best = None
        for group in FILTER_GROUPS:
            if group in {"location", "home_type"} or not group_is_set(p, group):
                continue
            count = _count(p, allow_delisted, skip=[group])
            if count and (best is None or count > best[1]):
                best = (group, count)
        if best:
            empty_hint = {"remove": best[0], "would_give": best[1]}

    payload = {
        "tabs": tabs,
        "total": total,
        "home_type": home_types,
        "property_types": property_types,
        "fields": fields,
        "visible_fields": visible_fields,
        "empty_hint": empty_hint,
    }
    return payload
