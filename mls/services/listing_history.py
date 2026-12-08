"""Build Buy/Sell History intervals from PropertySnapshot points.

Raw snapshots fire on sync noise; the UI needs coalesced listing periods:
Date Start / Date End / Price / Event / Listing ID.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from django.utils import timezone
from django.utils.dateparse import parse_datetime


_STATUS_EVENT = {
    "active": "For Sale",
    "pending": "Pending",
    # AMPRE's StandardStatus for TRREB's "Sold Conditional" (MlsStatus).
    "active under contract": "Sold Conditional",
    "closed": "Sold",
    "sold": "Sold",
    "expired": "Expired",
    "withdrawn": "Withdrawn",
    # AMPRE's StandardStatus "Cancelled" is TRREB's "Terminated" (MlsStatus),
    # the word HouseSigma and the board use.
    "canceled": "Terminated",
    "cancelled": "Terminated",
    "terminated": "Terminated",
}


def event_label(standard_status: str | None) -> str:
    key = (standard_status or "").strip().lower()
    return _STATUS_EVENT.get(key) or ((standard_status or "").strip() or "Unknown")


def _price_key(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return str(Decimal(str(value)))
    except Exception:
        return str(value)


def _ts(value: Any):
    return value


def coalesce_snapshots(
    snapshots: list[Any],
    *,
    listing_id: str | None = None,
    listing_key: str | None = None,
) -> list[dict[str, Any]]:
    """
    Collapse consecutive same price+status snapshots into listing periods.

    ``snapshots`` should be oldest-first. Each item needs list_price,
    standard_status, and preferably source_modification_timestamp (else created_at).
    """
    periods: list[dict[str, Any]] = []
    for snap in snapshots:
        price = getattr(snap, "list_price", None)
        if isinstance(snap, dict):
            price = snap.get("list_price")
            status = (snap.get("standard_status") or "").strip()
            start = snap.get("source_modification_timestamp") or snap.get("created_at")
        else:
            status = (getattr(snap, "standard_status", None) or "").strip()
            start = getattr(snap, "source_modification_timestamp", None) or getattr(
                snap, "created_at", None
            )

        if periods:
            last = periods[-1]
            if last["_price_key"] == _price_key(price) and last["_status"] == status:
                # Same listing period — keep earliest start, ignore MT-only noise.
                continue

        periods.append(
            {
                "_price_key": _price_key(price),
                "_status": status,
                "date_start": _ts(start),
                "date_end": None,
                "price": float(price) if price is not None else None,
                "event": event_label(status),
                "standard_status": status or None,
                "listing_id": listing_id,
                "listing_key": listing_key,
            }
        )

    for i, period in enumerate(periods):
        if i + 1 < len(periods):
            period["date_end"] = periods[i + 1]["date_start"]
        # else leave open (still listed) or unknown end

    # Newest first for the property-detail table.
    out: list[dict[str, Any]] = []
    for period in reversed(periods):
        out.append(
            {
                "date_start": period["date_start"],
                "date_end": period["date_end"],
                "price": period["price"],
                "event": period["event"],
                "standard_status": period["standard_status"],
                "listing_id": period["listing_id"],
                "listing_key": period["listing_key"],
            }
        )
    return out


SOLD_EVENTS = {"Sold", "Leased"}
# Earlier listings of the same home shown in Buy/Sell History.
ADDRESS_HISTORY_LIMIT = 30
ADDRESS_HISTORY_CACHE_TTL = 60 * 60
# Earlier TRREB listings of the same home, looked up in AMPRE by address. Our
# own copy only has them for the cities the AMPRE sync covers, and only from
# when we started syncing.
AMPRE_ADDRESS_CACHE_TTL = 6 * 60 * 60
AMPRE_ADDRESS_FAIL_TTL = 10 * 60
AMPRE_ADDRESS_TIMEOUT = 8
AMPRE_ADDRESS_MAX_ROWS = 50
_AMPRE_ADDRESS_SELECT = (
    "StreetNumber", "StreetName", "UnitNumber", "UnparsedAddress", "PostalCode",
    "ListingContractDate",
)

_ADDRESS_FIELDS = (
    "id",
    "listing_key",
    "listing_id",
    "standard_status",
    "unparsed_address",
    "street_number",
    "street_name",
    "unit_number",
    "postal_code",
    "list_price",
    "close_price",
    "close_date",
    "lease_amount",
    "total_actual_rent",
    "original_entry_timestamp",
    "status_change_timestamp",
    "modification_timestamp",
    "txn_type",
)


def _is_rental(row: dict[str, Any] | None) -> bool:
    from mls.services.cross_listings import _is_rent

    return bool(row) and (_is_rent(row) or (row.get("txn_type") or "").lower() == "rent")


def _past_listing_event(row: dict[str, Any]) -> dict[str, Any] | None:
    """One Buy/Sell History row for an earlier listing of the same home."""
    from mls.services.cross_listings import DUPLICATE_STATUS

    status = (row.get("standard_status") or "").strip()
    if not status or status == DUPLICATE_STATUS or status.lower() in {"delete", "deleted"}:
        return None  # a copy we hid, or an entry the board deleted
    rent = _is_rental(row)
    closed = status.lower() in {"sold", "closed", "leased", "rented"} or row.get("close_date")
    if closed:
        event = "Leased" if rent else "Sold"
        price = row.get("close_price") or row.get("list_price")
        end = row.get("close_date")
        if end and _as_dt(end) and _as_dt(end) > timezone.now():
            end = row.get("status_change_timestamp") or row.get("modification_timestamp")
    else:
        event = event_label(status)
        if rent and event == "For Sale":
            event = "For Lease"
        price = (row.get("lease_amount") or row.get("total_actual_rent")) if rent else row.get("list_price")
        end = None if status.lower() == "active" else (
            row.get("status_change_timestamp") or row.get("modification_timestamp")
        )
    start = row.get("original_entry_timestamp") or row.get("modification_timestamp")
    if not start and not end:
        return None
    return {
        "date_start": start,
        "date_end": end,
        "price": float(price) if price is not None else None,
        "event": event,
        "standard_status": status,
        "listing_id": (row.get("listing_id") or "").strip() or None,
        "listing_key": row.get("listing_key"),
        "_list_price": float(row["list_price"]) if row.get("list_price") is not None else None,
        "_rent": rent,
    }


def address_history(prop_row: dict[str, Any]) -> list[dict[str, Any]]:
    """Earlier listings of the same home (same street number, street, unit and
    postal area), e.g. its previous sales under older MLS numbers, like the
    history HouseSigma shows. Newest first."""
    from django.core.cache import cache

    from mls.models import Property
    from mls.services.cross_listings import _area, address_of

    addr = address_of(prop_row)
    area = _area(prop_row)
    if not addr or not addr.number or not addr.street or not area:
        return []

    cache_key = f"address-history:v1:{area}:{addr.number}:{addr.street}:{addr.unit}"
    cached = cache.get(cache_key)
    if cached is None:
        # Narrow in SQL (postal area + street word), then match exactly in Python.
        street_word = addr.street.split()[0]
        candidates = (
            Property.objects.filter(
                postal_code__startswith=area,
                unparsed_address__icontains=street_word,
            )
            .values(*_ADDRESS_FIELDS)[:500]
        )
        cached = []
        for row in candidates:
            other = address_of(row)
            if (
                other
                and other.number == addr.number
                and other.street == addr.street
                and other.unit == addr.unit
            ):
                cached.append(row)
        cache.set(cache_key, cached, ADDRESS_HISTORY_CACHE_TTL)

    # Add AMPRE's listings at this address that we don't have ourselves.
    known = {
        str(v).strip().upper()
        for row in cached
        for v in (row.get("listing_key"), row.get("listing_id"))
        if v
    }
    cached = cached + [
        row
        for row in ampre_address_rows(addr, area)
        if str(row.get("listing_key") or "").strip().upper() not in known
    ]

    own = {
        str(v).strip().upper()
        for v in (prop_row.get("listing_key"), prop_row.get("listing_id"))
        if v
    }
    events = []
    for row in cached:
        ids = {str(row.get(f) or "").strip().upper() for f in ("listing_key", "listing_id")}
        if own & ids:
            continue  # this listing's own history comes from its snapshots
        event = _past_listing_event(row)
        if event:
            events.append(event)
    events.sort(key=lambda e: str(e["date_start"] or e["date_end"] or ""), reverse=True)
    return events[:ADDRESS_HISTORY_LIMIT]


def ampre_address_rows(addr, area: str) -> list[dict[str, Any]]:
    """Every AMPRE listing at this address (same street number, street, unit
    and postal area), mapped to our field names. Cached; [] when AMPRE fails."""
    from django.core.cache import cache

    from mls.services.cross_listings import address_of

    if not addr or not addr.number or not addr.street or not area:
        return []
    cache_key = f"address-history-ampre:v2:{area}:{addr.number}:{addr.street}:{addr.unit}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    from mls.services.ampre_client import fetch_property_page
    from mls.services.listing_classify import RENT
    from mls.services.listing_refresh import SELECT_FIELDS_CORE, map_ampre_row

    def quote(value: str) -> str:
        return value.replace("'", "''")

    clause = (
        f"StreetNumber eq '{quote(addr.number)}' "
        f"and startswith(PostalCode,'{quote(area)}')"
    )
    try:
        rows = fetch_property_page(
            filter_expression=clause,
            select_fields=list(dict.fromkeys([*SELECT_FIELDS_CORE, *_AMPRE_ADDRESS_SELECT])),
            top=AMPRE_ADDRESS_MAX_ROWS,
            max_rows=AMPRE_ADDRESS_MAX_ROWS,
            timeout=AMPRE_ADDRESS_TIMEOUT,
        )
    except Exception:
        cache.set(cache_key, [], AMPRE_ADDRESS_FAIL_TTL)
        return []

    found = []
    for raw in rows or []:
        row = map_ampre_row(raw)
        row["listing_key"] = raw.get("ListingKey") or row.get("listing_id")
        if row.get("txn_type") == RENT:
            row["lease_amount"] = row.get("list_price")  # AMPRE's monthly rent
        row["listing_contract_date"] = _noon_toronto(raw.get("ListingContractDate"))
        other = address_of(row)
        if (
            other
            and other.number == addr.number
            and other.street == addr.street
            and other.unit == addr.unit
        ):
            found.append({field: row.get(field) for field in (*_ADDRESS_FIELDS, "listing_contract_date")})
    cache.set(cache_key, found, AMPRE_ADDRESS_CACHE_TTL)
    return found


ON_MARKET_EVENTS = {"For Sale", "For Lease", "Pending", "Sold Conditional"}


def order_own_rows(rows: list[dict[str, Any]], *, rental: bool, prop_row: dict[str, Any] | None) -> None:
    """This listing's periods, newest first, made consistent:
    - a rental's active periods read "For Lease", not "For Sale";
    - the final status (Sold, Leased, Terminated, ...) is the last period: it
      starts no earlier than the periods before it, which end where it starts;
    - a listing that has left the market has an end date."""
    if not rows:
        return
    if rental:
        for row in rows:
            if row.get("event") == "For Sale":
                row["event"] = "For Lease"
    final = rows[0]
    earlier = rows[1:]
    if final.get("event") not in ON_MARKET_EVENTS and earlier:
        latest = max((_as_dt(r.get("date_start")) for r in earlier if _as_dt(r.get("date_start"))), default=None)
        start = _as_dt(final.get("date_start"))
        if latest and (start is None or start < latest):
            final["date_start"] = latest
        for row in earlier:
            if row.get("date_end") is None:
                row["date_end"] = final["date_start"]
    if final.get("event") not in ON_MARKET_EVENTS and final.get("date_end") is None:
        final["date_end"] = (prop_row or {}).get("status_change_timestamp") or final.get("date_start")


def no_future_dates(rows: list[dict[str, Any]]) -> None:
    """A date after today is a closing or lease start, not when the listing
    ended (or a typo in the feed). Never show one: leave it blank."""
    now = timezone.now()
    for row in rows:
        start = _as_dt(row.get("date_start"))
        if start and start > now:
            row["date_start"] = None
            start = None
        end = _as_dt(row.get("date_end"))
        if end and end > now:
            row["date_end"] = None


def _noon_toronto(value: Any):
    """A board date ('2026-12-07') pinned to noon Toronto, so it shows as that day."""
    from datetime import time
    from zoneinfo import ZoneInfo

    from django.utils.dateparse import parse_date

    day = parse_date(str(value)[:10]) if value else None
    return datetime.combine(day, time(12), tzinfo=ZoneInfo("America/Toronto")) if day else None


def contract_dates(prop_row: dict[str, Any] | None) -> dict[str, Any]:
    """MLS number -> the day its listing contract began (AMPRE
    ListingContractDate), for the TRREB listings at this home's address. This
    is the start date the board and HouseSigma show; OriginalEntryTimestamp is
    when the agent typed it in, often the next day."""
    from mls.services.cross_listings import _area, address_of

    if not prop_row:
        return {}
    try:
        rows = ampre_address_rows(address_of(prop_row), _area(prop_row))
    except Exception:
        return {}
    return {
        str(row.get("listing_key") or "").strip().upper(): row["listing_contract_date"]
        for row in rows
        if row.get("listing_contract_date")
    }


def start_at_contract_date(rows: list[dict[str, Any]], contracts: dict[str, Any]) -> None:
    """Each listing's first period starts on its contract date, when AMPRE has one."""
    first: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = str(row.get("listing_id") or "").strip().upper()
        start = _as_dt(row.get("date_start"))
        if key in contracts and start and (
            key not in first or start <= _as_dt(first[key]["date_start"])
        ):
            first[key] = row
    for key, row in first.items():
        # Earlier only: the contract date is pinned to noon, and a listing
        # entered that morning already started.
        if contracts[key] < _as_dt(row["date_start"]):
            row["date_start"] = contracts[key]


