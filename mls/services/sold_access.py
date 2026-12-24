"""VOW / sold-data access: login required for sold and off-market history.

Anonymous users must not receive sold prices, historical sale data, delisted
inventory, or personalization-adjacent sold feeds. List/detail endpoints may
still return a locked stub (``sold_locked`` / ``access=login_required``) so the
frontend can show a sign-in wall instead of a hard blank error.

Sold listings themselves are never hidden: anonymous viewers get the same rows
as locked cards (photo, address, beds and baths), with every price, date,
history and description removed. The frontend draws a lock over them.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

from mls.services.query_helpers import STATUS_GROUPS, _split_csv, is_delisted_status

SOLD_STATUSES = {s.lower() for s in STATUS_GROUPS.get("sold", set())}
DELISTED_STATUSES = {s.lower() for s in STATUS_GROUPS.get("de-listed", set())}

# Fields cleared on list/detail payloads for anonymous sold / off-market views.
_REDACT_KEYS = (
    "close_price",
    "list_price",
    "previous_list_price",
    "original_list_price",
    "lease_amount",
    "total_actual_rent",
    "public_remarks",
    "ai_summary_markdown",
    "rooms",
    "washrooms",
    "washroom_info",
    "features",
    "inclusions",
    "inclusions_list",
    "interior_features",
    "interior_features_list",
    "history",
    "living_area_range",
    "tax_annual_amount",
    "association_fee",
    "association_fee_includes",
    "days_on_market",
    "cumulative_days_on_market",
    "dom",
    "cdom",
    "original_entry_timestamp",
    "status_change_timestamp",
    "price_change_timestamp",
    "close_date",
    "virtual_tour_url",
    "documents_available",
    "tax_legal_description",
    "possession",
)


def viewer_can_view_sold(user) -> bool:
    """Any authenticated account may view full sold / VOW historical data."""
    return bool(getattr(user, "is_authenticated", False))


def request_is_sold_query(params: Mapping[str, Any] | None) -> bool:
    """True when the request is asking for sold/closed inventory."""
    if not params:
        return False
    txn = str(params.get("transaction_type") or "").strip().lower()
    if txn == "sold":
        return True
    if params.get("sold_within_days") not in (None, ""):
        return True
    if params.get("sold_from") not in (None, "") or params.get("sold_to") not in (None, ""):
        return True
    if params.get("sold_days") not in (None, ""):
        return True
    groups = {g.strip().lower() for g in _split_csv(str(params.get("status_group") or ""))}
    if "sold" in groups:
        return True
    for key in ("status", "standard_status"):
        raw = str(params.get(key) or "").strip().lower()
        if raw in SOLD_STATUSES:
            return True
    return False


def request_is_delisted_query(params: Mapping[str, Any] | None) -> bool:
    """True when the request asks for expired / withdrawn / terminated stock."""
    if not params:
        return False
    groups = {g.strip().lower() for g in _split_csv(str(params.get("status_group") or ""))}
    if "de-listed" in groups or "delisted" in groups:
        return True
    for key in ("status", "standard_status"):
        raw = str(params.get(key) or "").strip()
        if is_delisted_status(raw):
            return True
    return False


def is_sold_property(prop_or_status) -> bool:
    """True when a Property instance (or status string) is in the sold group."""
    if prop_or_status is None:
        return False
    if isinstance(prop_or_status, str):
        status = prop_or_status
    else:
        status = getattr(prop_or_status, "standard_status", None) or ""
    return (status or "").strip().lower() in SOLD_STATUSES


def is_vow_restricted_property(prop_or_status) -> bool:
    """Sold or delisted listings require login for full VOW fields."""
    if prop_or_status is None:
        return False
    if isinstance(prop_or_status, str):
        status = prop_or_status
    else:
        status = getattr(prop_or_status, "standard_status", None) or ""
    normalized = (status or "").strip().lower()
    return normalized in SOLD_STATUSES or normalized in DELISTED_STATUSES


def _thumb_only_media(media_value: Any) -> list:
    """Keep at most one media row so locked cards can still show a blurred photo."""
    if not media_value:
        return []
    if isinstance(media_value, list):
        return media_value[:1]
    return media_value


def redact_sold_property_payload(data: dict) -> dict:
    """Return a copy safe for anonymous sold / off-market cards/detail."""
    out = deepcopy(data) if isinstance(data, dict) else {}
    list_like = {
        "rooms",
        "washrooms",
        "washroom_info",
        "features",
        "inclusions_list",
        "interior_features_list",
        "history",
    }
    for key in _REDACT_KEYS:
        if key in out:
            out[key] = [] if key in list_like else None
    if "media" in out:
        out["media"] = _thumb_only_media(out.get("media"))
    out["sold_locked"] = True
    out["access"] = "login_required"
    return out


def redact_sold_history_payload(payload: dict) -> dict:
    """Strip prices and timelines from snapshots/history for anonymous viewers."""
    out = deepcopy(payload) if isinstance(payload, dict) else {}
    snapshots = []
    for row in out.get("snapshots") or []:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        item["list_price"] = None
        item["close_price"] = None
        item["previous_list_price"] = None
        snapshots.append(item)
    history = []
    for row in out.get("history") or []:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        item["price"] = None
        item["list_price"] = None
        item["close_price"] = None
        history.append(item)
    out["snapshots"] = snapshots
    out["history"] = history
    out["sold_locked"] = True
    out["access"] = "login_required"
    return out


# Price filters a signed-out viewer may not use on sold inventory: narrowing
# the range would reveal what a home sold for.
SOLD_PRICE_PARAMS = ("price_min", "price_max")


def has_sold_price_filter(params: Mapping[str, Any] | None) -> bool:
    return bool(params) and any(params.get(key) not in (None, "") for key in SOLD_PRICE_PARAMS)


def without_sold_price_filters(params):
    """A copy of a QueryDict without the price filters (the same one when it has none)."""
    if not has_sold_price_filter(params):
        return params
    out = params.copy()
    for key in SOLD_PRICE_PARAMS:
        out.pop(key, None)
    return out


# Sold-below / profitable rail rows: every figure that comes from a sale.
_REPEAT_SALE_REDACT_KEYS = (
    "close_price",
    "close_date",
    "previous_close_price",
    "previous_close_date",
    "loss_amount",
    "gain_amount",
)


def redact_repeat_sale_feed(payload: Mapping[str, Any] | None) -> dict:
    """Sold-below / profitable rails for anonymous viewers: the same cards
    (photo, address, beds, baths) with every price, date and gain or loss
    removed. Copies rows, so a cached feed is never changed."""
    out = dict(payload or {})
    rows = []
    for row in out.get("results") or []:
        if not isinstance(row, Mapping):
            continue
        item = dict(row)
        for key in _REPEAT_SALE_REDACT_KEYS:
            if key in item:
                item[key] = None
        item["sold_locked"] = True
        item["access"] = "login_required"
        rows.append(item)
    out["results"] = rows
    out["sold_locked"] = True
    out["sold_login_required"] = True
    out["access"] = "login_required"
    return out


# Recently-sold rows: the sale figures, and the summary tiles built from them.
_RECENT_SALE_REDACT_KEYS = (
    "close_price",
    "list_price",
    "original_list_price",
    "close_date",
    "days_on_market",
    "over_under_asking_pct",
    "sold_over_asking",
)


def redact_recent_sales_payload(payload: Mapping[str, Any] | None) -> dict:
    """Recently-sold page for anonymous viewers: the rows stay (address, type,
    beds, baths) with prices, dates and days on market removed; the price
    summary is dropped."""
    out = dict(payload or {})
    rows = []
    for row in out.get("results") or []:
        if not isinstance(row, Mapping):
            continue
        item = dict(row)
        for key in _RECENT_SALE_REDACT_KEYS:
            if key in item:
                item[key] = None
        item["sold_locked"] = True
        rows.append(item)
    out["results"] = rows
    out["summary"] = None
    out["sold_locked"] = True
    out["sold_login_required"] = True
    out["access"] = "login_required"
    return out


def locked_sold_feed_stub(*, feed: str = "sold") -> dict:
    """Empty locked payload for homepage sold rails / market trends."""
    return {
        "sold_locked": True,
        "sold_login_required": True,
        "access": "login_required",
        "feed": feed,
        "count": 0,
        "results": [],
    }


def locked_sold_query_payload(*, extra: Mapping[str, Any] | None = None) -> dict:
    """Empty filter/map payload when an anonymous user requests sold inventory."""
    payload = {
        "count": 0,
        "next": None,
        "previous": None,
        "results": [],
        "sold_locked": True,
        "sold_login_required": True,
        "access": "login_required",
        "fallback_applied": False,
        "fallback_stage": None,
        "suggested_locations": [],
    }
    if extra:
        payload.update(dict(extra))
    return payload


def redact_sold_comp_row(row: Mapping[str, Any] | None) -> dict:
    """Strip sold-comp prices used by valuation / comparables payloads."""
    out = dict(row or {})
    for key in (
        "price",
        "close_price",
        "list_price",
        "last_sold_price",
        "days_on_market",
        "event_date",
        "cumulative_days_on_market",
    ):
        if key in out:
            out[key] = None
    details = out.get("details")
    if isinstance(details, dict):
        cleaned = dict(details)
        for key in (
            "last_sold_price",
            "list_price",
            "days_on_market",
            "close_price",
            "previous_list_price",
        ):
            if key in cleaned:
                cleaned[key] = None
        out["details"] = cleaned
    out["sold_locked"] = True
    out["access"] = "login_required"
    return out
