"""Listing events (PropertySnapshot rows) and which feed decides a status.

Every writer that merges feed data into ``Property`` (DDF sync, AMPRE
sync/overlay/import, the DDF reconcile, the board-status pass) follows the
same three steps, because they all write with ``bulk_update`` / ``.update()``
/ ``save(update_fields=...)`` and no model signal would see those writes:

    before = tracked_state(prop)          # before touching the row
    ... apply the feed's values ...
    events.add(prop, before, source="ampre")
    events.save()                          # after the rows are written

``EventBuffer.save`` is idempotent: an event equal to the listing's latest
recorded event (same status, board status, price, sale price/date, type,
rent) is skipped, so a re-sync of unchanged data writes nothing.

Status precedence (``status_update_allowed``)
---------------------------------------------
The most recent event by the feed's own timestamp wins, with one rule on top:

1. TRREB listings (MLS numbers like ``W14214052``): AMPRE is TRREB's own
   feed and the source of truth for their status. DDF (CREA) only
   re-syndicates them and lags by hours to days, so a DDF "Active" record
   never moves a TRREB listing that is Closed / Sold / Leased / Terminated /
   Expired / Withdrawn back on the market. Only AMPRE does (a sale that fell
   through), and only with a record newer than the off-market status.
2. Every other change: an on-market record older than the row's current
   off-market status (``status_change_timestamp``, else its modification
   time) doesn't revert it. A record newer than that does.
3. "Expired" on a non-TRREB listing is our own guess (it left DDF), not a
   board status, so DDF still carrying the listing reactivates it.

When AMPRE reactivates a row whose sale fell through, the stale sale price
and date are cleared (``clear_reverted_sale``); both feeds otherwise never
blank a field, which is how a reactivated listing kept "Sold" data.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time as dt_time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from django.utils import timezone

logger = logging.getLogger(__name__)

TORONTO = ZoneInfo("America/Toronto")

# Fields whose change is a listing event.
EVENT_FIELDS = (
    "standard_status",
    "mls_status",
    "list_price",
    "close_price",
    "close_date",
    "txn_type",
    "lease_amount",
)
# Extra fields read to date and reconstruct events.
CONTEXT_FIELDS = (
    "listing_key",
    "listing_id",
    "status_change_timestamp",
    "price_change_timestamp",
    "modification_timestamp",
    "original_entry_timestamp",
    "original_list_price",
    "previous_list_price",
)
STATE_FIELDS = EVENT_FIELDS + CONTEXT_FIELDS

ON_MARKET = frozenset({"active", "active under contract", "pending", "coming soon"})
CLOSED = frozenset({"closed", "sold", "leased", "rented"})
OFF_MARKET = frozenset(
    {*CLOSED, "expired", "withdrawn", "cancelled", "canceled", "terminated", "suspended", "hold"}
)
# Internal statuses that are not listing events.
HIDDEN = frozenset({"duplicate", "delete", "deleted", "withheld"})
STATUS_FIELDS = (
    "standard_status",
    "status_change_timestamp",
    "mls_status",
)


def _norm_status(value) -> str:
    return (value or "").strip().lower()


def _get(obj, field):
    if isinstance(obj, dict):
        return obj.get(field)
    return getattr(obj, field, None)


def tracked_state(obj) -> dict[str, Any]:
    """The values an event compares and records, from a Property or a dict."""
    return {field: _get(obj, field) for field in STATE_FIELDS}


def _dec(value):
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _as_date(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _as_dt(value):
    if isinstance(value, datetime):
        return value if not timezone.is_naive(value) else timezone.make_aware(value, TORONTO)
    if isinstance(value, date):
        return noon_toronto(value)
    if isinstance(value, str) and value:
        from django.utils.dateparse import parse_datetime

        parsed = parse_datetime(value.replace("Z", "+00:00"))
        if parsed is not None:
            return parsed if not timezone.is_naive(parsed) else timezone.make_aware(parsed, TORONTO)
        day = _as_date(value)
        return noon_toronto(day) if day else None
    return None


def noon_toronto(day):
    """A board date pinned to noon Toronto, so it shows as that day everywhere."""
    day = _as_date(day)
    return datetime.combine(day, dt_time(12), tzinfo=TORONTO) if day else None


def _event_values(state: dict) -> tuple:
    """What makes two events the same (used to skip duplicates)."""
    return (
        _norm_status(state.get("standard_status")),
        _norm_status(state.get("mls_status")),
        _dec(state.get("list_price")),
        _dec(state.get("close_price")),
        _as_date(state.get("close_date")),
        _norm_status(state.get("txn_type")),
        _dec(state.get("lease_amount")),
    )


def _snapshot_values(snap) -> tuple:
    return _event_values({f: getattr(snap, f, None) for f in EVENT_FIELDS})


def changed_fields(before: dict | None, after: dict) -> list[str]:
    if before is None:
        return ["created"]
    a, b = _event_values(before), _event_values(after)
    return [field for field, old, new in zip(EVENT_FIELDS, a, b) if old != new]


def is_trreb(obj) -> bool:
    """TRREB MLS numbers (AMPRE's ListingKey) start with a letter."""
    from mls.services.listing_refresh import TRREB_MLS_NUMBER

    for field in ("listing_id", "listing_key"):
        value = str(_get(obj, field) or "").strip().upper()
        if value and TRREB_MLS_NUMBER.match(value):
            return True
    return False


def status_since(obj):
    """When the row's current status began, by the feeds' clocks."""
    return _as_dt(_get(obj, "status_change_timestamp")) or _as_dt(_get(obj, "modification_timestamp"))


def status_update_allowed(prop, incoming_status, incoming_ts, *, source: str) -> bool:
    """May a feed record with ``incoming_status`` (dated ``incoming_ts``)
    replace the row's current status? See the module docstring."""
    current = _norm_status(_get(prop, "standard_status"))
    new = _norm_status(incoming_status)
    if not new or new == current:
        return True
    if current not in OFF_MARKET or new in OFF_MARKET:
        return True  # moving off the market, or between off-market states
    # An on-market record would reactivate an off-market row.
    trreb = is_trreb(prop)
    if source == "ddf":
        if trreb:
            return False
        if current == "expired":
            return True  # our own "left DDF" guess; DDF still lists it
    elif current == "expired":
        # AMPRE is read live, so a listing that really expired comes back
        # Expired. Active here means our own "left DDF" guess was wrong.
        return True
    since = status_since(prop)
    incoming = _as_dt(incoming_ts)
    if since is None:
        return incoming is not None and current not in CLOSED
    return incoming is not None and incoming > since


def close_is_current(obj) -> bool:
    """Is the row's sale data newer than its on-market status?

    For an on-market row that carries a sale price/date: True when the sale
    came after the status began (the status is stale: it sold), False when
    the listing was back on the market after the sale (the sale fell through
    and the sale fields are stale)."""
    close_day = _as_date(_get(obj, "close_date"))
    if close_day is None:
        return False
    if close_day > timezone.localdate():
        return False  # a closing still ahead is not a past event
    since = _as_dt(_get(obj, "status_change_timestamp"))
    if since is None:
        since = _as_dt(_get(obj, "original_entry_timestamp"))
    if since is None:
        return True
    return close_day > since.astimezone(TORONTO).date()


def clear_reverted_sale(prop, incoming: dict) -> list[str]:
    """AMPRE says the listing is not sold (back on the market, or ended
    without a sale) and sends no sale: drop the old sale price/date an
    earlier record left on the row. Returns changes."""
    status = _norm_status(incoming.get("standard_status"))
    if not status or status in CLOSED:
        return []
    if incoming.get("close_price") not in (None, "") or incoming.get("close_date"):
        return []
    changed = []
    for field in ("close_price", "close_date"):
        if getattr(prop, field, None) is not None:
            setattr(prop, field, None)
            changed.append(field)
    return changed


def _event_time(before: dict | None, after: dict, changed: list[str], now):
    """The feed's time for this change: the sale date for a sale, else the
    status/price change timestamp the feed sent with it, else the record's
    modification time, else now."""
    status = _norm_status(after.get("standard_status"))
    if status in CLOSED and {"close_date", "close_price", "standard_status"} & set(changed):
        sold = _as_date(after.get("close_date"))
        if sold and sold <= timezone.localdate():
            return noon_toronto(sold)
    prev = before or {}
    if {"standard_status", "mls_status", "txn_type", "close_price", "close_date"} & set(changed):
        ts = _as_dt(after.get("status_change_timestamp"))
        if ts and ts != _as_dt(prev.get("status_change_timestamp")):
            return ts
    if {"list_price", "lease_amount"} & set(changed):
        ts = _as_dt(after.get("price_change_timestamp"))
        if ts and ts != _as_dt(prev.get("price_change_timestamp")):
            return ts
    mt = _as_dt(after.get("modification_timestamp"))
    if mt and mt != _as_dt(prev.get("modification_timestamp")):
        return mt
    return now


def _make_snapshot(key: str, state: dict, *, event_at, source: str, before: dict | None, changed):
    from mls.models import PropertySnapshot

    return PropertySnapshot(
        listing_key=key,
        list_price=_dec(state.get("list_price")),
        standard_status=(state.get("standard_status") or "").strip()[:80],
        mls_status=(state.get("mls_status") or "").strip()[:50],
        close_price=_dec(state.get("close_price")),
        close_date=_as_date(state.get("close_date")),
        txn_type=(state.get("txn_type") or "").strip()[:10],
        lease_amount=_dec(state.get("lease_amount")),
        previous_status=((before or {}).get("standard_status") or "").strip()[:80],
        previous_list_price=_dec((before or {}).get("list_price")),
        changed_fields=",".join(changed)[:200],
        source=source[:20],
        event_at=event_at,
        source_modification_timestamp=_as_dt(state.get("modification_timestamp")),
    )


def derived_events(state: dict, *, source: str = "backfill") -> list:
    """Events that can be read off one listing row, oldest first:
    listed (original price, entry time) -> last price change (when the feed
    dated it) -> the off-market outcome (sold / terminated / expired ...)."""
    key = (state.get("listing_key") or "").strip()
    status = _norm_status(state.get("standard_status"))
    if not key or status in HIDDEN:
        return []
    events = []
    entered = _as_dt(state.get("original_entry_timestamp"))
    current = _dec(state.get("list_price"))
    original = _dec(state.get("original_list_price"))
    previous = _dec(state.get("previous_list_price"))
    changed_at = _as_dt(state.get("price_change_timestamp"))
    dated_change = bool(
        changed_at and previous and current and previous != current
        and (entered is None or changed_at > entered)
    )
    listed_price = original or (previous if dated_change else None) or current
    base = {
        "listing_key": key,
        "txn_type": state.get("txn_type"),
        "lease_amount": state.get("lease_amount"),
        "modification_timestamp": state.get("modification_timestamp"),
    }
    listed_status = "Active"
    if entered:
        events.append(
            _make_snapshot(
                key,
                {**base, "standard_status": listed_status, "list_price": listed_price},
                event_at=entered, source=source, before=None, changed=["listed"],
            )
        )
    if dated_change and (not events or listed_price != current):
        events.append(
            _make_snapshot(
                key,
                {**base, "standard_status": listed_status, "list_price": current},
                event_at=changed_at, source=source,
                before={"standard_status": listed_status, "list_price": listed_price},
                changed=["list_price"],
            )
        )
    off = status in OFF_MARKET
    closed_on_active = status in ON_MARKET and close_is_current(state)
    if off or closed_on_active:
        final = dict(base, list_price=current)
        final["standard_status"] = state.get("standard_status") if off else "Closed"
        final["close_price"] = state.get("close_price")
        final["close_date"] = state.get("close_date")
        if status in CLOSED or closed_on_active:
            when = noon_toronto(state.get("close_date")) if _as_date(state.get("close_date")) and _as_date(state.get("close_date")) <= timezone.localdate() else None
            when = when or status_since(state)
        else:
            when = status_since(state)
        if when is None:
            when = entered
        if when is not None:
            events.append(
                _make_snapshot(
                    key, final, event_at=when, source=source,
                    before={"standard_status": listed_status, "list_price": current},
                    changed=["standard_status"],
                )
            )
    elif status in ON_MARKET and not events and state.get("modification_timestamp"):
        events.append(
            _make_snapshot(
                key, {**base, "standard_status": state.get("standard_status"), "list_price": current,
                      "mls_status": state.get("mls_status")},
                event_at=_as_dt(state.get("modification_timestamp")), source=source,
                before=None, changed=["listed"],
            )
        )
    return events


def snapshot_sort_key(snap):
    when = getattr(snap, "event_at", None) or getattr(snap, "source_modification_timestamp", None) or getattr(snap, "created_at", None)
    return (when or timezone.now(), getattr(snap, "id", None) or 0)


class EventBuffer:
    """Collects events during a sync batch and writes them in one go."""

    def __init__(self, source: str):
        self.source = source
        self._pending: list[tuple[str, dict | None, dict, list[str], str]] = []

    def add(self, prop, before: dict | None, *, source: str | None = None) -> bool:
        """Queue an event when ``prop`` changed a tracked field since ``before``
        (``None`` = a new listing). Returns True when one was queued."""
        after = tracked_state(prop)
        key = (after.get("listing_key") or "").strip()
        if not key:
            return False
        if _norm_status(after.get("standard_status")) in HIDDEN:
            return False
        changed = changed_fields(before, after)
        if not changed:
            return False
        self._pending.append((key, before, after, changed, source or self.source))
        return True

    def __len__(self):
        return len(self._pending)

    def save(self) -> int:
        """Write the queued events; returns how many rows were inserted."""
        if not self._pending:
            return 0
        try:
            return save_events(self._pending)
        except Exception as exc:  # history must never break a sync
            logger.warning("listing events not saved (%s): %s", self.source, exc)
            return 0
        finally:
            self._pending = []


def latest_snapshots(keys: Iterable[str]) -> dict[str, Any]:
    """listing_key -> its latest recorded event."""
    from mls.models import PropertySnapshot

    keys = sorted({k for k in keys if k})
    latest: dict[str, Any] = {}
    for start in range(0, len(keys), 1000):
        chunk = keys[start : start + 1000]
        for snap in PropertySnapshot.objects.filter(listing_key__in=chunk):
            have = latest.get(snap.listing_key)
            if have is None or snapshot_sort_key(snap) > snapshot_sort_key(have):
                latest[snap.listing_key] = snap
    return latest


def save_events(pending) -> int:
    from mls.models import PropertySnapshot

    now = timezone.now()
    latest = latest_snapshots(p[0] for p in pending)
    to_create = []
    backdate: list[int] = []
    for key, before, after, changed, source in pending:
        last = latest.get(key)
        values = _event_values(after)
        if last is not None and _snapshot_values(last) == values:
            continue  # already recorded (re-sync of the same data)
        if last is None and before is not None and _event_values(before) != values:
            # First event we see for this listing: record where it came from,
            # so its history shows "listed -> changed", not just the change.
            for base in derived_events(before, source="baseline"):
                if _snapshot_values(base) != values:
                    to_create.append((base, True))
        snap = _make_snapshot(
            key, after, event_at=_event_time(before, after, changed, now),
            source=source, before=before, changed=changed,
        )
        if before is None:
            # A new listing: its listing date (and sale, for a sold row
            # loaded for the first time), not the moment we saved it.
            derived = derived_events(after, source=source)
            if derived:
                for item in derived:
                    to_create.append((item, True))
                latest[key] = derived[-1]
                continue
        to_create.append((snap, False))
        latest[key] = snap
    if not to_create:
        return 0
    created = PropertySnapshot.objects.bulk_create([s for s, _ in to_create], batch_size=1000)
    # Reconstructed events are dated by when they happened, so newsletters
    # and watched-listing alerts (which read created_at) don't announce old
    # changes as new.
    for snap, (_, old) in zip(created, to_create):
        if old and snap.pk and snap.event_at and snap.event_at < now - timedelta(minutes=1):
            backdate.append(snap.pk)
    if backdate:
        backdate_created_at(backdate)
    return len(created)


def backdate_created_at(pks: list[int]) -> None:
    from django.db.models import F

    from mls.models import PropertySnapshot

    for start in range(0, len(pks), 1000):
        PropertySnapshot.objects.filter(pk__in=pks[start : start + 1000], event_at__isnull=False).update(
            created_at=F("event_at")
        )


def record_change(prop, before: dict | None, *, source: str) -> int:
    """One-row convenience for ``save()`` callers."""
    buffer = EventBuffer(source)
    buffer.add(prop, before)
    return buffer.save()
