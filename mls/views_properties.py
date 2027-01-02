import json
import logging
import re
from decimal import Decimal

from django.core.cache import cache
from django.core.paginator import Paginator
from django.utils import timezone
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import serializers
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, OpenApiTypes, extend_schema, inline_serializer
from django.db.models import Q

from .models import Property, SearchEvent
from .serializers import PropertySerializer
from .services.listing_embeddings import rank_ids
from .services.listing_search import SearchParamError, cached_count, search_queryset
from .services.sold_access import DELISTED_STATUSES, SOLD_STATUSES
from .services.query_helpers import (
    price_field_for,
    _apply_fallback_pipeline,
    _build_property_filter_cache_key,
    _is_truthy,
    viewer_can_see_delisted,
)
from .views import (
    MAP_VIEW_CACHE_TTL_SECONDS,
)

logger = logging.getLogger(__name__)


# Fields only the listing page shows; cards (compact=1) go without them.
# The REALTOR.ca link stays: every card must carry it (CREA DDF rules).
CARD_DROP_FIELDS = ("directions", "virtual_tour_url")
CARD_REMARKS_CHARS = 200
_SQFT_PHRASE = re.compile(r"\d[\d,]*\s*(?:sq\.?\s*ft|sqft|square\s*feet)", re.IGNORECASE)


def card_row(row: dict) -> dict:
    """A search result trimmed to what a listing card reads.

    The description is most of a result's weight (about 40%) and cards only
    scan it for a size ("1,850 sq ft") when no size field is filled, so a
    snippet that keeps that phrase serves them. The listing page loads the
    full record from its own endpoint.
    """
    out = {key: value for key, value in row.items() if key not in CARD_DROP_FIELDS}
    remarks = out.get("public_remarks")
    if isinstance(remarks, str) and len(remarks) > CARD_REMARKS_CHARS:
        snippet = remarks[:CARD_REMARKS_CHARS].rsplit(" ", 1)[0] + "…"
        sqft = _SQFT_PHRASE.search(remarks)
        if sqft and sqft.group(0) not in snippet:
            snippet = f"{snippet} {sqft.group(0)}"
        out["public_remarks"] = snippet
    return out


def _point_in_polygon(lat, lng, polygon):
    inside = False
    previous = polygon[-1]
    for current in polygon:
        cy, cx = current["lat"], current["lng"]
        py, px = previous["lat"], previous["lng"]
        intersects = (cy > lat) != (py > lat) and lng < (px - cx) * (lat - cy) / (py - cy) + cx
        if intersects:
            inside = not inside
        previous = current
    return inside


# "Best match" scores at most this many filtered listings (newest first);
# the result count is capped to it, which the rolling DDF cache rarely hits
# once a city or price filter applies.
RELEVANCE_POOL = 2000


def _relevance_order(final_qs, text):
    """Filtered listing ids ordered by similarity to ``text``, or None to keep
    the normal order (no embeddings yet, or OpenAI unavailable)."""
    if isinstance(final_qs, list):
        ids = [prop.id for prop in final_qs[:RELEVANCE_POOL]]
    else:
        ids = list(final_qs.values_list("id", flat=True)[:RELEVANCE_POOL])
    return rank_ids(ids, text)


