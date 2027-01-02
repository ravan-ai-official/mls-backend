"""``transaction_type=all``: every kind of listing in one result list.

The list mixes three inventories:

- MLS listings: for sale and for rent, plus sold for signed-in viewers (VOW
  rules: anonymous visitors never get sold rows here)
- preconstruction projects
- assignments

MLS rows lead. While both sides last, every PERIOD-th card (at SLOT) is a
precon or assignment card; when one side runs out the other fills the rest.
Precon projects come before assignments on the non-MLS side. The order is a
pure function of the two totals, so offset paging never repeats or skips a card.

Precon and assignments are only included when every filter in the request is
one they can honour (a search term, city, home type, beds, baths, size,
maintenance, ownership, keywords). Any MLS-only filter (open house, lot size,
a map area, ...) makes the list MLS-only rather than show projects that ignore
the filter.
"""

from __future__ import annotations

import logging

from django.http import QueryDict

from mls.services.listing_search import cached_count, search_queryset
from mls.services.sold_access import (
    cap_mixed_search,
    MAX_SOLD_RESULTS,
    sold_scope,
    has_sold_price_filter,
    is_vow_restricted_property,
    redact_sold_property_payload,
    viewer_can_view_sold,
)
from mls.services.unified_listings import (
    ASSIGNMENT_HOME_TYPES,
    PRECON_HOME_TYPES,
    filter_assignment_queryset,
    filter_precon_queryset,
    normalize_assignment,
    normalize_precon,
    stamp_mls_rows,
)

logger = logging.getLogger(__name__)

PERIOD = 6
SLOT = 2

# Request keys that are not filters.
_NON_FILTER_KEYS = frozenset({
    "limit", "offset", "transaction_type", "orderby", "ordering", "allow_fallback",
    "compact", "session_key", "semantic", "status", "standard_status", "status_group",
})
# Filters precon and assignments understand too (same parameter names).
_SHARED_FILTER_KEYS = frozenset({
    "search", "city", "home_type", "bedrooms", "bathrooms", "beds_min", "baths_min",
    "sqft_min", "sqft_max", "maintenance_fee_min", "maintenance_fee_max",
    "common_interest", "keywords",
})
_STATUS_KEYS = ("status", "standard_status", "status_group")


INCLUDE_NON_MLS_IN_ALL = False


def non_mls_slots(n: int) -> int:
    """How many of the first ``n`` positions are non-MLS slots in the pattern."""
    return n // PERIOD + (1 if n % PERIOD > SLOT else 0)


def split_position(n: int, non_mls_total: int, mls_total: int) -> tuple[int, int]:
    """``(non-MLS, MLS)`` cards among the first ``n`` positions of the mixed list."""
    non_mls = min(non_mls_total, max(non_mls_slots(n), n - mls_total))
    return non_mls, n - non_mls


def _present(params, key) -> bool:
    values = params.getlist(key) if hasattr(params, "getlist") else [params.get(key)]
    return any(str(v or "").strip() for v in values)


def _explicit_status(params) -> bool:
    return any(_present(params, key) for key in _STATUS_KEYS)


def _requested_home_types(params) -> set[str]:
    values = params.getlist("home_type") if hasattr(params, "getlist") else [params.get("home_type")]
    out = set()
    for raw in values:
        # "condo.Condo Apartment" is a board type of the group "condo".
        out.update(item.strip().lower().partition(".")[0] for item in str(raw or "").split(",") if item.strip())
    return out


def non_mls_allowed(params) -> bool:
    """True when precon and assignments can honour every filter in ``params``."""
    if _explicit_status(params):
        return False
    for key in params.keys():
        if key in _NON_FILTER_KEYS or not _present(params, key):
            continue
        if key not in _SHARED_FILTER_KEYS:
            return False
    return True


def _inventory_applies(params, allowed_home_types) -> bool:
    """A picked home type must exist in this inventory, or it would be ignored."""
    picked = _requested_home_types(params)
    return not picked or bool(picked & allowed_home_types)


def mls_params(params: QueryDict, user) -> QueryDict:
    """The MLS side's params: active and sold listings.

    Signed-out viewers get the sold ones as locked cards (redacted rows), but
    not when they filter by price: a price range would reveal what a home
    sold for, so then "All" is active listings only for them.
    """
    out = params.copy()  # a mutable copy
    if not _explicit_status(params):
        locked_price_search = not viewer_can_view_sold(user) and has_sold_price_filter(params)
        out["status_group"] = "active" if locked_price_search else "active,sold"
    return out


