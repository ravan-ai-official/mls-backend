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

The same read also keeps the catalogue level with the board
(``reconcile_with_board``): sale/lease comes from TRREB's TransactionType, a
price that differs is refreshed, and a live listing we do not have (DDF does
not carry them all) is imported.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from io import StringIO
from typing import NamedTuple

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
        [
            "ListingKey",
            "MlsStatus",
            "StandardStatus",
            "TransactionType",
            "ListPrice",
            "PropertySubType",
            "InternetAddressDisplayYN",
            "InternetEntireListingDisplayYN",
        ],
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


class BoardListing(NamedTuple):
    status: str  # MlsStatus
    txn: str | None  # "sale" / "rent"
    price: Decimal | None
    importable: bool  # may be shown on the site when we lack it
    hide_address: bool = False
    hide_listing: bool = False
    subtype: str = ""  # PropertySubType, as the board writes it


def _board_listing(row: dict) -> BoardListing:
    from mls.services.listing_classify import transaction_from_ampre
    from mls.services.listing_refresh import internet_display_allowed
    from mls.services.sync_filters import EXCLUDED_PROPERTY_SUBTYPES

    try:
        price = Decimal(str(row.get("ListPrice"))).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        price = None
    return BoardListing(
        status=str(row.get("MlsStatus") or "").strip()[:50],
        txn=transaction_from_ampre(row.get("TransactionType")),
        price=price if price and price > 0 else None,
        importable=(
            str(row.get("StandardStatus") or "").strip().lower() == "active"
            and str(row.get("PropertySubType") or "").strip().lower() not in EXCLUDED_PROPERTY_SUBTYPES
            and internet_display_allowed(row)
        ),
        hide_address=row.get("InternetAddressDisplayYN") is False,
        hide_listing=row.get("InternetEntireListingDisplayYN") is False,
        subtype=str(row.get("PropertySubType") or "").strip()[:100],
    )


def fetch_board_listings(since=None) -> dict[str, BoardListing]:
    """MLS number -> BoardListing for every listing the board lists, or for those
    changed since ``since``. AMPRE lists over 100,000 Ontario listings, more
    than one paged fetch returns, so a full read goes window by window."""
    now = timezone.now()
    if since is not None:
        windows = [(since, now)]
    else:
        edges = [now, *(now - timedelta(days=days) for days in FULL_WINDOWS_DAYS), OLDEST]
        windows = [(older, newer) for newer, older in zip(edges, edges[1:])]
    out: dict[str, BoardListing] = {}
    for older, newer in windows:
        # Window by window: the raw rows of all of them are too much for the
        # small worker to hold at once.
        for row in _fetch_split(older, newer):
            key = str(row.get("ListingKey") or "").strip().upper()
            if key:
                out[key] = _board_listing(row)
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


_KEY_CHUNK = 1000
_RECLASSIFY_CHUNK = 500
_IMPORT_CHUNK = 40  # MLS numbers per AMPRE request
_IMPORT_BATCH = 200  # rows held in memory at once (the worker is small)
# Most listings one scheduled run fetches in full; the rest wait for the next.
IMPORT_LIMIT = 5000


def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def reconcile_with_board(board: dict[str, BoardListing], *, limit: int | None = IMPORT_LIMIT, dry_run: bool = False) -> dict:
    """Make our rows agree with what the board lists right now.

    * sale/lease follows TransactionType;
    * a rental shows the board's rent;
    * a live listing we lack, hold as off-market, or hold at another price is
      fetched in full and written through the AMPRE sync's own rules.
    """
    from mls.services.listing_events import HIDDEN

    tag: dict[str, list[int]] = defaultdict(list)  # right already, only note the source
    fix: dict[int, BoardListing] = {}
    missing: list[str] = []
    refresh: list[str] = []
    mislabelled = 0

    for keys in _chunks(list(board), _KEY_CHUNK):
        found: dict[str, list[tuple]] = defaultdict(list)
        for row in Property.objects.filter(Q(listing_id__in=keys) | Q(listing_key__in=keys)).values_list(
            "pk", "listing_id", "listing_key", "standard_status", "is_manual",
            "txn_type", "board_txn_type", "list_price", "lease_amount", "total_actual_rent",
        ):
            for key in {row[1], row[2]}:
                if key in board:
                    found[key].append(row)
        for key in keys:
            entry, rows = board[key], found.get(key)
            if not rows:
                if entry.importable:
                    missing.append(key)
                continue
            states = {(row[3] or "").strip().lower() for row in rows}
            if any(row[4] for row in rows) or states & HIDDEN:
                continue  # edited by hand, or merged into another listing
            live = [row for row in rows if (row[3] or "").strip().lower() in _ON_MARKET]
            if not live:
                if entry.importable:
                    refresh.append(key)
                continue
            for pk, _id, _key, _status, _manual, txn, board_txn, price, lease, rent in live:
                if entry.txn and txn != entry.txn:
                    mislabelled += 1
                    fix[pk] = entry
                elif entry.txn and board_txn != entry.txn:
                    tag[entry.txn].append(pk)
                shown = (lease or rent or price) if entry.txn == "rent" else price
                if entry.price is None or shown == entry.price:
                    continue
                if entry.txn == "rent" and price == entry.price:
                    fix[pk] = entry
                elif key not in refresh[-1:]:
                    refresh.append(key)

    wanted = missing + refresh
    if limit is not None:
        wanted = wanted[:limit]
    result = {
        "mislabelled": mislabelled,
        "corrected": len(fix),
        "missing": len(missing),
        "outdated": len(refresh),
        "examples": {"missing": missing[:5], "outdated": refresh[:5]},
    }
    if dry_run:
        return result
    for txn, pks in tag.items():
        for chunk in _chunks(pks, _UPDATE_CHUNK):
            Property.objects.filter(pk__in=chunk).update(board_txn_type=txn)
    _correct_rows(fix)
    result["fetched_in_full"], result["created"], result["refreshed"] = _fetch_and_save(wanted)
    return result