def _as_dt(value: Any):
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return _noon_toronto(value.isoformat())
    if isinstance(value, str) and value:
        return parse_datetime(value.replace("Z", "+00:00"))
    return None


def _from_ddf_only_board(row: dict[str, Any]) -> bool:
    """TRREB MLS numbers start with a letter and get real statuses from AMPRE.
    Numeric ones come from boards only on DDF, where "Expired" is our inference."""
    mls = (row.get("listing_id") or row.get("listing_key") or "").strip()
    return bool(mls) and not mls[0].isalpha()


def end_at_relist(rows: list[dict[str, Any]]) -> None:
    """A home relisted under a new MLS number: the earlier listing ended when
    the new one started (it was terminated and relisted), not when we noticed
    it was gone. Only for DDF-only boards, whose end dates are our estimate."""
    starts = sorted(
        (start, row.get("listing_id"))
        for row in rows
        if (start := _as_dt(row.get("date_start")))
    )
    for row in rows:
        if row.get("source") != "address" or not _from_ddf_only_board(row):
            continue
        if (row.get("standard_status") or "").strip().lower() != "expired":
            continue
        start, end = _as_dt(row.get("date_start")), _as_dt(row.get("date_end"))
        if not start:
            continue
        relisted = next(
            (s for s, mls in starts if s > start and mls != row.get("listing_id")),
            None,
        )
        if relisted and (end is None or relisted < end):
            row["date_end"] = relisted
            row["event"] = "Terminated"