def build_all_filter_payload(*, request, limit: int, offset: int, allow_delisted: bool, card_row=None) -> dict:
    """The mixed list for ``transaction_type=all`` in the filter/ envelope."""
    params = request.GET
    mls_query = mls_params(params, request.user)
    qs, price_field = search_queryset(mls_query, allow_delisted=allow_delisted)
    mls_total = matches = cached_count(mls_query, allow_delisted=allow_delisted, qs=qs)
    order_by = params.get("orderby") or "-modification_timestamp"
    if order_by == "relevance":
        order_by = "-modification_timestamp"
    if order_by.lstrip("-") == "list_price":
        order_by = order_by.replace("list_price", price_field)
    scope = sold_scope(mls_query)
    if scope == "mixed":
        qs, mls_total = cap_mixed_search(
            qs, mls_query, (order_by, "listing_key"), allow_delisted=allow_delisted, total=mls_total
        )
    elif scope == "sold":
        mls_total = min(mls_total, MAX_SOLD_RESULTS)

    # Pre-construction and assignments have their own pages now: All is MLS
    # only (for sale, for rent and sold).
    include_non_mls = INCLUDE_NON_MLS_IN_ALL and non_mls_allowed(params)
    precon_qs = assignment_qs = None
    precon_total = assignment_total = 0
    if include_non_mls and _inventory_applies(params, PRECON_HOME_TYPES):
        precon_qs = filter_precon_queryset(params)
        precon_total = precon_qs.count()
    if include_non_mls and _inventory_applies(params, ASSIGNMENT_HOME_TYPES):
        assignment_qs = filter_assignment_queryset(params)
        assignment_total = assignment_qs.count()
    non_mls_total = precon_total + assignment_total
    total = mls_total + non_mls_total

    start = max(0, min(offset, total))
    end = min(start + limit, total)
    a0, m0 = split_position(start, non_mls_total, mls_total)
    a1, m1 = split_position(end, non_mls_total, mls_total)

    # MLS rows for this page.
    mls_objects = list(qs.order_by(order_by, "listing_key")[m0:m1]) if m1 > m0 else []
    mls_rows, sold_locked = _mls_rows(request, mls_objects, card_row=card_row)

    # Precon then assignment rows for this page.
    non_mls_rows: list[dict] = []
    if a1 > a0:
        if precon_qs is not None and a0 < precon_total:
            for obj in precon_qs[a0:min(a1, precon_total)]:
                non_mls_rows.append(normalize_precon(obj))
        if assignment_qs is not None and a1 > precon_total:
            lo, hi = max(a0, precon_total) - precon_total, a1 - precon_total
            for obj in assignment_qs[lo:hi]:
                non_mls_rows.append(normalize_assignment(obj, request=request))

    results = []
    mls_iter, non_mls_iter = iter(mls_rows), iter(non_mls_rows)
    for position in range(start, end):
        before, _ = split_position(position, non_mls_total, mls_total)
        after, _ = split_position(position + 1, non_mls_total, mls_total)
        row = next(non_mls_iter, None) if after > before else next(mls_iter, None)
        if row is not None:
            results.append(row)

    payload = {
        "count": total,
        "next": offset + limit if end < total else None,
        "previous": offset - limit if offset >= limit else None,
        "results": results,
        "results_capped": mls_total < matches,
        "total_matches": matches + non_mls_total,
        "inventory_kind": "all",
        "inventory_counts": {
            "mls": mls_total,
            "precon": precon_total,
            "assignment": assignment_total,
        },
        "ranked_by_relevance": False,
        "fallback_applied": False,
        "fallback_stage": None,
        "suggested_locations": [],
    }
    if sold_locked:
        payload["sold_locked"] = True
        payload["sold_login_required"] = True
    return payload


def _mls_rows(request, objects, *, card_row=None) -> tuple[list[dict], bool]:
    """Serialized MLS cards (with VOW redaction for anonymous viewers), and
    whether any card was redacted."""
    if not objects:
        return [], False
    from mls.serializers import PropertySerializer
    from mls.services.listing_offices import fill_listing_brokerage

    context = {"request": request, "sold_view": viewer_can_view_sold(request.user)}
    rows = stamp_mls_rows(list(PropertySerializer(objects, many=True, context=context).data))
    try:
        rows = fill_listing_brokerage(rows)
    except Exception:  # a card credit must never break search
        logger.exception("Listing brokerage fill failed for the all-listings search")
    locked = False
    if not viewer_can_view_sold(request.user):
        redacted = []
        for row, prop in zip(rows, objects):
            if is_vow_restricted_property(prop):
                redacted.append(redact_sold_property_payload(row))
                locked = True
            else:
                redacted.append(row)
        rows = redacted
    if card_row is not None and str(request.GET.get("compact") or "").lower() in {"1", "true", "yes"}:
        rows = [card_row(row) for row in rows]
    return rows, locked