def _correct_rows(fix: dict[int, BoardListing]) -> None:
    from django.db.models import F
    from django.db.models.functions import Coalesce

    from mls.management.commands.classify_listings import READ_FIELDS, WRITE_FIELDS
    from mls.models import PropertySnapshot
    from mls.services.listing_classify import classify_property, sync_board_rent

    for pks in _chunks(list(fix), _RECLASSIFY_CHUNK):
        props = list(Property.objects.filter(pk__in=pks).only("listing_key", *READ_FIELDS))
        by_txn: dict[str, list[str]] = defaultdict(list)
        for prop in props:
            entry = fix[prop.pk]
            prop.board_txn_type = entry.txn or prop.board_txn_type
            before = prop.txn_type
            classify_property(prop)
            sync_board_rent(prop, entry.price)
            if prop.txn_type != before:
                by_txn[prop.txn_type].append(prop.listing_key)
        Property.objects.bulk_update(props, [*WRITE_FIELDS, "board_txn_type"], batch_size=_RECLASSIFY_CHUNK)
        # An MLS number is one or the other for life, so its recorded history
        # was mislabelled too. This is a correction, not a listing event.
        for txn, keys in by_txn.items():
            values = {"txn_type": txn}
            if txn == "rent":
                values["lease_amount"] = Coalesce(F("lease_amount"), F("list_price"))
            PropertySnapshot.objects.filter(listing_key__in=keys).update(**values)


def _apply_board_types(board: dict[str, BoardListing]) -> int:
    """TRREB's own property type on every row it lists, DDF rows included."""
    updated = 0
    for keys in _chunks(list(board), _KEY_CHUNK):
        by_type: dict[str, list[int]] = defaultdict(list)
        for pk, mls, current in Property.objects.filter(listing_id__in=keys).values_list(
            "pk", "listing_id", "board_property_type"
        ):
            subtype = board[mls].subtype
            if subtype and subtype != current:
                by_type[subtype].append(pk)
        for subtype, pks in by_type.items():
            for chunk in _chunks(pks, _UPDATE_CHUNK):
                updated += Property.objects.filter(pk__in=chunk).update(board_property_type=subtype)
    return updated


def _fetch_and_save(keys: list[str]) -> tuple[int, int, int]:
    """Full AMPRE records for ``keys``, saved by the AMPRE sync's upsert."""
    from mls.management.commands.sync_ampre_closed import SELECT_FIELDS, Command
    from mls.services.ampre_client import AmpreClientError, fetch_property_page

    writer = Command(stdout=StringIO(), stderr=StringIO())
    fetched = created = updated = 0
    for batch in _chunks(keys, _IMPORT_BATCH):
        rows: list[dict] = []
        for chunk in _chunks(batch, _IMPORT_CHUNK):
            try:
                rows += fetch_property_page(
                    " or ".join(f"ListingKey eq '{key}'" for key in chunk),
                    SELECT_FIELDS,
                    top=len(chunk),
                    max_rows=len(chunk),
                    timeout=60,
                    raw=True,
                )
            except AmpreClientError as exc:
                logger.warning("board import chunk failed, retried next run: %s", exc)
        if rows:
            c, u, _skipped, _media = writer._bulk_upsert_rows(rows, skip_media=False)
            fetched, created, updated = fetched + len(rows), created + c, updated + u
    return fetched, created, updated


def sync_board_statuses(
    *, full: bool = False, since_hours: int = 3, limit: int | None = IMPORT_LIMIT, dry_run: bool = False
) -> dict:
    """Fetch what TRREB lists from AMPRE and bring our rows level with it.
    ``full`` re-reads every listed MLS number and clears stale statuses;
    otherwise only recent changes."""
    since = None if full else timezone.now() - timedelta(hours=since_hours)
    board = fetch_board_listings(since=since)
    if dry_run:
        return {"full": full, "dry_run": True, "fetched": len(board), **reconcile_with_board(board, dry_run=True)}
    facts = reconcile_with_board(board, limit=limit)
    # After the import, so new rows get their board status too.
    statuses = {key: entry.status for key, entry in board.items() if entry.status}
    result = {**facts, **apply_board_statuses(statuses, clear_missing=full)}
    from mls.services.display_rules import apply_board_flags, enforce_all

    result["display_changed"] = apply_board_flags(
        {key: (entry.hide_address, entry.hide_listing) for key, entry in board.items()}
    )
    result["display_enforced"] = enforce_all()
    result["types_updated"] = _apply_board_types(board)
    logger.info("board statuses synced (full=%s): %s", full, result)
    return {"full": full, **result}
