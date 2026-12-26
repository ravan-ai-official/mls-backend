"""TRREB's own listing status ("New", "Price Change", "Sold Conditional").

RESO's StandardStatus says only "Active" or "Active Under Contract", and DDF,
where most active listings come from, sends nothing finer. AMPRE (PropTx)
carries the board's status as MlsStatus. This copies it onto every row for
the same MLS number: AMPRE rows (keyed by MLS number) and DDF rows (whose
listing_id is the MLS number), so the listing page shows what agents see on
the board.

Only listings the board still lists ("ContractStatus eq 'Available'") are
fetched; a listing that leaves the market is shown by its StandardStatus,
which the regular syncs keep, and the full pass clears its stale value.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db.models import Q
from django.utils import timezone

from mls.models import Property

logger = logging.getLogger(__name__)

# Rows whose status the site shows as on the market.
_ON_MARKET = ("active", "active under contract", "coming soon", "pending")
_PAGE = 1000
_UPDATE_CHUNK = 2000
# Rows one fetch may return; a window holding more is split in half.
WINDOW_MAX = 40_000
# Full pass: modification-time windows, newest first (days back).
FULL_WINDOWS_DAYS = (14, 45, 90, 180, 365, 730)
OLDEST = datetime(2000, 1, 1, tzinfo=dt_timezone.utc)


def _odata_time(moment) -> str:
    return moment.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fetch_window(lo, hi, max_rows: int) -> list[dict]:
    from mls.services.ampre_client import fetch_property_page

    expr = "ContractStatus eq 'Available'"
    if lo is not None:
        expr += f" and ModificationTimestamp gt {_odata_time(lo)}"
    if hi is not None:
        expr += f" and ModificationTimestamp le {_odata_time(hi)}"
    return fetch_property_page(
        expr,
        ["ListingKey", "MlsStatus"],
        orderby="ListingKey",
        top=_PAGE,
        max_rows=max_rows,
        timeout=60,
    )


def _fetch_split(lo, hi, depth: int = 0) -> list[dict]:
    """One time window; halved while it holds more rows than one fetch may
    return (the client stops at WINDOW_MAX), so nothing is cut off."""
    rows = _fetch_window(lo, hi, WINDOW_MAX)
    if len(rows) < WINDOW_MAX or depth >= 8:
        return rows
    mid = lo + (hi - lo) / 2
    return _fetch_split(lo, mid, depth + 1) + _fetch_split(mid, hi, depth + 1)


def fetch_board_statuses(since=None) -> dict[str, str]:
    """MLS number -> MlsStatus for every listing the board lists, or for those
    changed since ``since``. AMPRE lists over 100,000 Ontario listings, more
    than one paged fetch returns, so a full read goes window by window."""
    now = timezone.now()
    if since is not None:
        rows = _fetch_split(since, now)
    else:
        edges = [now - timedelta(days=days) for days in FULL_WINDOWS_DAYS]
        rows = _fetch_split(edges[0], now)
        for newer, older in zip(edges, edges[1:]):
            rows += _fetch_split(older, newer)
        rows += _fetch_split(OLDEST, edges[-1])
    out: dict[str, str] = {}
    for row in rows:
        key = str(row.get("ListingKey") or "").strip().upper()
        status = str(row.get("MlsStatus") or "").strip()[:50]
        if key and status:
            out[key] = status
    return out


def _on_market_q() -> Q:
    q = Q()
    for word in _ON_MARKET:
        q |= Q(standard_status__iexact=word)
    return q


def apply_board_statuses(statuses: dict[str, str], *, clear_missing: bool = False) -> dict:
    """Write ``statuses`` (MLS number -> MlsStatus) onto matching on-market rows.

    With ``clear_missing``, on-market rows that have a value but whose MLS
    number the board no longer lists are cleared (a full pass only: an
    incremental fetch sees just the recent changes)."""
    by_status: dict[str, list[int]] = defaultdict(list)
    previous: dict[int, str | None] = {}
    stale: list[int] = []
    rows = (
        Property.objects.filter(_on_market_q())
        .values_list("pk", "listing_key", "listing_id", "mls_status")
        .iterator(chunk_size=5000)
    )
    for pk, listing_key, listing_id, current in rows:
        found = None
        for candidate in (listing_id, listing_key):
            key = str(candidate or "").strip().upper()
            if key and key in statuses:
                found = statuses[key]
                break
        if found is None:
            if clear_missing and current:
                stale.append(pk)
            continue
        if found != current:
            by_status[found].append(pk)
            previous[pk] = current

    updated = 0
    for status, pks in by_status.items():
        for start in range(0, len(pks), _UPDATE_CHUNK):
            chunk = pks[start : start + _UPDATE_CHUNK]
            updated += Property.objects.filter(pk__in=chunk).update(mls_status=status)
            _record_board_events(chunk, previous)
    cleared = 0
    for start in range(0, len(stale), _UPDATE_CHUNK):
        cleared += Property.objects.filter(pk__in=stale[start : start + _UPDATE_CHUNK]).update(mls_status=None)
    return {"fetched": len(statuses), "updated": updated, "cleared": cleared}


def _record_board_events(pks: list[int], previous: dict[int, str | None]) -> None:
    """A new board status ("Sold Conditional", "Deal Fell Through", ...) is a
    listing event. ``.update()`` skips model hooks, so record it here."""
    from mls.services.listing_events import STATE_FIELDS, EventBuffer

    events = EventBuffer("board")
    for row in Property.objects.filter(pk__in=pks).values("pk", *STATE_FIELDS):
        before = dict(row)
        before["mls_status"] = previous.get(row["pk"])
        events.add(row, before)
    events.save()


def sync_board_statuses(*, full: bool = False, since_hours: int = 3) -> dict:
    """Fetch TRREB statuses from AMPRE and save them. ``full`` re-reads every
    listed MLS number and clears stale values; otherwise only recent changes."""
    since = None if full else timezone.now() - timedelta(hours=since_hours)
    statuses = fetch_board_statuses(since=since)
    result = apply_board_statuses(statuses, clear_missing=full)
    logger.info("board statuses synced (full=%s): %s", full, result)
    return {"full": full, **result}