# Two boards' copies of one listing start within this many days of each other
# and ask within this share of the same price.
TWIN_START_DAYS = 10
TWIN_PRICE_SHARE = 0.05


def _family(listing_id: Any) -> str:
    mls = str(listing_id or "").strip()
    return "trreb" if mls[:1].isalpha() else "other"


def _same_listing(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """One home listed on TRREB and on another board at the same time (each
    board gives it its own MLS number): same sale/lease, start within
    TWIN_START_DAYS, asking price within TWIN_PRICE_SHARE."""
    if _family(a.get("listing_id")) == _family(b.get("listing_id")):
        return False
    if bool(a.get("_rent")) != bool(b.get("_rent")):
        return False
    sa, sb = _as_dt(a.get("date_start")), _as_dt(b.get("date_start"))
    if not sa or not sb or abs(sa - sb).days > TWIN_START_DAYS:
        return False
    pa, pb = a.get("_list_price"), b.get("_list_price")
    if pa and pb:
        return abs(pa - pb) <= TWIN_PRICE_SHARE * max(pa, pb)
    return abs(sa - sb).days <= 3


def merge_board_twins(own: list[dict[str, Any]], past: list[dict[str, Any]], prop_row: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Show a home listed on two boards at once as one listing, as HouseSigma
    does. For a listing from another board (only on DDF, where "Expired" is our
    guess), its TRREB copy's outcome is the real one: a TRREB sale is this
    listing's sale. Returns the address rows that remain."""
    if not own or not prop_row:
        return past
    own_first = min(own, key=lambda r: str(r.get("date_start") or ""))
    me = {
        "listing_id": prop_row.get("listing_id"),
        "date_start": own_first.get("date_start"),
        "_list_price": float(prop_row["list_price"]) if prop_row.get("list_price") is not None else own_first.get("price"),
        "_rent": _is_rental(prop_row),
    }
    remaining = []
    for row in past:
        if not _same_listing(me, row):
            remaining.append(row)
            continue
        if _family(me["listing_id"]) == "other" and row.get("event") not in ON_MARKET_EVENTS:
            final = own[0]
            outcome = {
                **row,
                "listing_id": prop_row.get("listing_id"),
                "listing_key": prop_row.get("listing_key"),
                "source": "this_listing",
            }
            if final.get("event") in ON_MARKET_EVENTS:
                own.insert(0, outcome)
            else:
                own[0] = {**outcome, "date_start": final.get("date_start")}
            order_own_rows(own, rental=me["_rent"], prop_row=None)
    # Two earlier listings that are copies of each other: keep the TRREB one.
    kept = []
    for row in remaining:
        if _family(row.get("listing_id")) == "other" and any(
            _same_listing(row, other) for other in remaining if other is not row
        ):
            continue
        kept.append(row)
    return kept


def build_listing_history(listing_key: str, *, limit: int = 100) -> dict[str, Any]:
    from mls.models import Property, PropertySnapshot

    key = (listing_key or "").strip()
    prop_row = (
        Property.objects.filter(listing_key=key).values(*_ADDRESS_FIELDS).first()
        if key
        else None
    )
    mls_id = ((prop_row or {}).get("listing_id") or "").strip() or None

    qs = list(
        PropertySnapshot.objects.filter(listing_key=key)
        .order_by("created_at", "id")[:limit]
    )
    history = coalesce_snapshots(
        qs,
        listing_id=mls_id,
        listing_key=key or None,
    )
    # The first period starts when the listing went on the market, not when
    # our first snapshot of it was taken.
    entered = _as_dt((prop_row or {}).get("original_entry_timestamp"))
    first = _as_dt(history[-1]["date_start"]) if history else None
    if entered and first and entered < first:
        history[-1]["date_start"] = entered
    # Sold rows loaded from AMPRE (and other rows the sync never changed)
    # have no snapshots. Use the listing itself, so a sold home still shows
    # its sale, and add the sale when the snapshots stop before it.
    # The listing's current status ends its history even when no snapshot
    # recorded the change (sold rows loaded from AMPRE, a listing the nightly
    # check retired, ...).
    own_event = _past_listing_event(prop_row) if prop_row else None
    if own_event:
        own_event.pop("_list_price", None)
        own_event.pop("_rent", None)
    if own_event and (
        not history
        or (
            own_event["event"] not in ON_MARKET_EVENTS
            and history[0]["event"] != own_event["event"]
            and not (
                own_event["event"] in SOLD_EVENTS
                and any(row["event"] in SOLD_EVENTS for row in history)
            )
        )
    ):
        history.insert(0, own_event)
    rental = _is_rental(prop_row)
    order_own_rows(history, rental=rental, prop_row=prop_row)
    if rental:
        rent = (prop_row or {}).get("lease_amount") or (prop_row or {}).get("total_actual_rent")
        for row in history:
            if row.get("price") is None and rent is not None:
                row["price"] = float(rent)
    for row in history:
        row["source"] = "this_listing"

    past = []
    if prop_row:
        try:
            past = address_history(prop_row)
        except Exception:
            past = []
    for row in past:
        row["source"] = "address"

    past = merge_board_twins(history, past, prop_row)
    combined = history + past
    start_at_contract_date(combined, contract_dates(prop_row))
    end_at_relist(combined)
    no_future_dates(combined)
    for row in combined:
        row.pop("_list_price", None)
        row.pop("_rent", None)
    combined.sort(key=lambda e: str(e["date_start"] or e["date_end"] or ""), reverse=True)
    return {
        "listing_key": key,
        "listing_id": mls_id,
        "history": combined,
    }
