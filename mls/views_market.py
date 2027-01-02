"""API endpoints added for the mls-v3 frontend gap list (G2, G3, G4, G13).

* GET /api/properties/facets/      - faceted counts for the current filter set
* GET /api/market/sold-trends/     - monthly sold aggregates via AMPRE OData
* GET /api/catalog-stats/bulk/     - per-city active-catalog aggregates
* GET /api/stats/platform/         - platform-wide social-proof figures
"""
from __future__ import annotations

import hashlib
import logging
import re
import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Iterable

from django.core.cache import cache
from django.db.models import Aggregate, Avg, Count, FloatField, Q
from django.utils import timezone
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    OpenApiTypes,
    extend_schema,
    inline_serializer,
)
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Property, PropertyInquiry
from .services.ampre_client import AmpreClientError, fetch_property_page
from .services.query_helpers import (
    STATUS_GROUPS,
    apply_structure_filters,
    _apply_location_filters,
    _build_search_q,
    cities_match_q,
    city_base_name,
    city_match_q,
    delisted_status_q,
    price_field_for,
    _apply_open_house_filters,
    home_type_q,
    viewer_can_see_delisted,
)


logger = logging.getLogger(__name__)


PRICE_BUCKETS: list[tuple[int, int | None]] = [
    (0, 500_000),
    (500_000, 750_000),
    (750_000, 1_000_000),
    (1_000_000, 1_500_000),
    (1_500_000, 2_000_000),
    (2_000_000, 3_000_000),
    (3_000_000, None),
]


def _apply_facet_filters(qs, params) -> Any:
    """Reuse the filter surface of PropertyFilterView so facets match results.

    Text ``search`` is applied the same way as listings filter so status-tab
    counts stay aligned with ``?q=…`` result totals. Polygon stays out —
    geo facets are expensive and rare on the listings strip.
    """
    if params.get("status"):
        qs = qs.filter(standard_status=params.get("status", "").strip())
    if params.get("city"):
        cities = [c.strip() for c in params.get("city", "").split(",") if c.strip()]
        if cities:
            qs = qs.filter(cities_match_q(cities))
    search_term = (params.get("search") or "").strip()
    if search_term:
        qs = qs.filter(_build_search_q(search_term))
    if params.get("has_lease") in ("true", "1", "True"):
        qs = qs.filter(Q(lease_amount__gt=0) | Q(total_actual_rent__gt=0))
    # Buy / Rent split - the same rules as PropertyFilterView, so each status
    # tab's count matches the listings it links to.
    from mls.services.listing_search import transaction_q

    txn_q = transaction_q((params.get("transaction_type") or "").strip().lower())
    if txn_q is not None:
        qs = qs.filter(txn_q)
    qs, price_field = price_field_for(qs, params)
    try:
        if params.get("price_min"):
            qs = qs.filter(**{f"{price_field}__gte": int(params.get("price_min"))})
        if params.get("price_max"):
            qs = qs.filter(**{f"{price_field}__lte": int(params.get("price_max"))})
        if params.get("beds_min"):
            qs = qs.filter(bedrooms_total__gte=int(params.get("beds_min")))
        if params.get("baths_min"):
            qs = qs.filter(bathrooms_total_integer__gte=int(params.get("baths_min")))
        if params.get("sqft_min"):
            qs = qs.filter(building_area_total__gte=int(params.get("sqft_min")))
        if params.get("sqft_max"):
            qs = qs.filter(building_area_total__lte=int(params.get("sqft_max")))
        if params.get("year_built_min"):
            int(params.get("year_built_min"))
        if params.get("garages_min"):
            int(params.get("garages_min"))
        if params.get("stories_min"):
            int(params.get("stories_min"))
    except (TypeError, ValueError):
        return None
    qs = apply_structure_filters(qs, params)
    sub_types: list[str] = []
    for raw in params.getlist("property_sub_type") if hasattr(params, "getlist") else [params.get("property_sub_type", "")]:
        for value in str(raw or "").split(","):
            cleaned = value.strip()
            if cleaned and cleaned not in sub_types:
                sub_types.append(cleaned)
    if sub_types:
        qs = qs.filter(property_sub_type__in=sub_types)
    home_q = home_type_q(params)
    if home_q is not None:
        qs = qs.filter(home_q)
    # postal_code (CSV of FSAs / full codes) uses the same helper as the filter
    # view, so a postal-scoped listings page gets postal-scoped tab counts.
    if params.get("postal_code"):
        qs = _apply_location_filters(qs, {"postal_code": params.get("postal_code")})
    return qs