class PropertyFilterView(APIView):
    """
    GET /api/properties/

    Full-featured property search using your local Property model (PostgreSQL)
    No DDF API calls -> No 400/500 errors -> Super fast
    """

    @extend_schema(
        summary="Filter properties",
        description="Search local MLS properties using text, location, map bounds, status, and date filters.",
        parameters=[
            OpenApiParameter("limit", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False, description="Page size, capped at 100. Defaults to 6."),
            OpenApiParameter("offset", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("search", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("city", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("status", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("has_lease", OpenApiTypes.BOOL, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("lat_min", OpenApiTypes.NUMBER, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("lat_max", OpenApiTypes.NUMBER, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("lng_min", OpenApiTypes.NUMBER, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("lng_max", OpenApiTypes.NUMBER, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("sold_days", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("modified_since", OpenApiTypes.DATETIME, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("orderby", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False, description="A field (e.g. -list_price), or 'relevance' to rank by similarity to `semantic`."),
            OpenApiParameter("semantic", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False, description="Soft preferences from AI search (e.g. 'near subway, big backyard'). Used only with orderby=relevance; never filters."),
            OpenApiParameter("price_min", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False, description="Minimum list_price."),
            OpenApiParameter("price_max", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False, description="Maximum list_price."),
            OpenApiParameter("beds_min", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False, description="Minimum bedrooms_total."),
            OpenApiParameter("baths_min", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False, description="Minimum bathrooms_total_integer."),
            OpenApiParameter("property_sub_type", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False, description="Repeatable. Comma-separated or repeated param values (e.g. 'Detached,Condo Apartment')."),
            OpenApiParameter("home_type", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False, description="Repeatable or CSV, OR'd. A group (detached|semi|townhouse|condo|multiplex|land|commercial|other) or a value from facets ?v=2 property_types, e.g. other.Modular Home."),
            OpenApiParameter(
                "sqft_min",
                OpenApiTypes.INT,
                OpenApiParameter.QUERY,
                required=False,
                description="Minimum living area (above-grade → living_area → building_area_total).",
            ),
            OpenApiParameter(
                "sqft_max",
                OpenApiTypes.INT,
                OpenApiParameter.QUERY,
                required=False,
                description="Maximum living area (above-grade → living_area → building_area_total).",
            ),
            OpenApiParameter("year_built_min", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False, description="Minimum year_built."),
            OpenApiParameter("garages_min", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False, description="Minimum garage / parking spaces."),
            OpenApiParameter("stories_min", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False, description="Minimum number of floors/stories."),
            OpenApiParameter("year_built_max", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False, description="Latest year built."),
            OpenApiParameter("stories_max", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False, description="Most floors."),
            OpenApiParameter("maintenance_fee_min", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False, description="Lowest monthly maintenance fee."),
            OpenApiParameter("maintenance_fee_max", OpenApiTypes.INT, OpenApiParameter.QUERY, required=False, description="Highest monthly maintenance fee."),
            OpenApiParameter("listed_since", OpenApiTypes.DATE, OpenApiParameter.QUERY, required=False, description="First listed on or after this date (YYYY-MM-DD)."),
            OpenApiParameter("basement", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False, description="Basement: yes | finished | unfinished | apartment | none."),
            OpenApiParameter("has_open_house", OpenApiTypes.BOOL, OpenApiParameter.QUERY, required=False, description="Restrict to listings with an upcoming open house (defaults to today onwards). Alias: open_house=1."),
            OpenApiParameter(
                "has_livestream",
                OpenApiTypes.BOOL,
                OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Restrict to listings with an upcoming open house that has a "
                    "non-empty livestream_url. Alias: livestream=1. When both "
                    "has_open_house and has_livestream are set, livestream-only "
                    "(stricter) wins."
                ),
            ),
            OpenApiParameter("open_house_from", OpenApiTypes.DATE, OpenApiParameter.QUERY, required=False, description="Open-house date lower bound (YYYY-MM-DD)."),
            OpenApiParameter("open_house_to", OpenApiTypes.DATE, OpenApiParameter.QUERY, required=False, description="Open-house date upper bound (YYYY-MM-DD)."),
            OpenApiParameter("allow_fallback", OpenApiTypes.BOOL, OpenApiParameter.QUERY, required=False, description="Opt-in only. Default is strict: no matches returns count=0. Set true to enable relaxed/nearby/safety-net fallback."),
        ],
        responses={
            200: OpenApiResponse(response=inline_serializer(
                name="PropertyFilterResponse",
                fields={
                    "count": serializers.IntegerField(),
                    "next": serializers.IntegerField(allow_null=True),
                    "previous": serializers.IntegerField(allow_null=True),
                    "results": PropertySerializer(many=True),
                    "fallback_applied": serializers.BooleanField(required=False),
                },
            )),
            400: OpenApiResponse(description="Invalid query parameter."),
        },
        auth=[],
    )
    def get(self, request):
        from mls.services.sold_access import (
            request_is_sold_query,
            viewer_can_view_sold,
            without_sold_price_filters,
        )
        from mls.services.unified_listings import (
            build_non_mls_filter_payload,
            is_non_mls_transaction,
            stamp_mls_rows,
        )

        allow_delisted = viewer_can_see_delisted(request.user)
        # Signed-out viewers still get sold listings, as locked cards: the rows
        # are redacted below (no prices, dates or history). Their price filters
        # are dropped so a price range can't reveal what a home sold for.
        if request_is_sold_query(request.GET) and not viewer_can_view_sold(request.user):
            request._request.GET = without_sold_price_filters(request.GET)

        limit = min(int(request.GET.get("limit", 6)), 100)
        offset = int(request.GET.get("offset", 0))

        if not is_non_mls_transaction(request.GET):
            from mls.services.listing_refresh import import_searched_listing

            import_searched_listing(request.GET.get("search"))

        # Preconstruction / assignments: dedicated inventory, same envelope.
        if is_non_mls_transaction(request.GET):
            txn = str(request.GET.get("transaction_type") or "").strip().lower()
            payload = build_non_mls_filter_payload(
                request=request,
                transaction_type=txn,
                limit=limit,
                offset=offset,
            )
            return Response(payload)

        # "All": for sale, for rent, sold (signed-in viewers), preconstruction
        # and assignments in one list. A drawn map area, the relaxed fallback
        # and relevance ranking stay on the MLS-only path below.
        txn = str(request.GET.get("transaction_type") or "").strip().lower()
        if (
            txn == "all"
            and not request.GET.get("polygon")
            and not _is_truthy(request.GET.get("allow_fallback") or "")
            and request.GET.get("orderby") != "relevance"
        ):
            from mls.services.all_listings import build_all_filter_payload

            try:
                payload = build_all_filter_payload(
                    request=request,
                    limit=limit,
                    offset=offset,
                    allow_delisted=allow_delisted,
                    card_row=card_row,
                )
            except SearchParamError as exc:
                return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            self._record_search(request, payload["count"])
            return Response(payload)

        filter_cache_key = _build_property_filter_cache_key(request)
        cached_payload = cache.get(filter_cache_key)
        if cached_payload is not None:
            return Response(cached_payload)

        # One filter for list, tab counts, facets and map (listing_search).
        try:
            qs, price_field = search_queryset(request.GET, allow_delisted=allow_delisted)
        except SearchParamError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        order_by = request.GET.get("orderby", "-modification_timestamp")
        # "relevance" (AI search's "Best match") ranks by description
        # similarity after filtering; the SQL step keeps newest-first so
        # equal scores and unembedded listings stay in a sensible order.
        semantic = (request.GET.get("semantic") or "").strip()[:300]
        rank_by_relevance = order_by == "relevance"
        if rank_by_relevance:
            order_by = "-modification_timestamp"
        if order_by.lstrip("-") == "list_price":
            order_by = order_by.replace("list_price", price_field)
        # listing_key (unique) breaks ties. Price, beds and size sorts tie
        # constantly, and Postgres may order tied rows differently per query,
        # so offset paging repeated some homes across pages and skipped others.
        fallback = _is_truthy(request.GET.get("allow_fallback") or "")
        if fallback:
            # Opt-in relaxed search (old clients only; the site sends false).
            base_qs, _ = price_field_for(Property.objects.all(), request.GET)
            final_qs, fallback_meta = _apply_fallback_pipeline(
                base_qs, request.GET, (order_by, "listing_key"), allow_delisted=allow_delisted
            )
        else:
            final_qs = qs.order_by(order_by, "listing_key")
            fallback_meta = {
                "fallback_applied": False,
                "fallback_stage": None,
                "suggested_locations": [],
            }

        polygon = None
        if request.GET.get("polygon"):
            try:
                raw_polygon = json.loads(request.GET["polygon"])
                if not isinstance(raw_polygon, list) or len(raw_polygon) < 3:
                    raise ValueError
                polygon = [
                    {"lat": float(point["lat"]), "lng": float(point["lng"])}
                    for point in raw_polygon
                ]
            except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                return Response({"error": "polygon must contain at least three lat/lng points"}, status=status.HTTP_400_BAD_REQUEST)

        if polygon:
            # Narrow in SQL to the polygon's bounding box first. The exact
            # point-in-polygon test below runs in Python over every row it is
            # given, so without this it iterated the whole filtered catalogue;
            # the bbox is a strict superset of the polygon, so no match is lost.
            # latitude/longitude are DecimalFields, compared directly (indexed).
            lats = [point["lat"] for point in polygon]
            lngs = [point["lng"] for point in polygon]
            final_qs = final_qs.filter(
                latitude__isnull=False,
                longitude__isnull=False,
                latitude__gte=Decimal(str(min(lats))),
                latitude__lte=Decimal(str(max(lats))),
                longitude__gte=Decimal(str(min(lngs))),
                longitude__lte=Decimal(str(max(lngs))),
            )
            final_qs = [
                prop
                for prop in final_qs.iterator(chunk_size=1000)
                if prop.latitude is not None
                and prop.longitude is not None
                and _point_in_polygon(float(prop.latitude), float(prop.longitude), polygon)
            ]

        # At most 100 sold or off-market homes per search (VOW rules).
        from mls.services.sold_access import MAX_SOLD_RESULTS, cap_mixed_search, sold_scope

        scope, matches = sold_scope(request.GET), None
        if scope == "mixed" and isinstance(final_qs, list):
            sold_words = SOLD_STATUSES | DELISTED_STATUSES
            kept, sold_kept = [], 0
            matches = len(final_qs)
            for prop in final_qs:
                if (prop.standard_status or "").strip().lower() in sold_words:
                    sold_kept += 1
                    if sold_kept > MAX_SOLD_RESULTS:
                        continue
                kept.append(prop)
            final_qs = kept
        elif scope == "mixed" and not fallback:
            matches = cached_count(request.GET, allow_delisted=allow_delisted, qs=qs)
            final_qs, mixed_total = cap_mixed_search(
                final_qs, request.GET, (order_by, "listing_key"), allow_delisted=allow_delisted, total=matches
            )

        ranked_ids = _relevance_order(final_qs, semantic) if rank_by_relevance and semantic else None
        if scope == "sold" and ranked_ids is not None:
            matches, ranked_ids = len(ranked_ids), ranked_ids[:MAX_SOLD_RESULTS]
        elif scope == "sold" and (fallback or isinstance(final_qs, list)):
            matches = len(final_qs) if isinstance(final_qs, list) else final_qs.count()
            final_qs = final_qs[:MAX_SOLD_RESULTS]
        if ranked_ids is not None:
            # Page over the ranked ids, then load just that page's rows from
            # the filtered queryset so its annotations (rent price) survive.
            paginator = Paginator(ranked_ids, limit)
            page = paginator.get_page((offset // limit) + 1)
            page_ids = list(page.object_list)
            if isinstance(final_qs, list):
                by_id = {prop.id: prop for prop in final_qs}
            else:
                by_id = {prop.id: prop for prop in final_qs.filter(id__in=page_ids)}
            page_objects = [by_id[pid] for pid in page_ids if pid in by_id]
            total, has_next = paginator.count, page.has_next()
        elif fallback or isinstance(final_qs, list):
            paginator = Paginator(final_qs, limit)
            page = paginator.get_page((offset // limit) + 1)
            page_objects = page.object_list
            total, has_next = paginator.count, page.has_next()
        else:
            # The total is the expensive part (seconds for a broad search):
            # shared and cached across pages, sorts and the facets request.
            if matches is None:
                matches = cached_count(request.GET, allow_delisted=allow_delisted, qs=qs)
            total = mixed_total if scope == "mixed" else matches
            if scope == "sold":
                total = min(total, MAX_SOLD_RESULTS)
            last_page_start = max(0, ((max(total, 1) - 1) // limit) * limit)
            start = min(offset - offset % limit, last_page_start)
            page_objects = list(final_qs[start : min(start + limit, total) if scope == "sold" else start + limit])
            has_next = start + limit < total

        from mls.services.sold_access import (
            is_vow_restricted_property,
            redact_sold_property_payload,
            request_is_sold_query,
            viewer_can_view_sold,
        )

        can_view_sold = viewer_can_view_sold(request.user)
        serializer = PropertySerializer(
            page_objects, many=True, context={"request": request, "sold_view": can_view_sold}
        )
        results = stamp_mls_rows(list(serializer.data))
        # Many rows, sold ones especially, are stored without a listing
        # office: the detail page fills it from AMPRE only when someone opens
        # the listing. Fill this page's missing names here (local, cache, then
        # AMPRE; found names are saved) so every card can say who listed it.
        # Keeps row order, which the redaction zip below relies on.
        from .services.listing_offices import fill_listing_brokerage

        try:
            results = fill_listing_brokerage(results)
        except Exception:  # a card credit must never break search
            logger.exception("Listing brokerage fill failed for property filter")
        sold_query = request_is_sold_query(request.GET)
        sold_locked = False
        if not can_view_sold:
            redacted = []
            for row, prop in zip(results, page_objects):
                if sold_query or is_vow_restricted_property(prop):
                    redacted.append(redact_sold_property_payload(row))
                    sold_locked = True
                else:
                    redacted.append(row)
            results = redacted
        if _is_truthy(request.GET.get("compact") or ""):
            results = [card_row(row) for row in results]

        payload = {
            "count": total,
            "next": offset + limit if has_next else None,
            "previous": offset - limit if offset >= limit else None,
            "results": results,
            # More homes match than one search may show.
            "results_capped": matches is not None and total < matches,
            "total_matches": matches if matches is not None else total,
            "inventory_kind": "mls",
            "ranked_by_relevance": ranked_ids is not None,
            **fallback_meta,
        }
        if sold_locked or (sold_query and not can_view_sold):
            payload["sold_locked"] = True
            payload["sold_login_required"] = True
            payload["access"] = "login_required"
        cache.set(filter_cache_key, payload, MAP_VIEW_CACHE_TTL_SECONDS)
        self._record_search(request, total)
        return Response(payload)

    @staticmethod
    def _record_search(request, total):
        query = (request.GET.get("search") or "").strip()
        city = (request.GET.get("city") or "").strip()
        # Internal replays (saved-search alerts) are not user searches.
        if (query or city) and not getattr(request, "_skip_search_event", False):
            SearchEvent.objects.create(
                user=request.user if request.user.is_authenticated else None,
                session_key=(request.headers.get("X-Session-Key", "") or request.GET.get("session_key", ""))[:64],
                query=query[:255],
                city=city[:255],
                filters_json={k: v for k, v in request.GET.items() if k != "session_key"},
                result_count=total,
            )