class PropertyFacetsAPIView(APIView):
    """GET /api/properties/facets/ - counts per status, sub-type, price bucket."""

    permission_classes = [AllowAny]

    @extend_schema(
        summary="Faceted counts for the current property filter set",
        description=(
            "Accepts the same filters as GET /api/properties/filter/ and returns "
            "counts per standard_status, per property_sub_type, and per price bucket. "
            "Powers the status tabs and refinement chips on the listings page."
        ),
        parameters=[
            OpenApiParameter("city", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("status", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("has_lease", OpenApiTypes.BOOL, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("transaction_type", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False, description="'sale' or 'rent'; 'rent' also moves price filters to lease_amount."),
            OpenApiParameter("price_min", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("price_max", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("beds_min", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("baths_min", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("property_sub_type", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("sqft_min", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("sqft_max", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("year_built_min", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("garages_min", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("stories_min", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("basement", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("postal_code", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False, description="CSV of FSAs (L7A) and/or full codes (L7A3K9)."),
        ],
        responses={
            200: OpenApiResponse(
                response=inline_serializer(
                    name="PropertyFacetsResponse",
                    fields={
                        "status": serializers.DictField(child=serializers.IntegerField()),
                        "status_group": serializers.DictField(
                            child=serializers.IntegerField(),
                            help_text="Counts for 'active', 'sold' and 'de-listed'; always all three keys.",
                        ),
                        "property_sub_type": serializers.DictField(child=serializers.IntegerField()),
                        "price_buckets": serializers.ListField(child=serializers.DictField()),
                        "open_house": serializers.IntegerField(),
                    },
                )
            ),
            400: OpenApiResponse(description="Invalid filter parameter."),
        },
        auth=[],
    )
    def get(self, request):
        from django.core.cache import cache

        from mls.services.unified_listings import is_non_mls_transaction, non_mls_facets

        if is_non_mls_transaction(request.GET):
            txn = str(request.GET.get("transaction_type") or "").strip().lower()
            # Describes the whole public inventory (not the current filters), so
            # one short-lived cache entry per transaction type is enough.
            return Response(
                cache.get_or_set(
                    f"non_mls_facets:v2:{txn}",
                    lambda: non_mls_facets(inventory_kind=txn),
                    300,
                )
            )

        allow_delisted = viewer_can_see_delisted(request.user)
        if str(request.GET.get("v") or "") == "2":
            # Listings page: tab counts, result total and per-option counts,
            # from the same filter as the results (listing_search).
            from mls.services.listing_search import SearchParamError, listing_facets, property_type_facet
            from mls.services.sold_access import viewer_can_view_sold

            only_types = request.GET.get("part") == "property_types"
            try:
                payload = (property_type_facet if only_types else listing_facets)(
                    request.GET,
                    allow_delisted=allow_delisted,
                    can_view_sold=viewer_can_view_sold(request.user),
                )
            except SearchParamError as exc:
                return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            return Response(payload)

        if _apply_facet_filters(Property.objects.all(), request.GET) is None:
            return Response(
                {"error": "One of the numeric filters is not an integer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Never cached before: a whole-catalogue build took 15-35 s on every
        # call. Served stale while one refresh runs in the background.
        from mls.services.listing_search import count_cache_key
        from mls.services.swr_cache import swr_get

        params = request.GET.copy()
        key = "legacy-facets:v1:" + count_cache_key(params, allow_delisted).rsplit(":", 1)[-1]
        payload = swr_get(
            key,
            lambda: legacy_facets(params, allow_delisted=allow_delisted),
            fresh=LEGACY_FACETS_FRESH_SECONDS,
            keep=LEGACY_FACETS_KEEP_SECONDS,
        )
        return Response(payload)


LEGACY_FACETS_FRESH_SECONDS = 5 * 60
LEGACY_FACETS_KEEP_SECONDS = 6 * 60 * 60


def legacy_facets(params, *, allow_delisted: bool) -> dict[str, Any]:
    """The v1 facets payload: status, sub-type, price-bucket and open-house counts."""
    qs = _apply_facet_filters(Property.objects.all(), params)
    # Public viewers never see delisted inventory in facet counts / tabs.
    if not allow_delisted:
        qs = qs.exclude(delisted_status_q())

    status_counts = {
        (row["standard_status"] or "Unknown"): row["count"]
        for row in qs.values("standard_status").annotate(count=Count("id")).order_by()
    }
    # Fixed status tabs (For Sale / Sold / De-listed): every group is always
    # present, zero included, and rows whose status belongs to no group
    # (test data, "Unknown") are counted nowhere.
    status_group_counts = {group: 0 for group in STATUS_GROUPS}
    for raw_status, count in status_counts.items():
        normalized = raw_status.strip().lower()
        for group, statuses in STATUS_GROUPS.items():
            if normalized in statuses:
                status_group_counts[group] += count
                break
    if not allow_delisted:
        status_group_counts["de-listed"] = 0
    sub_type_counts = {
        (row["property_sub_type"] or "Unknown"): row["count"]
        for row in qs.exclude(property_sub_type__isnull=True)
        .exclude(property_sub_type__exact="")
        .values("property_sub_type")
        .annotate(count=Count("id"))
        .order_by("-count")[:40]
    }

    # Every price bucket in one pass instead of one COUNT each.
    bucket_filters = {}
    for index, (lo, hi) in enumerate(PRICE_BUCKETS):
        cond = Q(list_price__gte=lo)
        if hi is not None:
            cond &= Q(list_price__lt=hi)
        bucket_filters[f"b{index}"] = Count("id", filter=cond)
    bucket_counts = qs.order_by().aggregate(**bucket_filters) if bucket_filters else {}
    price_buckets: list[dict[str, Any]] = [
        {"min": lo, "max": hi, "count": bucket_counts.get(f"b{index}") or 0}
        for index, (lo, hi) in enumerate(PRICE_BUCKETS)
    ]

    # Listings with an upcoming open house (today onwards) under the same
    # filters — powers the "Open house" status tab. Reuses the exact helper
    # PropertyFilterView applies for has_open_house=1, so the tab count and
    # the result it links to cannot disagree. distinct() is applied inside
    # the helper because the open_houses join duplicates rows.
    open_house_count = _apply_open_house_filters(qs, {"has_open_house": "1"}).count()

    return {
        "status": status_counts,
        "status_group": status_group_counts,
        "property_sub_type": sub_type_counts,
        "price_buckets": price_buckets,
        "open_house": open_house_count,
    }


# Catalogue-wide stats (/communities, the city picker, every city's figures).
# A build is hundreds of queries, so a visitor never waits for one after the
# first: entries are served stale while one refresh runs, and
# warm_catalog_stats (beat) rebuilds them before they would go cold.
CATALOG_STATS_FRESH_SECONDS = 15 * 60
CATALOG_STATS_KEEP_SECONDS = 6 * 60 * 60


def cached_site_community_stats() -> list[dict[str, Any]]:
    from mls.services.swr_cache import swr_get

    return swr_get(
        SITE_COMMUNITIES_CACHE_KEY, _site_community_stats,
        fresh=CATALOG_STATS_FRESH_SECONDS, keep=CATALOG_STATS_KEEP_SECONDS,
    )


def cached_city_counts() -> list[dict[str, Any]]:
    from mls.services.swr_cache import swr_get

    return swr_get(
        CITY_COUNTS_CACHE_KEY, _all_city_counts,
        fresh=CITY_COUNTS_TTL, keep=CATALOG_STATS_KEEP_SECONDS,
    )


def _all_cities_payload() -> dict[str, Any]:
    return {"scope": "all", "results": _active_stats_all_cities()}


def cached_all_cities_stats() -> dict[str, Any]:
    from mls.services.swr_cache import swr_get

    return swr_get(
        ALL_CITIES_CACHE_KEY, _all_cities_payload,
        fresh=CATALOG_STATS_FRESH_SECONDS, keep=CATALOG_STATS_KEEP_SECONDS,
    )


def warm_catalog_stats() -> dict[str, Any]:
    """Rebuild the catalogue-wide stats now (beat), so no visitor builds them."""
    import time as _time

    from mls.services.swr_cache import store

    report: dict[str, Any] = {}
    for key, build in (
        (SITE_COMMUNITIES_CACHE_KEY, _site_community_stats),
        (CITY_COUNTS_CACHE_KEY, _all_city_counts),
        (ALL_CITIES_CACHE_KEY, _all_cities_payload),
    ):
        started = _time.monotonic()
        try:
            store(key, build(), CATALOG_STATS_KEEP_SECONDS)
            report[key] = round(_time.monotonic() - started, 1)
        except Exception as exc:  # noqa: BLE001 - one failure must not stop the rest
            logger.exception("warming %s failed", key)
            report[key] = f"failed: {exc.__class__.__name__}"
    return report


def _parse_window_months(value: str | None, default: int = 12) -> int:
    if not value:
        return default
    try:
        cleaned = int(str(value).strip().lower().replace("m", ""))
    except ValueError:
        return default
    return max(1, min(cleaned, 36))


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    return float(statistics.median(values))


# A close price below a third or above triple the list price is a data error
# (usually a $1 placeholder list price), not a real sale-to-list outcome.
RATIO_SANITY_MIN = 0.3
RATIO_SANITY_MAX = 3.0


def _month_key(dt: datetime) -> str:
    return f"{dt.year:04d}-{dt.month:02d}"


def _parse_ampre_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None


GTA_CITIES: list[str] = [
    "Toronto",
    "Mississauga",
    "Brampton",
    "Vaughan",
    "Markham",
    "Richmond Hill",
    "Oakville",
    "Burlington",
    "Ajax",
    "Pickering",
    "Whitby",
    "Oshawa",
    "Milton",
    # The rest of the GTA's municipalities (Peel, Halton, York, Durham).
    "Caledon",
    "Halton Hills",
    "Aurora",
    "Newmarket",
    "King",
    "Whitchurch-Stouffville",
    "East Gwillimbury",
    "Georgina",
    "Clarington",
    "Uxbridge",
    "Scugog",
    "Brock",
]


def ampre_city_filter(city: str) -> str:
    """OData test for one AMPRE city: the name itself or a spelling that adds
    a district or community after a space ("Toronto C08"). A bare
    ``startswith`` also took Kingston for "King" and Brockville for "Brock"."""
    quoted = (city or "").strip().replace("'", "''")
    return f"(City eq '{quoted}' or startswith(City,'{quoted} '))"

MARKET_CITIES_CACHE_KEY = "market-cities:v2"
MARKET_CITIES_CACHE_TTL = 60 * 30


def _city_base_name(raw: str) -> str:
    """Strip neighbourhood and district qualifiers: 'Toronto (Annex)' and
    'Toronto C01' → 'Toronto'."""
    return city_base_name(raw)


def _market_cities_from_db(limit: int = 24) -> list[dict[str, Any]]:
    """Distinct Ontario cities with inventory, collapsed to base names."""
    rows = (
        Property.objects.exclude(city__isnull=True)
        .exclude(city__exact="")
        .filter(Q(state_or_province__iexact="ON") | Q(state_or_province__istartswith="Ontario"))
        .values("city")
        .annotate(
            listing_count=Count("id"),
            active_count=Count("id", filter=Q(standard_status__iexact="Active")),
        )
        .order_by("-active_count", "-listing_count")[:800]
    )

    preferred = {name.lower(): name for name in GTA_CITIES}
    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        base = _city_base_name(str(row["city"] or ""))
        if len(base) < 2:
            continue
        key = base.lower()
        # Prefer the canonical GTA spelling when we know it.
        name = preferred.get(key, base)
        bucket = buckets.get(key)
        if bucket is None:
            buckets[key] = {
                "name": name,
                "active_count": int(row["active_count"] or 0),
                "listing_count": int(row["listing_count"] or 0),
            }
        else:
            bucket["active_count"] += int(row["active_count"] or 0)
            bucket["listing_count"] += int(row["listing_count"] or 0)
            if preferred.get(key):
                bucket["name"] = preferred[key]

    ranked = sorted(
        buckets.values(),
        key=lambda item: (-item["active_count"], -item["listing_count"], item["name"].lower()),
    )
    # Keep cities that actually have inventory; prefer ones with actives first.
    usable = [item for item in ranked if item["listing_count"] > 0]
    return usable[: max(1, min(limit, 40))]


ALL_CITIES_CACHE_KEY = "catalog-stats-bulk:v8:all"
# High enough for every Ontario city with a listing: the search panel offers
# all of them, and 500 cut off a few hundred small towns.
ALL_CITIES_MAX = 2000


def _active_stats_all_cities() -> list[dict[str, Any]]:
    """Active-catalog figures for every Ontario city with priced active listings.

    One pass over the active catalogue, grouped by base city name
    ('Toronto (Annex)' and 'Toronto C01' count as Toronto), busiest first.
    Same figures as the per-city rows; sold data is left out because one
    AMPRE query per few hundred cities is too slow for a list page.
    """
    preferred = {name.lower(): name for name in GTA_CITIES}
    prices: dict[str, list[float]] = defaultdict(list)
    ppsf: dict[str, list[float]] = defaultdict(list)
    names: dict[str, str] = {}
    rows = (
        Property.objects.filter(standard_status__iexact="Active", list_price__gt=0)
        # Same Ontario scope as the Market Insights city list.
        .filter(Q(state_or_province__iexact="ON") | Q(state_or_province__istartswith="Ontario"))
        .exclude(city__isnull=True)
        .exclude(city__exact="")
        .values_list("city", "list_price", "living_area")
    )
    for raw_city, lp, la in rows.iterator(chunk_size=5000):
        base = _city_base_name(str(raw_city or ""))
        if len(base) < 2:
            continue
        key = base.lower()
        try:
            price = float(lp)
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        names.setdefault(key, preferred.get(key, base))
        prices[key].append(price)
        try:
            area = float(la) if la else 0.0
        except (TypeError, ValueError):
            area = 0.0
        if area > 0:
            ppsf[key].append(price / area)

    results = [
        {
            "city": names[key],
            "active_count": len(values),
            "median_list_price": _median(values),
            "mean_list_price": round(sum(values) / len(values), 2),
            "median_price_per_sqft": _median(ppsf.get(key, [])),
            "sold_count_90d": None,
            "median_sold_price_90d": None,
            "avg_sold_price_90d": None,
        }
        for key, values in prices.items()
    ]
    results.sort(key=lambda row: (-row["active_count"], row["city"].lower()))
    return results[:ALL_CITIES_MAX]


SITE_COMMUNITIES_CACHE_KEY = "catalog-stats-bulk:v3:communities"
# The card's sold row and its "Sold Data" link both use this window.
SITE_COMMUNITIES_SOLD_DAYS = 90


def _community_search(name: str, **params: Any):
    """The listings page's own queryset for one community.

    Built with the same ``search_queryset`` the listings page, its tab counts
    and the map use, from the same parameters a card's links send, so the
    number on the card is the number the visitor sees after clicking it.
    """
    from django.http import QueryDict

    from mls.services.listing_search import search_queryset

    query = QueryDict(mutable=True)
    query.update({"city": name, **{key: str(value) for key, value in params.items()}})
    return search_queryset(query, allow_delisted=False)


def _positive_floats(values) -> list[float]:
    out: list[float] = []
    for value in values:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number > 0:
            out.append(number)
    return out


class _Median(Aggregate):
    """PostgreSQL's exact median (the same value ``statistics.median`` gives)."""

    function = "PERCENTILE_CONT"
    name = "Median"
    template = "%(function)s(0.5) WITHIN GROUP (ORDER BY %(expressions)s)"
    output_field = FloatField()


# Tabs of a site community card: (field prefix, search params, price field).
_COMMUNITY_TABS = (
    ("active", {"transaction_type": "sale", "status_group": "active"}, None),
    ("rent", {"transaction_type": "rent", "status_group": "active"}, None),
    (
        "sold",
        {
            "transaction_type": "sold",
            "status_group": "sold",
            "sold_within_days": SITE_COMMUNITIES_SOLD_DAYS,
        },
        "close_price",
    ),
)


def _community_tab_figures(names: list[str], params: dict, price_override: str | None) -> list[tuple]:
    """(count, median, mean) per community for one tab, in ONE query.

    The tab's search (everything but the city) is built once; each community
    is then a FILTER on the count / median / mean aggregates, using the same
    ``city_match_q`` the listings page applies for ``?city=<name>``. One pass
    over the tab's rows replaces ~6 scans per community.
    """
    from django.db.models.functions import Cast
    from django.http import QueryDict

    from mls.services.listing_search import search_queryset
    from mls.services.query_helpers import city_match_q

    query = QueryDict(mutable=True)
    query.update({key: str(value) for key, value in params.items()})
    base, price_field = search_queryset(query, allow_delisted=False)
    price_field = price_override or price_field
    city_qs = [city_match_q(name) for name in names]
    any_city = Q()
    for q in city_qs:
        any_city |= q
    price = Cast(price_field, FloatField())
    priced = Q(**{f"{price_field}__gt": 0})
    aggregates: dict[str, Any] = {}
    for i, q in enumerate(city_qs):
        aggregates[f"n{i}"] = Count("pk", filter=q)
        aggregates[f"m{i}"] = _Median(price, filter=q & priced)
        aggregates[f"a{i}"] = Avg(price, filter=q & priced)
    row = base.filter(any_city).order_by().aggregate(**aggregates)
    out = []
    for i in range(len(names)):
        median, mean = row[f"m{i}"], row[f"a{i}"]
        out.append((
            int(row[f"n{i}"] or 0),
            float(median) if median is not None else None,
            round(float(mean), 2) if mean is not None else None,
        ))
    return out


def _site_community_stats() -> list[dict[str, Any]]:
    """Figures for every site community: three grouped queries on PostgreSQL.

    Same numbers as ``_site_community_stats_one_by_one`` (kept for SQLite,
    which has no PERCENTILE_CONT), which ran ~500 searches, one of them seven
    minutes for Toronto on a busy database.
    """
    from django.db import connection

    from mls.site_communities import SITE_COMMUNITIES

    if connection.vendor != "postgresql":
        return _site_community_stats_one_by_one()
    names = list(SITE_COMMUNITIES)
    tabs = {prefix: _community_tab_figures(names, params, price) for prefix, params, price in _COMMUNITY_TABS}
    results = []
    for i, name in enumerate(names):
        active_count, median_list, mean_list = tabs["active"][i]
        rent_count, median_rent, avg_rent = tabs["rent"][i]
        sold_count, median_sold, avg_sold = tabs["sold"][i]
        results.append({
            "city": name,
            "active_count": active_count,
            "median_list_price": median_list,
            "mean_list_price": mean_list,
            "rent_count": rent_count,
            "median_rent": median_rent,
            "avg_rent": avg_rent,
            "sold_count_90d": sold_count,
            "median_sold_price_90d": median_sold,
            "avg_sold_price_90d": avg_sold,
        })
    return results


def _site_community_stats_one_by_one() -> list[dict[str, Any]]:
    """Figures for exactly the communities the website lists, in order.

    Each name comes from mls/site_communities.py; one with no listings is
    still returned, with zeros, so the list never changes shape.

    - Active: the "For sale" tab of ``/listings?city=<name>``, the card's
      "View Listings" link. Homes only, sale only (no rentals), and the
      average and median are of those asking prices.
    - Rent: the "For rent" tab of the same search; the average and median
      are of the monthly rents the listings page shows.
    - Sold: the "Sold" tab of the same search limited to the last
      ``SITE_COMMUNITIES_SOLD_DAYS`` days, the card's "Sold Data" link.

    Towns filed under another city (Bolton) use the listings search's own
    matcher, so they agree too.
    """
    from mls.site_communities import SITE_COMMUNITIES

    results = []
    for name in SITE_COMMUNITIES:
        active, price_field = _community_search(name, transaction_type="sale", status_group="active")
        prices = _positive_floats(active.values_list(price_field, flat=True).iterator(chunk_size=5000))
        rentals, rent_field = _community_search(name, transaction_type="rent", status_group="active")
        rents = _positive_floats(rentals.values_list(rent_field, flat=True).iterator(chunk_size=5000))
        sold, _ = _community_search(
            name,
            transaction_type="sold",
            status_group="sold",
            sold_within_days=SITE_COMMUNITIES_SOLD_DAYS,
        )
        sold_count = sold.count()
        sold_prices = _positive_floats(sold.values_list("close_price", flat=True).iterator(chunk_size=5000))
        results.append({
            "city": name,
            "active_count": active.count(),
            "median_list_price": _median(prices),
            "mean_list_price": round(sum(prices) / len(prices), 2) if prices else None,
            "rent_count": rentals.count(),
            "median_rent": _median(rents),
            "avg_rent": round(sum(rents) / len(rents), 2) if rents else None,
            "sold_count_90d": sold_count,
            "median_sold_price_90d": _median(sold_prices),
            "avg_sold_price_90d": round(sum(sold_prices) / len(sold_prices), 2) if sold_prices else None,
        })
    return results


CITY_COUNTS_CACHE_KEY = "catalog-city-counts:v2"
CITY_COUNTS_TTL = 60 * 30

# The listings page's three tabs, as a site community card's links send them.
_CITY_COUNT_TABS = {
    "sale_count": {"transaction_type": "sale", "status_group": "active"},
    "rent_count": {"transaction_type": "rent", "status_group": "active"},
    "sold_count_90d": {
        "transaction_type": "sold",
        "status_group": "sold",
        "sold_within_days": SITE_COMMUNITIES_SOLD_DAYS,
    },
}


def _all_city_counts() -> list[dict[str, Any]]:
    """For sale, for rent and 90-day sold counts for every Ontario city.

    The search panel's city picker shows a count beside each city for the tab
    it is on. The 86 site communities get theirs from ``_site_community_stats``
    (one search per city); for every city that is too many searches, so each
    tab here is one search over the whole catalogue (the listings page's own
    queryset, so the rules match) grouped by base city name: "Toronto (Annex)"
    and "Toronto C01" count as Toronto.
    """
    from django.http import QueryDict

    from mls.services.listing_search import search_queryset

    preferred = {name.lower(): name for name in GTA_CITIES}
    names: dict[str, str] = {}
    counts: dict[str, dict[str, int]] = defaultdict(lambda: {field: 0 for field in _CITY_COUNT_TABS})
    for field, params in _CITY_COUNT_TABS.items():
        query = QueryDict(mutable=True)
        query.update({key: str(value) for key, value in params.items()})
        qs, _ = search_queryset(query, allow_delisted=False)
        rows = (
            qs.filter(Q(state_or_province__iexact="ON") | Q(state_or_province__istartswith="Ontario"))
            .exclude(city__isnull=True)
            .exclude(city__exact="")
            .order_by()
            .values("city")
            .annotate(n=Count("pk"))
            .values_list("city", "n")
        )
        for raw_city, n in rows:
            base = _city_base_name(str(raw_city or ""))
            if len(base) < 2:
                continue
            key = base.lower()
            names.setdefault(key, preferred.get(key, base))
            counts[key][field] += int(n)
    results = [{"city": names[key], **values} for key, values in counts.items()]
    results.sort(key=lambda row: (-(row["sale_count"] + row["rent_count"]), row["city"].lower()))
    return results


MARKET_COMMUNITIES_CACHE_TTL = 60 * 30

# Board codes in front of a community name: Ottawa's "4101 - Ottawa Centre".
_COMMUNITY_CODE = re.compile(r"^\s*\d{2,5}\s*-\s*")
# Most board spellings one cleaned community may stand for.
MAX_COMMUNITY_CODES = 12


def clean_community(name: str | None) -> str:
    """A community as people say it: "4101 - Ottawa Centre" -> "Ottawa Centre".

    Several board codes can share one name (Ottawa Centre is 4101, 4102 and
    4103); the picker lists it once and community_variants() finds them all.
    """
    raw = (name or "").strip()
    cleaned = _COMMUNITY_CODE.sub("", raw).strip()
    return cleaned or raw


def community_variants(city: str, community: str | None) -> list[str]:
    """Every board spelling of a community in a city, for exact CityRegion
    filters: "Ottawa Centre" -> ["4101 - Ottawa Centre", "4102 - Ottawa Centre", ...].

    Read from this site's listings (active and sold), cached; the name itself
    is always included, so a community spelled without a code still matches.
    """
    label = clean_community(community)
    if not label:
        return []
    key = "market:community-variants:" + hashlib.sha1(f"{(city or '').lower()}|{label.lower()}".encode()).hexdigest()
    cached = cache.get(key)
    if isinstance(cached, list):
        return cached
    variants: list[str] = [label]
    seen = {label.lower()}
    try:
        rows = (
            Property.objects.filter(city_match_q(city), city_region__icontains=label)
            .values_list("city_region", flat=True)
            .distinct()[:200]
        )
        for raw in rows:
            name = (raw or "").strip()
            if name and name.lower() not in seen and clean_community(name).lower() == label.lower():
                seen.add(name.lower())
                variants.append(name)
    except Exception:  # pragma: no cover - a lookup failure still filters by the name itself
        logger.warning("community variants lookup failed for %s / %s", city, label, exc_info=True)
    variants = variants[:MAX_COMMUNITY_CODES]
    cache.set(key, variants, MARKET_COMMUNITIES_CACHE_TTL)
    return variants


def _community_clause(city: str, community: str | None) -> str:
    """OData filter for a community under any of its board spellings."""
    names = community_variants(city, community)
    if not names:
        return ""
    parts = [f"CityRegion eq '{name.replace(chr(39), chr(39) * 2)}'" for name in names]
    return f" and ({' or '.join(parts)})"


def _active_communities(city: str) -> list[dict[str, Any]]:
    """Every community (TRREB ``CityRegion``) with active listings in a city.

    The listing's own ``city_region`` wins; a DDF spelling such as
    'Toronto (Annex)' supplies it when that is blank. Names that are just the
    city itself are left out. Busiest first.
    """
    city = (city or "").strip()
    rows = (
        Property.objects.filter(city_match_q(city), standard_status__iexact="Active")
        .values("city_region", "city")
        .annotate(n=Count("id"))
    )
    counts: dict[str, int] = defaultdict(int)
    names: dict[str, str] = {}
    for row in rows:
        name = (row["city_region"] or "").strip()
        if not name:
            raw_city = (row["city"] or "").strip()
            if " (" in raw_city and raw_city.endswith(")"):
                name = raw_city.split(" (", 1)[1][:-1].strip()
        name = clean_community(name)
        if len(name) < 2 or name.lower() == city.lower():
            continue
        key = name.lower()
        names.setdefault(key, name)
        counts[key] += int(row["n"] or 0)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], names[item[0]].lower()))
    return [{"name": names[key], "active_count": n} for key, n in ranked]


class MarketCommunitiesAPIView(APIView):
    """GET /api/market/communities/?city= — the Market Trends community picker."""

    permission_classes = [AllowAny]

    @extend_schema(
        summary="Communities with active listings in a city",
        description=(
            "Every community (TRREB CityRegion) with active listings in the city, "
            "busiest first. Public: comes from this site's catalogue, not the sold feed."
        ),
        parameters=[OpenApiParameter("city", OpenApiTypes.STR, OpenApiParameter.QUERY, required=True)],
        responses={
            200: OpenApiResponse(
                response=inline_serializer(
                    name="MarketCommunitiesResponse",
                    fields={
                        "city": serializers.CharField(),
                        "communities": serializers.ListField(child=serializers.DictField()),
                    },
                )
            ),
            400: OpenApiResponse(description="city is required."),
        },
        auth=[],
    )
    def get(self, request):
        city = (request.query_params.get("city") or "").strip()[:60]
        if len(city) < 2:
            return Response({"error": "city is required."}, status=status.HTTP_400_BAD_REQUEST)
        digest = hashlib.md5(city.lower().encode()).hexdigest()
        cache_key = f"market-communities:v1:{digest}"
        payload = cache.get(cache_key)
        if payload is None:
            payload = {"city": city, "communities": _active_communities(city)}
            cache.set(cache_key, payload, MARKET_COMMUNITIES_CACHE_TTL)
        return Response(payload)


class MarketCitiesAPIView(APIView):
    """GET /api/market/cities/ — cities for the Market Insights dropdown."""

    permission_classes = [AllowAny]

    @extend_schema(
        summary="Cities available for market insights",
        description=(
            "Returns Ontario cities present in the MLS feed, collapsed from "
            "neighbourhood-qualified spellings (e.g. 'Toronto (Annex)' → 'Toronto') "
            "and ordered by active inventory. Powers the Market Insights city filter."
        ),
        parameters=[
            OpenApiParameter(
                "limit",
                OpenApiTypes.INT,
                OpenApiParameter.QUERY,
                required=False,
                description="Max cities to return (default 24, max 40).",
            ),
        ],
        responses={
            200: OpenApiResponse(
                response=inline_serializer(
                    name="MarketCitiesResponse",
                    fields={
                        "cities": serializers.ListField(child=serializers.DictField()),
                    },
                )
            ),
        },
        auth=[],
    )
    def get(self, request):
        try:
            limit = int(request.query_params.get("limit") or 24)
        except (TypeError, ValueError):
            limit = 24
        limit = max(1, min(limit, 40))

        cache_key = f"{MARKET_CITIES_CACHE_KEY}:{limit}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        cities = _market_cities_from_db(limit)
        if not cities:
            # Feed empty / filter too tight — still expose the known GTA set.
            cities = [
                {"name": name, "active_count": 0, "listing_count": 0} for name in GTA_CITIES[:limit]
            ]

        payload = {"cities": cities}
        cache.set(cache_key, payload, MARKET_CITIES_CACHE_TTL)
        return Response(payload)


def _sold_bucket() -> dict[str, list[float]]:
    return {"prices": [], "dom": [], "ratios": [], "count": []}


def _summarise_sold_bucket(b: dict[str, list[float]]) -> dict[str, Any]:
    over_asking = 0
    if b["ratios"]:
        over_asking = sum(1 for r in b["ratios"] if r > 1.0)
    return {
        "median_sold_price": _median(b["prices"]),
        "avg_sold_price": round(sum(b["prices"]) / len(b["prices"]), 2) if b["prices"] else None,
        "avg_days_on_market": (
            round(sum(b["dom"]) / len(b["dom"]), 1) if b["dom"] else None
        ),
        "sale_to_list_ratio": (
            round(sum(b["ratios"]) / len(b["ratios"]), 4) if b["ratios"] else None
        ),
        "over_asking_share": (
            round(over_asking / len(b["ratios"]), 4) if b["ratios"] else None
        ),
        "units_sold": int(sum(b["count"])),
    }


def _bucket_sold_rows(
    rows: Iterable[dict[str, Any]],
    requested_cities: Iterable[str] | None = None,
) -> tuple[dict[str, dict], dict[str, list[float]]]:
    """Group sold rows by (city, month) and return (per_city_month, per_city_total).

    Rows are folded back onto the city that was asked for. AMPRE splits Toronto
    across district-coded names ("Toronto C01", "Toronto W05"), which would
    otherwise become dozens of one-district series instead of the single
    "Toronto" line the chart asks for.
    """
    # Longest first, so "Richmond Hill" wins over a hypothetical "Richmond".
    wanted = sorted(
        ((c or "").strip() for c in (requested_cities or []) if (c or "").strip()),
        key=len,
        reverse=True,
    )

    def canonical(raw_city: str) -> str:
        lowered = raw_city.lower()
        for candidate in wanted:
            if lowered.startswith(candidate.lower()):
                return candidate
        return raw_city

    per_city_month: dict[str, dict[str, dict[str, list[float]]]] = defaultdict(
        lambda: defaultdict(_sold_bucket)
    )
    per_city_total: dict[str, dict[str, list[float]]] = defaultdict(_sold_bucket)
    for row in rows:
        close_price = row.get("ClosePrice")
        close_date_raw = row.get("CloseDate")
        list_price = row.get("ListPrice") or row.get("OriginalListPrice")
        entry_ts_raw = row.get("OriginalEntryTimestamp")
        city = canonical((row.get("City") or "").strip())
        close_dt = _parse_ampre_datetime(close_date_raw)
        if not close_dt or close_price in (None, 0) or not city:
            continue
        try:
            price = float(close_price)
        except (TypeError, ValueError):
            continue
        month = _month_key(close_dt)
        for bucket in (per_city_month[city][month], per_city_total[city]):
            bucket["prices"].append(price)
            bucket["count"].append(1.0)
            entry_dt = _parse_ampre_datetime(entry_ts_raw)
            if entry_dt:
                dom = (close_dt.date() - entry_dt.date()).days
                if dom >= 0:
                    bucket["dom"].append(float(dom))
            if list_price:
                try:
                    lp = float(list_price)
                    if lp > 0:
                        ratio = price / lp
                        # Placeholder list prices ($1) produce ratios in the
                        # hundreds of thousands. Three such rows out of 24,279
                        # moved the Toronto sale-to-list average from 0.99 to
                        # 55.85, so anything outside a plausible band is junk
                        # data rather than a real sale-to-list outcome.
                        if RATIO_SANITY_MIN <= ratio <= RATIO_SANITY_MAX:
                            bucket["ratios"].append(ratio)
                except (TypeError, ValueError):
                    pass
    return per_city_month, per_city_total


SOLD_SELECT_FIELDS = [
    "ListingKey",
    "City",
    "StandardStatus",
    "ClosePrice",
    "ListPrice",
    "OriginalListPrice",
    "CloseDate",
    "OriginalEntryTimestamp",
    "PropertySubType",
    "CityRegion",
]

# UI property-type keys -> AMPRE PropertySubType prefixes. Prefixes, not exact
# values: TRREB stores "Semi-Detached " with a trailing space, which an ``eq``
# filter silently misses.
SOLD_PROPERTY_TYPES: dict[str, list[str]] = {
    "detached": ["Detached"],
    "semi": ["Semi-Detached"],
    "townhouse": ["Att/Row/Townhouse"],
    "condo_townhouse": ["Condo Townhouse"],
    "condo_apartment": ["Condo Apartment"],
}
# Communities listed per city payload, most active first.
# The picker also lists communities with active listings; this only bounds the payload.
MAX_COMMUNITIES = 500
# Concurrent AMPRE requests per sold-trends build. Pages inside one query must
# follow @odata.nextLink in order, so parallelism comes from splitting the
# window into (city, month) chunks instead.
SOLD_FETCH_WORKERS = 8
# Per-chunk row budget. One Toronto month is ~2-3k closed sales, so this is a
# runaway guard, not a limit that real data reaches.
SOLD_CHUNK_MAX_ROWS = 10000


def _month_ranges(window_months: int, now: datetime) -> list[tuple[str, str]]:
    """[start, end) ISO-date pairs covering the window, newest last.

    The first range starts ``window_months * 31`` days back (the window the
    single-query version used); the last ends tomorrow. Upper bound as well as
    lower: a handful of TRREB records carry corrupt CloseDates ("5199-12-31"),
    which an open-ended query would otherwise include.
    """
    window_start = (now - timedelta(days=window_months * 31)).date()
    window_end = (now + timedelta(days=1)).date()
    ranges: list[tuple[str, str]] = []
    cursor = window_start
    while cursor < window_end:
        if cursor.month == 12:
            next_month = cursor.replace(year=cursor.year + 1, month=1, day=1)
        else:
            next_month = cursor.replace(month=cursor.month + 1, day=1)
        chunk_end = min(next_month, window_end)
        ranges.append((cursor.isoformat(), chunk_end.isoformat()))
        cursor = chunk_end
    return ranges


def _sold_filter(
    city: str,
    start: str,
    end: str,
    property_sub_types: list[str] | None,
    community: str | None = None,
) -> str:
    # ``startswith`` rather than ``eq``: AMPRE stores Toronto as district-coded
    # names ("Toronto C01", "Toronto W05", ...) and never as a bare "Toronto",
    # so an exact match found none of its closed sales. Ordinary cities
    # ("Mississauga") are unaffected, since they match their own prefix.
    #
    # TransactionType keeps leases out: a closed lease has a ClosePrice too,
    # but it is a monthly rent, which dragged the median sold price to ~$2,000.
    expression = (
        f"{ampre_city_filter(city)} "
        f"and StandardStatus eq 'Closed' "
        f"and TransactionType eq 'For Sale' "
        f"and CloseDate ge {start} "
        f"and CloseDate lt {end}"
    )
    if property_sub_types:
        # OData ``in`` is not supported by AMPRE, so OR the prefixes.
        subtype_clause = " or ".join(
            f"startswith(PropertySubType,'{t.replace(chr(39), chr(39) * 2)}')" for t in property_sub_types
        )
        expression += f" and ({subtype_clause})"
    if community:
        expression += _community_clause(city, community)
    return expression


def _fetch_sold_rows(
    cities: list[str],
    window_months: int,
    property_sub_types: list[str] | None = None,
    community: str | None = None,
) -> list[dict[str, Any]]:
    """Pull closed listings for the given cities over the window.

    One query per (city, month), run concurrently. The previous single query
    paged sequentially through @odata.nextLink: Toronto's 12 months (~24k
    rows) took ~63s, past every gateway and frontend timeout (the source of
    the sold-trends 502s), and the GTA scope was silently truncated at a
    25,000-row cap. Chunking bounds each query to a couple of pages and lets
    them overlap. Any chunk failure raises, so a partial result is never
    presented as the full market.
    """
    from concurrent.futures import ThreadPoolExecutor

    chunks = [
        _sold_filter(city, start, end, property_sub_types, community)
        for city in cities
        for start, end in _month_ranges(window_months, timezone.now())
    ]

    def run(expression: str) -> list[dict[str, Any]]:
        return fetch_property_page(
            filter_expression=expression,
            select_fields=SOLD_SELECT_FIELDS,
            top=1000,
            max_rows=SOLD_CHUNK_MAX_ROWS,
        )

    rows: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(SOLD_FETCH_WORKERS, len(chunks) or 1)) as pool:
        for chunk_rows in pool.map(run, chunks):
            rows.extend(chunk_rows)
    return rows


class MarketSoldTrendsAPIView(APIView):
    """GET /api/market/sold-trends/ - monthly sold aggregates.

    Data is pulled from the AMPRE (TRREB) OData feed rather than the local
    Property table because DDF does not carry close/sold prices.

    Supports a single city (?city=), a CSV of cities (?cities=), or the GTA
    scope (?scope=gta). The response returns one series per city and, when
    multiple cities are queried, an ``aggregate`` block used by the GTA-wide
    sold KPI strip.

    Full series require login (HouseSigma-style). Anonymous callers get a
    locked stub so the FE can show a sign-in overlay.
    """

    permission_classes = [AllowAny]

    @extend_schema(
        summary="Monthly sold trends for one or more cities",
        description=(
            "Returns median close price, avg sold price, over-asking share, "
            "avg days on market, sale-to-list ratio, and units sold per month "
            "for each city in the requested window. Backed by the AMPRE OData "
            "Property feed (Sold statuses only)."
        ),
        parameters=[
            OpenApiParameter("city", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False, description="Single city (backward-compatible)."),
            OpenApiParameter("cities", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False, description="Comma-separated list of city names (GAP-07)."),
            OpenApiParameter("scope", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False, description="Set to 'gta' for the GTA-wide summary (GAP-08)."),
            OpenApiParameter("window", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False, description="Window in months, e.g. '12m'. Capped at 36."),
        ],
        responses={
            200: OpenApiResponse(
                response=inline_serializer(
                    name="MarketSoldTrendsResponse",
                    fields={
                        "scope": serializers.CharField(),
                        "window_months": serializers.IntegerField(),
                        "series": serializers.ListField(child=serializers.DictField()),
                        "aggregate": serializers.DictField(required=False),
                    },
                )
            ),
            400: OpenApiResponse(description="Provide city, cities, or scope=gta."),
            502: OpenApiResponse(description="AMPRE upstream returned an error."),
        },
        auth=[],
    )
    def get(self, request):
        from mls.services.sold_access import viewer_can_view_sold

        if not viewer_can_view_sold(request.user):
            return Response(
                {
                    "sold_locked": True,
                    "sold_login_required": True,
                    "access": "login_required",
                    "scope": (request.query_params.get("scope") or "").strip().lower()
                    or "cities",
                    "window_months": _parse_window_months(
                        request.query_params.get("window"), default=12
                    ),
                    "series": [],
                }
            )

        scope = (request.query_params.get("scope") or "").strip().lower()
        raw_cities_multi = (request.query_params.get("cities") or "").strip()
        raw_city_single = (request.query_params.get("city") or "").strip()

        if scope == "gta":
            cities = list(GTA_CITIES)
        elif raw_cities_multi:
            cities = [c.strip() for c in raw_cities_multi.split(",") if c.strip()]
        elif raw_city_single:
            cities = [raw_city_single]
        else:
            return Response(
                {"error": "Provide city, cities=<csv>, or scope=gta."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Cap so a malicious ?cities=a,b,c...x50 cannot blow up the OData query.
        cities = cities[:20]
        if not cities:
            return Response({"scope": scope or "cities", "series": []})

        window_months = _parse_window_months(request.query_params.get("window"), default=12)
        property_type = (request.query_params.get("property_type") or "").strip().lower()
        sub_types = SOLD_PROPERTY_TYPES.get(property_type)
        # Communities belong to one city; ignored for multi-city scopes.
        community = (request.query_params.get("community") or "").strip()[:120] if len(cities) == 1 else ""
        try:
            payload = get_sold_trends(
                cities, window_months, scope=scope, property_sub_types=sub_types, community=community or None
            )
        except AmpreClientError as exc:
            logger.warning("sold-trends upstream failure for %s: %s", cities, exc)
            return Response(
                {"error": "AMPRE upstream error.", "detail": str(exc)},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response(payload)


# Fresh results are served for 6h; the warm task refreshes them before then.
SOLD_TRENDS_FRESH_SECONDS = 60 * 60 * 6
# The last good payload survives a week, so an AMPRE outage or a slow rebuild
# serves slightly older figures (flagged ``stale``) instead of a 502.
SOLD_TRENDS_STALE_SECONDS = 60 * 60 * 24 * 7


def _sold_trends_cache_keys(
    cities: list[str],
    window_months: int,
    scope: str,
    property_sub_types: list[str] | None,
    community: str | None = None,
) -> tuple[str, str]:
    scope_label = scope or ("cities" if len(cities) > 1 else "city")
    digest = hashlib.md5(
        (
            "|".join(sorted(c.lower() for c in cities))
            + "#"
            + "|".join(sorted(t.lower() for t in property_sub_types or []))
            + "#"
            + (community or "").lower()
        ).encode()
    ).hexdigest()
    base = f"sold-trends:v4:{scope_label}:{digest}:{window_months}"
    return base, f"{base}:last-good"


def get_sold_trends(
    cities: list[str],
    window_months: int,
    scope: str = "",
    property_sub_types: list[str] | None = None,
    force_refresh: bool = False,
    community: str | None = None,
) -> dict[str, Any]:
    """Cached sold-trends payload: fresh → rebuild → last good copy.

    Raises AmpreClientError only when the rebuild fails AND no earlier good
    payload exists. A payload served from the last-good copy carries
    ``stale: true`` plus its ``generated_at``, so the UI can say how old it is.
    """
    fresh_key, stale_key = _sold_trends_cache_keys(cities, window_months, scope, property_sub_types, community)
    if not force_refresh:
        cached = cache.get(fresh_key)
        if cached is not None:
            return cached
    try:
        payload = build_sold_trends_payload(cities, window_months, scope, property_sub_types, community)
    except AmpreClientError:
        last_good = cache.get(stale_key)
        if last_good is None:
            raise
        return {**last_good, "stale": True}
    cache.set(fresh_key, payload, SOLD_TRENDS_FRESH_SECONDS)
    cache.set(stale_key, payload, SOLD_TRENDS_STALE_SECONDS)
    return payload


def build_sold_trends_payload(
    cities: list[str],
    window_months: int,
    scope: str = "",
    property_sub_types: list[str] | None = None,
    community: str | None = None,
) -> dict[str, Any]:
    """Fetch from AMPRE and aggregate. Uncached; use get_sold_trends()."""
    scope_label = scope or ("cities" if len(cities) > 1 else "city")
    rows = _fetch_sold_rows(cities, window_months, property_sub_types, community)
    per_city_month, per_city_total = _bucket_sold_rows(rows, cities)
    canonical_by_norm = {c.lower(): c for c in cities}

    series: list[dict[str, Any]] = []
    for city_key in sorted(
        set(list(per_city_month.keys()) + list(canonical_by_norm.values()))
    ):
        display = canonical_by_norm.get(city_key.lower(), city_key)
        monthly = per_city_month.get(city_key, {})
        months_out = [
            {"month": m, **_summarise_sold_bucket(monthly[m])}
            for m in sorted(monthly.keys())
        ]
        series.append(
            {
                "city": display,
                "window_months": window_months,
                "months": months_out,
                "totals": _summarise_sold_bucket(
                    per_city_total.get(city_key, _sold_bucket())
                ),
            }
        )

    payload: dict[str, Any] = {
        "scope": scope_label,
        "window_months": window_months,
        "series": series,
        "generated_at": timezone.now().isoformat(),
        "stale": False,
        "community": community or None,
    }

    # The community picker's options, from the same rows: one city, unfiltered
    # by community, so every community with sales in the window is listed.
    if len(cities) == 1 and not community:
        counts: dict[str, int] = defaultdict(int)
        for row in rows:
            name = clean_community(row.get("CityRegion"))
            if name:
                counts[name] += 1
        payload["communities"] = [
            {"name": name, "units_sold": n}
            for name, n in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:MAX_COMMUNITIES]
        ]

    # GAP-08: GTA-wide (or multi-city) headline strip.
    if len(cities) > 1 or scope == "gta":
        aggregate_bucket = _sold_bucket()
        for b in per_city_total.values():
            for k in aggregate_bucket:
                aggregate_bucket[k].extend(b[k])
        payload["aggregate"] = _summarise_sold_bucket(aggregate_bucket)

    # Preserve the legacy single-city top-level fields so existing
    # callers do not break when they used ?city= without opting in.
    if len(cities) == 1 and scope != "gta":
        single = series[0] if series else {"city": cities[0], "months": [], "totals": _summarise_sold_bucket(_sold_bucket())}
        payload["city"] = single["city"]
        payload["months"] = single["months"]

    return payload


# --------------------------------------------------------------------------
# Listing activity: new listings per month and active inventory today, from
# the whole TRREB board (AMPRE) rather than this site's catalogue. The local
# table only holds listings that are live now, so counting it by entry month
# showed 2 new Toronto listings a year ago instead of thousands.
# --------------------------------------------------------------------------

LISTING_ACTIVITY_FRESH_SECONDS = 60 * 60 * 6
LISTING_ACTIVITY_STALE_SECONDS = 60 * 60 * 24 * 7


def _listing_scope_clause(
    city: str, property_sub_types: list[str] | None, community: str | None
) -> str:
    """City / type / community part of an AMPRE filter, for-sale only (a
    lease is not part of the sale market these charts describe)."""
    clause = f"{ampre_city_filter(city)} and TransactionType eq 'For Sale'"
    if property_sub_types:
        subtype_clause = " or ".join(
            f"startswith(PropertySubType,'{t.replace(chr(39), chr(39) * 2)}')" for t in property_sub_types
        )
        clause += f" and ({subtype_clause})"
    if community:
        clause += _community_clause(city, community)
    return clause


def build_listing_activity(
    city: str,
    window_months: int,
    property_sub_types: list[str] | None = None,
    community: str | None = None,
) -> dict[str, Any]:
    """Uncached; use get_listing_activity(). One ``$count`` query per month
    plus one for today's actives, run concurrently. Any failure raises, so a
    partly counted series is never shown as the market."""
    from concurrent.futures import ThreadPoolExecutor

    from mls.services.ampre_client import fetch_property_count

    scope = _listing_scope_clause(city, property_sub_types, community)
    ranges = _month_ranges(window_months, timezone.now())
    queries = [
        f"{scope} and OriginalEntryTimestamp ge {start}T00:00:00Z "
        f"and OriginalEntryTimestamp lt {end}T00:00:00Z"
        for start, end in ranges
    ]
    queries.append(f"{scope} and StandardStatus eq 'Active'")

    with ThreadPoolExecutor(max_workers=min(SOLD_FETCH_WORKERS, len(queries))) as pool:
        counts = list(pool.map(lambda q: fetch_property_count(q, timeout=20), queries))

    # Only whole months: the window's first range starts mid-month and the
    # current month is still running, and either would chart as a slump.
    current = timezone.now().strftime("%Y-%m")
    months = [
        {"month": start[:7], "new_listings": count}
        for (start, _end), count in zip(ranges, counts[:-1])
        if start.endswith("-01") and start[:7] != current
    ]
    return {
        "city": city,
        "community": community or None,
        "window_months": window_months,
        "months": months[-window_months:],
        "active_now": counts[-1],
        "generated_at": timezone.now().isoformat(),
        "stale": False,
        "source": "TRREB (AMPRE), for-sale listings",
    }


def get_listing_activity(
    city: str,
    window_months: int,
    property_sub_types: list[str] | None = None,
    community: str | None = None,
) -> dict[str, Any]:
    digest = hashlib.md5(
        (
            city.lower()
            + "#"
            + "|".join(sorted(t.lower() for t in property_sub_types or []))
            + "#"
            + (community or "").lower()
        ).encode()
    ).hexdigest()
    fresh_key = f"listing-activity:v1:{digest}:{window_months}"
    stale_key = f"{fresh_key}:last-good"
    cached = cache.get(fresh_key)
    if cached is not None:
        return cached
    try:
        payload = build_listing_activity(city, window_months, property_sub_types, community)
    except AmpreClientError:
        last_good = cache.get(stale_key)
        if last_good is None:
            raise
        return {**last_good, "stale": True}
    cache.set(fresh_key, payload, LISTING_ACTIVITY_FRESH_SECONDS)
    cache.set(stale_key, payload, LISTING_ACTIVITY_STALE_SECONDS)
    return payload


# --------------------------------------------------------------------------
# Asking prices across the TRREB board (AMPRE), public: the median list price
# of each month's new for-sale listings and of today's active ones. The site
# catalogue only holds listings live today, so its monthly medians were built
# from a handful of rows (a $44,975 Toronto "median"). Each median is exact
# and costs two requests: a $count, then the middle row of the listings
# sorted by price ($orderby + $skip), so no listing rows are downloaded.
# --------------------------------------------------------------------------

ASKING_PRICE_FLOOR = 10_000  # parking spots, lockers and $1 placeholders


def _median_list_price(scope: str) -> tuple[int, float | None]:
    from mls.services.ampre_client import fetch_property_count, fetch_property_page

    expression = f"{scope} and ListPrice ge {ASKING_PRICE_FLOOR}"
    count = fetch_property_count(expression, timeout=20)
    if count == 0:
        return 0, None
    rows = fetch_property_page(
        filter_expression=expression,
        select_fields=["ListPrice", "ListingKey"],
        orderby="ListPrice asc,ListingKey asc",
        skip=(count - 1) // 2,
        top=2,
        max_rows=2,
        timeout=20,
    )
    prices = [float(r["ListPrice"]) for r in rows if r.get("ListPrice") is not None]
    if not prices:
        raise AmpreClientError("AMPRE returned no row at the median position.")
    median = prices[0] if count % 2 == 1 or len(prices) < 2 else (prices[0] + prices[1]) / 2
    return count, median


def build_asking_prices(city: str, window_months: int, community: str | None = None) -> dict[str, Any]:
    """Uncached; use get_asking_prices(). Any failure raises, so a partly
    built series is never shown as the market."""
    from concurrent.futures import ThreadPoolExecutor

    scope = _listing_scope_clause(city, None, community)
    current = timezone.now().strftime("%Y-%m")
    # Only whole months, as in build_listing_activity.
    ranges = [
        (start, end)
        for start, end in _month_ranges(window_months, timezone.now())
        if start.endswith("-01") and start[:7] != current
    ][-window_months:]
    scopes = [
        f"{scope} and OriginalEntryTimestamp ge {start}T00:00:00Z and OriginalEntryTimestamp lt {end}T00:00:00Z"
        for start, end in ranges
    ]
    scopes.append(f"{scope} and StandardStatus eq 'Active'")

    with ThreadPoolExecutor(max_workers=min(SOLD_FETCH_WORKERS, len(scopes))) as pool:
        results = list(pool.map(_median_list_price, scopes))

    months = [
        {"month": start[:7], "median_list_price": median, "new_listings": count}
        for (start, _end), (count, median) in zip(ranges, results[:-1])
    ]
    active_count, active_median = results[-1]
    return {
        "city": city,
        "community": community or None,
        "window_months": window_months,
        "months": months,
        "active": {"count": active_count, "median_list_price": active_median},
        "price_floor": ASKING_PRICE_FLOOR,
        "generated_at": timezone.now().isoformat(),
        "stale": False,
        "source": "TRREB (AMPRE), for-sale listings, asking prices",
    }


def get_asking_prices(city: str, window_months: int, community: str | None = None) -> dict[str, Any]:
    digest = hashlib.md5((city.lower() + "#" + (community or "").lower()).encode()).hexdigest()
    fresh_key = f"asking-prices:v1:{digest}:{window_months}"
    stale_key = f"{fresh_key}:last-good"
    cached = cache.get(fresh_key)
    if cached is not None:
        return cached
    try:
        payload = build_asking_prices(city, window_months, community)
    except AmpreClientError:
        last_good = cache.get(stale_key)
        if last_good is None:
            raise
        return {**last_good, "stale": True}
    cache.set(fresh_key, payload, LISTING_ACTIVITY_FRESH_SECONDS)
    cache.set(stale_key, payload, LISTING_ACTIVITY_STALE_SECONDS)
    return payload


class MarketAskingPricesAPIView(APIView):
    """GET /api/mls/market/asking-prices/?city=&window=12m[&community=]

    Median asking price of new for-sale listings per month, and of active
    listings today, across the TRREB board. Asking prices only (no sold
    prices), so it is public.
    """

    permission_classes = [AllowAny]

    def get(self, request):
        city = (request.query_params.get("city") or "").strip()[:60]
        if len(city) < 2:
            return Response({"error": "Provide city."}, status=status.HTTP_400_BAD_REQUEST)
        city = city_base_name(city)
        window_months = _parse_window_months(request.query_params.get("window"), default=12)
        community = (request.query_params.get("community") or "").strip()[:120]
        try:
            payload = get_asking_prices(city, window_months, community or None)
        except AmpreClientError as exc:
            logger.warning("asking-prices upstream failure for %s: %s", city, exc)
            return Response(
                {"error": "Asking prices are temporarily unavailable."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response(payload)


class MarketListingActivityAPIView(APIView):
    """GET /api/mls/market/listing-activity/?city=&window=12m[&property_type=&community=]

    New for-sale listings per month and active inventory today across the
    TRREB board. Counts of listings only (no sold prices), so it is public.
    """

    permission_classes = [AllowAny]

    def get(self, request):
        city = (request.query_params.get("city") or "").strip()[:60]
        if len(city) < 2:
            return Response({"error": "Provide city."}, status=status.HTTP_400_BAD_REQUEST)
        city = city_base_name(city)
        window_months = _parse_window_months(request.query_params.get("window"), default=12)
        property_type = (request.query_params.get("property_type") or "").strip().lower()
        community = (request.query_params.get("community") or "").strip()[:120]
        try:
            payload = get_listing_activity(
                city, window_months, SOLD_PROPERTY_TYPES.get(property_type), community or None
            )
        except AmpreClientError as exc:
            logger.warning("listing-activity upstream failure for %s: %s", city, exc)
            return Response(
                {"error": "Listing activity is temporarily unavailable."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response(payload)


class CatalogStatsBulkAPIView(APIView):
    """GET /api/catalog-stats/bulk/ - per-city active-catalog aggregates.

    Accepts a comma-separated ``cities`` list, ``scope=gta`` for the
    Greater Toronto Area headline figure, or ``scope=all`` for every city
    with active listings (active figures only, no sold data), or
    ``scope=communities`` for the communities the website lists (the fixed set
    in mls/site_communities.py, in order, zero counts included; active and
    90-day sold figures from the listings search itself, sold only for
    viewers allowed to see sold data). Active-catalog aggregates come
    from the local ``Property`` table; the ``sold_count_90d`` /
    ``median_sold_price_90d`` columns (GAP-06) come from AMPRE in a single
    bulk query and are attached per-city. ``include=sold`` (default true)
    can be flipped off if the caller does not need sold data.
    """

    GTA_CITIES = GTA_CITIES

    permission_classes = [AllowAny]

    @extend_schema(
        summary="Per-city active catalog stats + 90-day sold summary",
        description=(
            "Returns active_count, median_list_price, mean_list_price, median_price_per_sqft (GAP-27), "
            "sold_count_90d, median_sold_price_90d and avg_sold_price_90d (GAP-06) per city. "
            "Use ?cities=Toronto,Vaughan,... or ?scope=gta for the GTA headline, "
            "or ?scope=all for every city with active listings (no sold data), "
            "or ?scope=city-counts for every city's for-sale, for-rent and 90-day sold counts. "
            "Sold data is optional (?include_sold=false skips the AMPRE call)."
        ),
        parameters=[
            OpenApiParameter("cities", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("scope", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("include_sold", OpenApiTypes.BOOL, OpenApiParameter.QUERY, required=False, description="Set to false to skip the AMPRE sold aggregate."),
        ],
        responses={
            200: OpenApiResponse(response=inline_serializer(
                name="CatalogStatsBulkResponse",
                fields={
                    "scope": serializers.CharField(),
                    "results": serializers.ListField(child=serializers.DictField()),
                    "aggregate": serializers.DictField(required=False),
                },
            )),
            400: OpenApiResponse(description="Provide either cities or scope=gta."),
        },
        auth=[],
    )
    def get(self, request):
        from mls.services.sold_access import viewer_can_view_sold

        scope = (request.query_params.get("scope") or "").strip().lower()
        raw_cities = (request.query_params.get("cities") or "").strip()
        include_sold = (request.query_params.get("include_sold") or "true").strip().lower() != "false"
        can_view_sold = viewer_can_view_sold(request.user)
        if not can_view_sold:
            include_sold = False

        if scope == "communities":
            # The website's /communities list: the client's fixed set, in order,
            # with active and 90-day sold figures from the listings search.
            results = cached_site_community_stats()
            if not can_view_sold:
                # Same rule as the Sold tab: sold figures need a signed-in viewer.
                sold_keys = ("sold_count_90d", "median_sold_price_90d", "avg_sold_price_90d")
                results = [{**row, **{key: None for key in sold_keys}} for row in results]
            return Response({
                "scope": "communities",
                "sold_days": SITE_COMMUNITIES_SOLD_DAYS,
                "sold_locked": not can_view_sold,
                "results": results,
            })

        if scope == "city-counts":
            # Every city's count per listings tab, for the search panel's picker.
            results = cached_city_counts()
            if not can_view_sold:
                results = [{**row, "sold_count_90d": None} for row in results]
            return Response({
                "scope": "city-counts",
                "sold_days": SITE_COMMUNITIES_SOLD_DAYS,
                "sold_locked": not can_view_sold,
                "results": results,
            })

        if scope == "all":
            payload = cached_all_cities_stats()
            return Response(payload)

        cities: list[str]
        if scope == "gta":
            cities = list(self.GTA_CITIES)
        elif raw_cities:
            cities = [c.strip() for c in raw_cities.split(",") if c.strip()]
        else:
            return Response(
                {"error": "Provide cities=<csv> or scope=gta."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        cities = cities[:20]
        if not cities:
            return Response({"scope": scope or "cities", "results": []})

        # md5 keeps the key memcached-safe (no spaces) regardless of city names.
        cities_digest = hashlib.md5(
            "|".join(sorted(c.lower() for c in cities)).encode()
        ).hexdigest()
        cache_key = (
            f"catalog-stats-bulk:v6:{scope or 'cities'}:"
            f"{int(include_sold)}:sold{int(can_view_sold)}:{cities_digest}"
        )
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        results: list[dict[str, Any]] = []
        for city in cities:
            city_qs = Property.objects.filter(
                city_match_q(city),
                standard_status__iexact="Active",
                list_price__isnull=False,
            ).exclude(list_price__lte=0)
            prices: list[float] = []
            ppsf: list[float] = []
            for lp, la in city_qs.values_list("list_price", "living_area"):
                try:
                    price = float(lp)
                except (TypeError, ValueError):
                    continue
                if price <= 0:
                    continue
                prices.append(price)
                if la:
                    try:
                        area = float(la)
                        if area > 0:
                            ppsf.append(price / area)
                    except (TypeError, ValueError):
                        pass
            results.append(
                {
                    "city": city,
                    "active_count": len(prices),
                    "median_list_price": _median(prices),
                    # Communities cards label this "Avg. Price".
                    "mean_list_price": round(sum(prices) / len(prices), 2) if prices else None,
                    # GAP-27: heatmap tile shows $/sqft.
                    "median_price_per_sqft": _median(ppsf),
                    # Populated below when include_sold is true.
                    "sold_count_90d": None,
                    "median_sold_price_90d": None,
                    "avg_sold_price_90d": None,
                }
            )

        sold_error: str | None = None
        if include_sold:
            try:
                sold_rows = _fetch_sold_rows(cities, window_months=3)
            except AmpreClientError as exc:
                sold_error = str(exc)
                sold_rows = []
            # Pass the requested cities so AMPRE's district-coded Toronto rows
            # fold back onto "Toronto" and the lookup below can find them.
            _, per_city_total = _bucket_sold_rows(sold_rows, cities)
            norm_totals = {k.lower(): v for k, v in per_city_total.items()}
            for row in results:
                bucket = norm_totals.get(row["city"].lower())
                if bucket:
                    row["sold_count_90d"] = int(sum(bucket["count"]))
                    row["median_sold_price_90d"] = _median(bucket["prices"])
                    row["avg_sold_price_90d"] = (
                        round(sum(bucket["prices"]) / len(bucket["prices"]), 2)
                        if bucket["prices"]
                        else None
                    )
                else:
                    row["sold_count_90d"] = 0

        if scope == "gta" or len(cities) > 1:
            total_active = sum(row["active_count"] for row in results)
            median_of_city_medians = _median(
                [float(row["median_list_price"]) for row in results if row["median_list_price"] is not None]
            )
            total_sold_90d = sum((row.get("sold_count_90d") or 0) for row in results) if include_sold else None
            median_of_city_sold_medians = (
                _median(
                    [float(row["median_sold_price_90d"]) for row in results if row.get("median_sold_price_90d") is not None]
                ) if include_sold else None
            )
            payload = {
                "scope": scope or "cities",
                "results": results,
                "aggregate": {
                    "active_count": total_active,
                    "median_of_city_medians": median_of_city_medians,
                    "sold_count_90d": total_sold_90d,
                    "median_of_city_sold_medians_90d": median_of_city_sold_medians,
                },
            }
        else:
            payload = {"scope": "cities", "results": results}

        if sold_error:
            payload["sold_error"] = sold_error
        if not can_view_sold:
            payload["sold_locked"] = True
            payload["sold_login_required"] = True
            payload["access"] = "login_required"

        cache.set(cache_key, payload, 60 * 15)
        return Response(payload)


class PlatformStatsAPIView(APIView):
    """GET /api/stats/platform/ - headline social-proof figures."""

    permission_classes = [AllowAny]

    @extend_schema(
        summary="Platform-wide headline figures",
        description=(
            "Returns registered_users, active_listings, and inquiries_last_30d. "
            "Powers the homepage marquee and hero social-proof panel."
        ),
        responses={
            200: OpenApiResponse(response=inline_serializer(
                name="PlatformStatsResponse",
                fields={
                    "registered_users": serializers.IntegerField(),
                    "active_listings": serializers.IntegerField(),
                    "inquiries_last_30d": serializers.IntegerField(),
                    "generated_at": serializers.DateTimeField(),
                },
            )),
        },
        auth=[],
    )
    def get(self, request):
        cache_key = "platform-stats:v1"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        from django.contrib.auth import get_user_model
        User = get_user_model()
        registered_users = User.objects.count()
        active_listings = Property.objects.filter(standard_status__iexact="Active").count()
        since = timezone.now() - timedelta(days=30)
        inquiries_last_30d = PropertyInquiry.objects.filter(created_at__gte=since).count()

        payload = {
            "registered_users": registered_users,
            "active_listings": active_listings,
            "inquiries_last_30d": inquiries_last_30d,
            "generated_at": timezone.now().isoformat(),
        }
        cache.set(cache_key, payload, 60 * 10)
        return Response(payload)


# Cities the Market Trends page offers (mls-v3-frontend lib/api/market.ts
# MARKET_CITIES). Keep in sync: an unwarmed city still works, it is just
# fetched live on first view.
SOLD_TRENDS_WARM_CITIES: list[str] = [
    "Toronto",
    "Mississauga",
    "Vaughan",
    "Markham",
    "Brampton",
    "Oakville",
    "Burlington",
    "Hamilton",
]


SOLD_TRENDS_WARM_WINDOWS = (12, 24, 36)


def warm_sold_trends(windows: Iterable[int] = SOLD_TRENDS_WARM_WINDOWS) -> dict[str, Any]:
    """Rebuild the cached sold-trends payloads the site actually requests.

    The GTA scope takes ~40s against AMPRE, far past any request timeout, so
    it is only ever served from this warm cache. One target failing does not
    stop the others; the report lists what failed.
    """
    report: dict[str, Any] = {"ok": [], "failed": {}}
    targets: list[tuple[str, list[str], str]] = [
        (city, [city], "") for city in SOLD_TRENDS_WARM_CITIES
    ]
    targets.append(("gta", list(GTA_CITIES), "gta"))
    for window_months in windows:
        for label, cities, scope in targets:
            key = f"{label}:{window_months}m"
            try:
                get_sold_trends(cities, window_months, scope=scope, force_refresh=True)
                report["ok"].append(key)
            except AmpreClientError as exc:
                logger.warning("sold-trends warm failed for %s: %s", key, exc)
                report["failed"][key] = str(exc)
    return report


# --------------------------------------------------------------------------- #
# Recently sold (scope #7): closed sales list, AMPRE-backed                    #
# --------------------------------------------------------------------------- #

RECENT_SALES_DAY_OPTIONS = (7, 14, 30, 60, 90)
RECENT_SALES_PAGE_SIZE = 24
RECENT_SALES_MAX_ROWS = 8000
RECENT_SALES_CACHE_SECONDS = 60 * 60
# Homes only: AMPRE mixes in commercial sales, parking spaces and lockers.
RESIDENTIAL_SOLD_CLAUSE = (
    "startswith(PropertyType,'Residential') "
    "and PropertySubType ne 'Parking Space' and PropertySubType ne 'Locker'"
)


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _recent_sale_garage_spaces(row: dict[str, Any]) -> int | None:
    """Prefer GarageSpaces; fall back to ParkingTotal for AMPRE/DDF variance."""
    for key in ("GarageSpaces", "ParkingTotal"):
        raw = row.get(key)
        if raw is None or raw == "":
            continue
        try:
            return max(0, int(float(raw)))
        except (TypeError, ValueError):
            continue
    return None


def _recent_sale_lot_frontage(row: dict[str, Any]) -> float | None:
    """Lot width in feet from FrontageLengthNumeric or LotSizeDimensions."""
    from mls.services.valuation.lot_dims import parse_lot_frontage_from_dimensions

    frontage = _to_float(row.get("FrontageLengthNumeric"))
    if frontage is not None and frontage > 0:
        return frontage
    parsed = parse_lot_frontage_from_dimensions(row.get("LotSizeDimensions"))
    if parsed is None:
        return None
    try:
        value = float(parsed)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _recent_sale_row(row: dict[str, Any]) -> dict[str, Any] | None:
    close_price = row.get("ClosePrice")
    close_dt = _parse_ampre_datetime(row.get("CloseDate"))
    if not close_price or not close_dt:
        return None
    list_price = row.get("ListPrice") or row.get("OriginalListPrice")
    entry_dt = _parse_ampre_datetime(row.get("OriginalEntryTimestamp"))
    dom = (close_dt.date() - entry_dt.date()).days if entry_dt else None
    over_under = None
    if list_price:
        ratio = float(close_price) / float(list_price)
        if RATIO_SANITY_MIN <= ratio <= RATIO_SANITY_MAX:
            over_under = round((ratio - 1) * 100, 1)
    return {
        "listing_key": row.get("ListingKey"),
        "address": row.get("UnparsedAddress") or "",
        "city": row.get("City") or "",
        "listing_brokerage": (row.get("ListOfficeName") or "").strip() or None,
        "property_sub_type": row.get("PropertySubType") or "",
        "bedrooms": row.get("BedroomsTotal"),
        "bathrooms": row.get("BathroomsTotalInteger"),
        "garage_spaces": _recent_sale_garage_spaces(row),
        "lot_frontage": _recent_sale_lot_frontage(row),
        "close_price": float(close_price),
        "list_price": float(list_price) if list_price else None,
        "close_date": close_dt.date().isoformat(),
        "days_on_market": dom if dom is not None and dom >= 0 else None,
        "over_under_asking_pct": over_under,
    }


# ParkingTotal is already used on live AMPRE sold selects (comps / closed sync).
# GarageSpaces + lot fields are RESO-standard but not every AMPRE $select list —
# if OData rejects them we fall back so recent-sales never 502s for a $select miss.
RECENT_SALES_SELECT_CORE = [
    "ListingKey", "UnparsedAddress", "City", "PropertySubType",
    "BedroomsTotal", "BathroomsTotalInteger", "ClosePrice", "CloseDate",
    "ListPrice", "OriginalListPrice", "OriginalEntryTimestamp",
    "ParkingTotal", "ListOfficeName",
]
RECENT_SALES_SELECT_EXTENDED = [
    *RECENT_SALES_SELECT_CORE,
    "GarageSpaces",
    "FrontageLengthNumeric",
    "LotSizeDimensions",
]


def _fetch_recent_sales_raw(filter_expression: str) -> list[dict[str, Any]]:
    """Fetch closed sales; retry without extended $select on AMPRE 400s."""
    kwargs = dict(
        filter_expression=filter_expression,
        orderby="CloseDate desc",
        top=1000,
        max_rows=RECENT_SALES_MAX_ROWS,
    )
    try:
        return fetch_property_page(
            select_fields=RECENT_SALES_SELECT_EXTENDED,
            **kwargs,
        )
    except AmpreClientError as exc:
        msg = str(exc).lower()
        # Only retry clear client/select failures — not auth, timeout, or 5xx.
        if "400" not in msg and "bad request" not in msg and "select" not in msg:
            raise
        logger.warning(
            "recent-sales extended $select rejected; retrying core fields: %s",
            exc,
        )
        return fetch_property_page(
            select_fields=RECENT_SALES_SELECT_CORE,
            **kwargs,
        )


RECENT_SALES_LOCAL_CACHE_SECONDS = 60 * 15


def _uses_local_sales(city: str) -> bool:
    """Cities whose sold history the sold sync keeps in ``Property``.

    The GTA cities and the website's communities: for them the list comes
    from the listings search, so it agrees with the Communities cards and the
    Sold tab, and towns TRREB files under another city (Stoney Creek in
    Hamilton) are found. Any other city still asks AMPRE directly.
    """
    from mls.site_communities import SITE_COMMUNITIES

    key = city.strip().lower()
    return any(key == name.lower() for name in (*GTA_CITIES, *SITE_COMMUNITIES))


def _local_recent_sales(city: str, days: int) -> list[dict[str, Any]]:
    """``get_recent_sales`` rows from the local catalogue (Sold tab search)."""
    from mls.services.valuation.lot_dims import parse_lot_frontage_from_dimensions

    cache_key = f"recent-sales:local:v2:{hashlib.md5(city.lower().encode()).hexdigest()}:{days}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    qs, _ = _community_search(city, transaction_type="sold", status_group="sold", sold_within_days=days)
    values = (
        qs.filter(close_price__gt=0, close_date__isnull=False)
        .order_by("-close_date", "listing_key")
        .values(
            "listing_key", "unparsed_address", "city", "property_sub_type", "list_office_name",
            "bedrooms_total", "bathrooms_total_integer", "garages", "parking_total",
            "frontage_length_numeric", "lot_size_dimensions", "close_price", "close_date",
            "list_price", "original_list_price", "original_entry_timestamp",
        )[:RECENT_SALES_MAX_ROWS]
    )
    rows = []
    for row in values.iterator(chunk_size=2000):
        close_price = float(row["close_price"])
        list_price = row["list_price"] or row["original_list_price"]
        list_price = float(list_price) if list_price else None
        over_under = None
        if list_price:
            ratio = close_price / list_price
            if RATIO_SANITY_MIN <= ratio <= RATIO_SANITY_MAX:
                over_under = round((ratio - 1) * 100, 1)
        entry = row["original_entry_timestamp"]
        dom = (row["close_date"] - timezone.localtime(entry).date()).days if entry else None
        garage = row["garages"] if row["garages"] is not None else row["parking_total"]
        frontage = _to_float(row["frontage_length_numeric"])
        if not frontage or frontage <= 0:
            frontage = _to_float(parse_lot_frontage_from_dimensions(row["lot_size_dimensions"]))
        rows.append({
            "listing_key": row["listing_key"],
            "address": row["unparsed_address"] or "",
            "city": row["city"] or "",
            "listing_brokerage": (row["list_office_name"] or "").strip() or None,
            "property_sub_type": row["property_sub_type"] or "",
            "bedrooms": row["bedrooms_total"],
            "bathrooms": row["bathrooms_total_integer"],
            "garage_spaces": max(0, int(garage)) if garage is not None else None,
            "lot_frontage": frontage if frontage and frontage > 0 else None,
            "close_price": close_price,
            "list_price": list_price,
            "close_date": row["close_date"].isoformat(),
            "days_on_market": dom if dom is not None and dom >= 0 else None,
            "over_under_asking_pct": over_under,
        })
    cache.set(cache_key, rows, RECENT_SALES_LOCAL_CACHE_SECONDS)
    return rows


def recent_sales_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Headline figures for a recent-sales list (after its filters)."""
    prices = [float(row["close_price"]) for row in rows if row.get("close_price")]
    deltas = [float(row["over_under_asking_pct"]) for row in rows if row.get("over_under_asking_pct") is not None]
    doms = [float(row["days_on_market"]) for row in rows if row.get("days_on_market") is not None]
    return {
        "count": len(rows),
        "median_close_price": _median(prices),
        "avg_over_under_asking_pct": round(sum(deltas) / len(deltas), 1) if deltas else None,
        "over_asking_share": round(100 * sum(1 for d in deltas if d > 0) / len(deltas)) if deltas else None,
        "median_days_on_market": _median(doms),
    }


def get_recent_sales(city: str, days: int) -> list[dict[str, Any]]:
    """Closed residential sales in ``city`` over ``days``, newest first.

    Local catalogue for the cities the sold sync covers (cached 15 min),
    AMPRE for any other city (cached 1h).
    """
    if _uses_local_sales(city):
        return _local_recent_sales(city, days)
    # v3 includes the listing brokerage.
    cache_key = f"recent-sales:v3:{hashlib.md5(city.lower().encode()).hexdigest()}:{days}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    now = timezone.now()
    start = (now - timedelta(days=days)).date().isoformat()
    end = (now + timedelta(days=1)).date().isoformat()
    raw = _fetch_recent_sales_raw(
        f"{ampre_city_filter(city)} "
        "and StandardStatus eq 'Closed' and TransactionType eq 'For Sale' "
        f"and {RESIDENTIAL_SOLD_CLAUSE} "
        f"and CloseDate ge {start} and CloseDate lt {end}"
    )
    rows = [r for r in (_recent_sale_row(row) for row in raw) if r]
    cache.set(cache_key, rows, RECENT_SALES_CACHE_SECONDS)
    return rows


# Sell-page / UI labels → SOLD_PROPERTY_TYPES keys (plus luxury price band).
RECENT_SALES_TYPE_ALIASES: dict[str, str] = {
    "detached": "detached",
    "semi": "semi",
    "semi-detached": "semi",
    "semi_detached": "semi",
    "townhome": "townhouse",
    "townhouse": "townhouse",
    "condo": "condo_apartment",
    "condo_apartment": "condo_apartment",
    "condo_townhouse": "condo_townhouse",
    "luxury": "luxury",
}
LUXURY_CLOSE_PRICE_MIN = 1_500_000


def _parse_min_int(raw: str | None) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip().lower().replace("+", "")
    if not text:
        return None
    try:
        value = int(float(text))
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _parse_min_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = str(raw).strip().lower().replace("+", "")
    if not text:
        return None
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def filter_recent_sales(
    rows: list[dict[str, Any]],
    *,
    property_type: str | None = None,
    beds_min: int | None = None,
    baths_min: int | None = None,
    garages_min: int | None = None,
    garages_max: int | None = None,
    lot_width_min: float | None = None,
) -> list[dict[str, Any]]:
    """Apply sell-page filters on top of a city+days recent-sales cache."""
    type_key = RECENT_SALES_TYPE_ALIASES.get((property_type or "").strip().lower())
    prefixes = SOLD_PROPERTY_TYPES.get(type_key or "", None) if type_key and type_key != "luxury" else None

    filtered: list[dict[str, Any]] = []
    for row in rows:
        if type_key == "luxury":
            price = row.get("close_price") or 0
            if float(price) < LUXURY_CLOSE_PRICE_MIN:
                continue
        elif prefixes:
            sub = (row.get("property_sub_type") or "").strip()
            if not any(sub.startswith(prefix) for prefix in prefixes):
                continue
        if beds_min is not None:
            beds = row.get("bedrooms")
            if beds is None or int(beds) < beds_min:
                continue
        if baths_min is not None:
            baths = row.get("bathrooms")
            if baths is None or int(baths) < baths_min:
                continue
        garage = row.get("garage_spaces")
        if garages_min is not None:
            if garage is None or int(garage) < garages_min:
                continue
        if garages_max is not None:
            # "No garage" on the sell form: treat missing as 0.
            spaces = 0 if garage is None else int(garage)
            if spaces > garages_max:
                continue
        if lot_width_min is not None:
            frontage = row.get("lot_frontage")
            if frontage is None or float(frontage) < lot_width_min:
                continue
        filtered.append(row)
    return filtered


class RecentSalesAPIView(APIView):
    """GET /api/mls/market/recent-sales/?city=&days=30&page=1
    [&property_type=&beds_min=&baths_min=&garages_min=&garages_max=&lot_width_min=]

    TRREB's VOW rules require a registered, signed-in user before sold prices
    are shown. Signed-out viewers still get the list, as locked rows: address,
    type, beds and baths, with prices, dates, days on market and the price
    summary removed (services/sold_access.redact_recent_sales_payload).
    """

    permission_classes = [AllowAny]

    def get(self, request):
        from mls.services.sold_access import MAX_SOLD_RESULTS, redact_recent_sales_payload, viewer_can_view_sold

        city = (request.query_params.get("city") or "").strip()[:60]
        if not city:
            return Response({"error": "Provide city."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            days = int(request.query_params.get("days") or 30)
        except ValueError:
            days = 30
        if days not in RECENT_SALES_DAY_OPTIONS:
            days = 30
        try:
            page = max(1, int(request.query_params.get("page") or 1))
        except ValueError:
            page = 1
        property_type = (request.query_params.get("property_type") or "").strip()[:40]
        beds_min = _parse_min_int(request.query_params.get("beds_min") or request.query_params.get("beds"))
        baths_min = _parse_min_int(request.query_params.get("baths_min") or request.query_params.get("baths"))
        garages_min = _parse_min_int(
            request.query_params.get("garages_min") or request.query_params.get("garage")
        )
        garages_max = _parse_min_int(request.query_params.get("garages_max"))
        lot_width_min = _parse_min_float(
            request.query_params.get("lot_width_min") or request.query_params.get("lot_width")
        )
        try:
            rows = get_recent_sales(city, days)
        except AmpreClientError as exc:
            logger.warning("recent-sales upstream failure for %s: %s", city, exc)
            return Response(
                {"error": "Sold data is temporarily unavailable."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        rows = filter_recent_sales(
            rows,
            property_type=property_type or None,
            beds_min=beds_min,
            baths_min=baths_min,
            garages_min=garages_min,
            garages_max=garages_max,
            lot_width_min=lot_width_min,
        )
        shown = rows[:MAX_SOLD_RESULTS]
        start = (page - 1) * RECENT_SALES_PAGE_SIZE
        payload = {
            "city": city,
            "days": days,
            # One search lists at most 100 sales (VOW rules); the summary covers all.
            "count": len(shown),
            "total_matches": len(rows),
            "results_capped": len(shown) < len(rows),
            "page": page,
            "page_size": RECENT_SALES_PAGE_SIZE,
            "truncated": len(rows) >= RECENT_SALES_MAX_ROWS,
            "property_type": property_type or None,
            "beds_min": beds_min,
            "baths_min": baths_min,
            "garages_min": garages_min,
            "garages_max": garages_max,
            "lot_width_min": lot_width_min,
            "day_options": list(RECENT_SALES_DAY_OPTIONS),
            "summary": recent_sales_summary(rows),
            "results": shown[start:start + RECENT_SALES_PAGE_SIZE],
        }
        if not viewer_can_view_sold(request.user):
            payload = redact_recent_sales_payload(payload)
        return Response(payload)
