"""Feed builders behind the homepage endpoints.

Each function turns a data source (the local catalogue, AMPRE, or a derived
table) into the JSON a section renders, and caches it: the homepage is ISR on
the frontend, so these run a few times an hour, not per visitor.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any, Callable, Iterable

from django.core.cache import cache
from django.db.models import F, Q
from django.utils import timezone

from mls.models import Media, Property
from mls.services.ampre_client import AmpreClientError
from mls.views_market import GTA_CITIES

from . import ampre
from .common import base_city, to_float
from .deals import rank_price_drops
from .market_snapshot import build_snapshot
from .rent_estimates import CALC_BASIS, RentalComp, postal_area, rank_candidates

logger = logging.getLogger(__name__)

INVESTOR_TTL = 60 * 60
DEALS_TTL = 30 * 60
DEALS_KEEP = 12 * 60 * 60
SNAPSHOT_MAX_AGE = 6 * 60 * 60
# How long the cached snapshot row is served before a background re-read.
SNAPSHOT_ROW_FRESH = 120
INVESTOR_CANDIDATE_POOL = 600
# 6+ bedroom listings are mostly rooming houses and multiplexes whose few
# rental comps are whole-building rents; they swamp the ranking with yields
# a typical investor can't reproduce, so the feed sticks to 1–5 bedrooms.
INVESTOR_MAX_BEDROOMS = 5
# DDF / PropTX residential labels used in the live GTA catalogue. The old
# ("Single Family", "Multi-family") pair matched almost nothing, so the rail
# stayed empty even when rents and sale inventory were plentiful.
RESIDENTIAL_SUB_TYPES = (
    "Detached",
    "Semi-Detached",
    "Att/Row/Townhouse",
    "Condo Apartment",
    "Condo Townhouse",
    "Link",
    "Duplex",
    "Triplex",
    "Fourplex",
    "Multiplex",
    "Detached Condo",
    "Semi-Detached Condo",
    "Common Element Condo",
    "Single Family",
    "Multi-family",
)
# Monthly rents often land in list_price too; anything below this is not a sale.
MIN_SALE_PRICE = 150_000
# Asking-rent sanity band for comps (monthly).
RENT_COMP_RANGE = (500, 20_000)


class FeedUnavailable(RuntimeError):
    """Upstream (AMPRE) failed and there is no cached copy to fall back on."""


def _cached(key: str, ttl: int, build):
    value = cache.get(key)
    if value is None:
        value = build()
        cache.set(key, value, ttl)
    return value


def _cached_in_background(key: str, ttl: int, build: Callable[[], Any], default: Any) -> Any:
    """Cached value, or ``default`` now while one background thread builds it.

    For slow upstream pulls (AMPRE closed history takes 15-25 s a city) that a
    page request must never wait on. ``build`` must not touch the database.
    """
    value = cache.get(key)
    if value is not None:
        return value
    if cache.add(f"{key}:building", 1, 10 * 60):

        def run() -> None:
            try:
                cache.set(key, build(), ttl)
            except Exception as exc:  # noqa: BLE001 — background warm only
                logger.warning("Background build of %s failed: %s", key, exc)
            finally:
                cache.delete(f"{key}:building")

        threading.Thread(target=run, name=f"warm:{key}", daemon=True).start()
    return default


def with_listing_credit(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add ``listing_brokerage`` (the listing office) to feed rows, so these
    rails' cards can show it like every other listing card. Sold rows are
    keyed by TRREB number and often aren't in the local catalogue, so this
    falls back to AMPRE (cached). Returns new dicts so cached payloads are
    never mutated."""
    from mls.services.listing_offices import fill_listing_brokerage

    # CREA DDF rules: every card links to its listing on REALTOR.ca.
    links = dict(
        Property.objects.filter(listing_key__in=[row["listing_key"] for row in rows if row.get("listing_key")])
        .exclude(listing_url__isnull=True)
        .exclude(listing_url="")
        .values_list("listing_key", "listing_url")
    )
    return [{**row, "listing_url": links.get(row.get("listing_key"))} for row in fill_listing_brokerage(rows)]


def _with_brokerage(payload: dict[str, Any]) -> dict[str, Any]:
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        return payload
    return {**payload, "results": with_listing_credit(results)}


def _gta_q() -> Q:
    """Listings in a GTA city: whole names, so "King" is not Kingston."""
    from mls.services.query_helpers import city_match_q

    q = Q()
    for city in GTA_CITIES:
        q |= city_match_q(city)
    return q


def _photos(listing_keys: Iterable[str]) -> dict[str, str]:
    """First preferred-or-lowest-order photo per listing, in one query."""
    photos: dict[str, str] = {}
    rows = (
        Media.objects.filter(property__listing_key__in=list(listing_keys))
        .order_by("property__listing_key", "-is_preferred", "order")
        .values_list("property__listing_key", "media_url")
    )
    for key, url in rows:
        media_url = (url or "").strip()
        if not media_url:
            continue
        photos.setdefault(key, media_url)
    return photos


def _local_by_mls(mls_numbers: Iterable[str]) -> dict[str, str]:
    """AMPRE ListingKey → local listing_key. TRREB listings in the DDF feed
    carry the TRREB number in ``listing_id``, which is how they're matched."""
    return dict(
        Property.objects.filter(listing_id__in=list(mls_numbers)).values_list("listing_id", "listing_key")
    )


AMPRE_PHOTO_TTL = 7 * 24 * 60 * 60
AMPRE_PHOTO_MISS_TTL = 6 * 60 * 60
AMPRE_PHOTO_WORKERS = 8
AMPRE_PHOTO_BATCH = 40


def _ampre_batch_primary_photos(keys: list[str]) -> dict[str, str]:
    """Preferred photo for many listings in one AMPRE Media query per 40 keys.

    About 1.5 s for 12 listings, against ~2 s for each single-listing call.
    Listings with no preferred-flagged photo are left out for the caller to
    fetch one by one.
    """
    from mls.services.ampre_client import fetch_media_page
    from mls.services.ampre_media import dedupe_ampre_photos

    out: dict[str, str] = {}
    for start in range(0, len(keys), AMPRE_PHOTO_BATCH):
        chunk = keys[start : start + AMPRE_PHOTO_BATCH]
        quoted = ",".join("'" + key.replace("'", "''") + "'" for key in chunk)
        try:
            rows = fetch_media_page(
                filter_expression=f"ResourceRecordKey in ({quoted}) and PreferredPhotoYN eq true",
                select_fields=["ResourceRecordKey", "MediaKey", "MediaURL", "Order", "PreferredPhotoYN", "MediaCategory"],
                top=1000,
                max_rows=len(chunk) * 20,
            )
        except AmpreClientError as exc:
            logger.warning("AMPRE batch media miss (%d keys): %s", len(chunk), exc)
            continue
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault((row.get("ResourceRecordKey") or "").strip(), []).append(row)
        for key, group in grouped.items():
            photos = dedupe_ampre_photos(group)
            url = ((photos[0].get("MediaURL") if photos else "") or "").strip()
            if key and url:
                out[key] = url
    return out


def _ampre_photo_cache_key(key: str) -> str:
    return f"home:ampre-photo:v1:{key}"


def _fetch_ampre_primary_photo(key: str) -> str:
    """One listing's first AMPRE photo, cached (misses too, for less time)."""
    from mls.services.ampre_media import fetch_ampre_photos_for_listing_id

    try:
        photos = fetch_ampre_photos_for_listing_id(key)
    except AmpreClientError as exc:
        logger.warning("AMPRE media miss for %s: %s", key, exc)
        return ""
    url = ((photos[0].get("MediaURL") if photos else "") or "").strip()
    cache.set(_ampre_photo_cache_key(key), url, AMPRE_PHOTO_TTL if url else AMPRE_PHOTO_MISS_TTL)
    return url


def _ampre_primary_photos(mls_numbers: Iterable[str], deadline: float | None = None) -> dict[str, str]:
    """Preferred/first AMPRE MediaURL per TRREB MLS / ListingKey.

    Sold and price-drop rows come from AMPRE and often are not in the local
    DDF catalogue, so ``_photos`` has nothing to join. One batched Media
    query covers most listings; the rest are fetched one by one in parallel
    (each call takes about 2 s). Results are cached per listing. Past ``deadline`` (``time.monotonic()``) only cached photos are
    returned; lookups still running finish in the background and warm the
    cache for the next request.
    """
    keys = list(dict.fromkeys((mls or "").strip() for mls in mls_numbers if (mls or "").strip()))
    if not keys:
        return {}
    cached = cache.get_many([_ampre_photo_cache_key(key) for key in keys])
    out: dict[str, str] = {}
    todo: list[str] = []
    for key in keys:
        hit = cached.get(_ampre_photo_cache_key(key))
        if hit is None:
            todo.append(key)
        elif hit:
            out[key] = hit
    if not todo:
        return out
    if deadline is not None and deadline <= time.monotonic():
        return out
    batch = _ampre_batch_primary_photos(todo)
    if batch:
        cache.set_many({_ampre_photo_cache_key(key): url for key, url in batch.items()}, AMPRE_PHOTO_TTL)
        out.update(batch)
        todo = [key for key in todo if key not in batch]
    remaining = None if deadline is None else deadline - time.monotonic()
    if not todo or (remaining is not None and remaining <= 0):
        return out
    pool = ThreadPoolExecutor(max_workers=min(AMPRE_PHOTO_WORKERS, len(todo)))
    futures = {pool.submit(_fetch_ampre_primary_photo, key): key for key in todo}
    done, _pending = wait(futures, timeout=remaining)
    pool.shutdown(wait=False, cancel_futures=False)
    for future in done:
        url = future.result()
        if url:
            out[futures[future]] = url
    return out


def _rank_with_photos(
    rows: list[dict[str, Any]],
    limit: int,
    is_complete: Callable[[dict[str, Any]], bool],
    *,
    exclude: set[str] | None = None,
    budget_s: float = 6.0,
) -> tuple[list[dict[str, Any]], bool]:
    """First ``limit`` complete rows that have a photo, in candidate order.

    Photos are looked up a small batch at a time and the walk stops as soon
    as ``limit`` cards are filled, instead of resolving every candidate.
    Returns ``(rows, finished)``; ``finished`` is False when the time budget
    ran out and later candidates were only checked against cached photos.
    """
    exclude = exclude or set()
    deadline = time.monotonic() + budget_s
    ranked: list[dict[str, Any]] = []
    candidates = [row for row in rows if is_complete(row) and row.get("listing_key") not in exclude]
    index = 0
    while index < len(candidates) and len(ranked) < limit:
        batch = candidates[index : index + max(4, (limit - len(ranked)) + 2)]
        index += len(batch)
        for row in _attach_sold_below_photos(batch, deadline=deadline):
            if (row.get("image_url") or "").strip():
                ranked.append(row)
                if len(ranked) >= limit:
                    break
    return ranked, time.monotonic() < deadline


# --------------------------------------------------------------------------
# High return properties
# --------------------------------------------------------------------------


def _investor_result_row(r: dict[str, Any], photos: dict[str, str], *, pinned: bool) -> dict[str, Any]:
    # A pin the yield model can't score (no rent comps, a rental, no price)
    # still shows, without metrics: staff chose it.
    metrics = r.get("metrics") or _NO_METRICS
    return {
        "listing_key": r["listing_key"],
        "address": r["address"],
        "city": base_city(r["city"]),
        "bedrooms": r["bedrooms"],
        "bathrooms": r["bathrooms"],
        "list_price": to_float(r["price"]),
        "image_url": photos.get(r["listing_key"]),
        "estimated_monthly_rent": metrics.estimated_monthly_rent,
        "gross_yield_pct": metrics.gross_yield_pct,
        "cap_rate_pct": metrics.cap_rate_pct,
        "comps_used": metrics.comps_used,
        "source": "pinned" if pinned else "ranked",
    }


class _NoMetrics:
    estimated_monthly_rent = None
    gross_yield_pct = None
    cap_rate_pct = None
    comps_used = None


_NO_METRICS = _NoMetrics()

# Bumped by clear_investor_cache() so a pin change reaches every cached
# variant (each limit and city) at once.
INVESTOR_PINS_VERSION_KEY = "home:investor:pins-version"


def investor_picks(limit: int = 3, city: str | None = None) -> dict[str, Any]:
    def build() -> dict[str, Any]:
        from django.db.models import F
        from django.db.models.functions import Coalesce

        now = timezone.now()
        base = Property.objects.filter(standard_status__iexact="active").filter(_gta_q())
        # Rentals: lease_amount OR total_actual_rent (DDF often also fills list_price
        # with the monthly rent, so we must NOT require list_price IS NULL).
        rent_lo, rent_hi = RENT_COMP_RANGE
        rental_rows = (
            base.filter(Q(lease_amount__gt=0) | Q(total_actual_rent__gt=0))
            .annotate(rent_amount=Coalesce("lease_amount", "total_actual_rent"))
            .filter(rent_amount__gte=rent_lo, rent_amount__lte=rent_hi)
            .values_list("city", "bedrooms_total", "rent_amount", "home_type", "postal_code")
        )
        comps = [
            RentalComp(city=c or "", bedrooms=b, monthly_rent=float(r), home_type=kind, area=postal_area(postal))
            for c, b, r, kind, postal in rental_rows
            if r is not None
        ]

        pin_qs = (
            Property.objects.filter(is_high_return=True, standard_status__iexact="active")
            .filter(Q(high_return_until__isnull=True) | Q(high_return_until__gt=now))
            .order_by(F("high_return_order").asc(nulls_last=True), "-listing_key")
        )
        if city:
            pin_qs = pin_qs.filter(city__istartswith=city)
        pin_candidates = [
            {
                "listing_key": row["listing_key"],
                "address": row["unparsed_address"] or "",
                "city": row["city"] or "",
                "bedrooms": row["bedrooms_total"],
                "bathrooms": row["bathrooms_total_integer"],
                "price": row["list_price"],
                "annual_tax": row["tax_annual_amount"],
                "condo_fee": row["association_fee"],
                "condo_fee_frequency": row["association_fee_frequency"],
                "home_type": row["home_type"],
                "area": postal_area(row["postal_code"]),
            }
            for row in pin_qs.values(
                "listing_key",
                "unparsed_address",
                "city",
                "bedrooms_total",
                "bathrooms_total_integer",
                "list_price",
                "tax_annual_amount",
                "association_fee",
                "association_fee_frequency",
                "home_type",
                "postal_code",
            )[:limit]
        ]
        # Score pins for yield metrics but keep admin order (not yield rank).
        # Every pin shows; one the model can't score just has no metrics.
        pinned_rows: list[dict[str, Any]] = []
        if pin_candidates:
            scored_pins = {
                row["listing_key"]: row
                for row in rank_candidates(pin_candidates, comps, limit=len(pin_candidates))
            }
            pinned_rows = [
                scored_pins.get(c["listing_key"]) or {**c, "metrics": None}
                for c in pin_candidates
            ]
        pinned_keys = {r["listing_key"] for r in pinned_rows}

        fill_needed = max(0, limit - len(pinned_rows))
        ranked: list[dict[str, Any]] = []
        if fill_needed:
            # Sale homes only: exclude leases and monthly-rent-sized list prices.
            sales = (
                base.filter(
                    list_price__gte=MIN_SALE_PRICE,
                    bedrooms_total__gt=0,
                    bedrooms_total__lte=INVESTOR_MAX_BEDROOMS,
                    property_sub_type__in=RESIDENTIAL_SUB_TYPES,
                    lease_amount__isnull=True,
                    total_actual_rent__isnull=True,
                ).exclude(listing_key__in=pinned_keys)
            )
            if city:
                sales = sales.filter(city__istartswith=city)
            candidates = [
                {
                    "listing_key": row["listing_key"],
                    "address": row["unparsed_address"] or "",
                    "city": row["city"] or "",
                    "bedrooms": row["bedrooms_total"],
                    "bathrooms": row["bathrooms_total_integer"],
                    "price": row["list_price"],
                    "annual_tax": row["tax_annual_amount"],
                    "condo_fee": row["association_fee"],
                    "condo_fee_frequency": row["association_fee_frequency"],
                    "home_type": row["home_type"],
                    "area": postal_area(row["postal_code"]),
                }
                for row in sales.order_by("-original_entry_timestamp").values(
                    "listing_key",
                    "unparsed_address",
                    "city",
                    "bedrooms_total",
                    "bathrooms_total_integer",
                    "list_price",
                    "tax_annual_amount",
                    "association_fee",
                    "association_fee_frequency",
                    "home_type",
                    "postal_code",
                )[:INVESTOR_CANDIDATE_POOL]
            ]
            ranked = rank_candidates(candidates, comps, fill_needed)

        combined = pinned_rows + ranked
        photos = _photos(r["listing_key"] for r in combined)
        return {
            "results": [
                _investor_result_row(r, photos, pinned=i < len(pinned_rows))
                for i, r in enumerate(combined)
            ],
            "pinned_count": len(pinned_rows),
            "calc_basis": CALC_BASIS,
            "generated_at": timezone.now().isoformat(),
        }

    # v2 busts the empty cache left by the old subtype / rental-comp filters.
    from mls.services.swr_cache import swr_get

    # Stale-while-revalidate: a build ranks every rental comp (~30 s cold);
    # visitors get the last copy while it refreshes. A pin change bumps the
    # version, so the new pin shows on the next request.
    return _with_brokerage(
        swr_get(
            f"home:investor:v5:{cache.get(INVESTOR_PINS_VERSION_KEY, 0)}:{limit}:{(city or '').lower()}",
            build,
            fresh=INVESTOR_TTL,
            keep=24 * 3600,
        )
    )


# --------------------------------------------------------------------------
# GTA market deals
# --------------------------------------------------------------------------


def market_deals(limit: int = 4) -> dict[str, Any]:
    def build() -> dict[str, Any]:
        try:
            rows = ampre.fetch_price_drops()
        except AmpreClientError as exc:
            raise FeedUnavailable(str(exc)) from exc
        deals = rank_price_drops(rows, limit)
        local = _local_by_mls(d.mls_number for d in deals)
        photos = _photos(local.values())
        need_ampre = [
            d.mls_number
            for d in deals
            if not photos.get(local.get(d.mls_number) or "")
        ]
        ampre_photos = _ampre_primary_photos(need_ampre) if need_ampre else {}
        results = []
        for deal in deals:
            key = local.get(deal.mls_number)
            image = (photos.get(key) if key else None) or ampre_photos.get(deal.mls_number)
            results.append({**deal.as_dict(), "listing_key": key, "image_url": image})
        return {"results": results, "generated_at": timezone.now().isoformat()}

    # Served stale while one background refresh pulls AMPRE again: with a
    # plain TTL every visitor arriving as it expired waited on that pull.
    from mls.services.swr_cache import swr_get

    return swr_get(f"home:deals:v2:{limit}", build, fresh=DEALS_TTL, keep=DEALS_KEEP)


# --------------------------------------------------------------------------
# Sold below last purchase (table first; local/AMPRE fill when empty)
# --------------------------------------------------------------------------


def rail_pin_rows(rail: str) -> list[dict[str, Any]]:
    """Staff-pinned cards for a computed rail, in pin order (see HomepageRailPin)."""
    from django.db.models import F

    from homepage.models import HomepageRailPin

    pins = HomepageRailPin.objects.filter(rail=rail).order_by(F("order").asc(nulls_last=True), "-created_at")
    return [{**(pin.snapshot or {}), "listing_key": pin.listing_key} for pin in pins]


def _lead_with_pins(
    pinned: list[dict[str, Any]], ranked: list[dict[str, Any]], limit: int
) -> tuple[list[dict[str, Any]], int]:
    """Pinned rows first (admin priority over the ranking), then ranked fill."""
    pinned = pinned[:limit]
    keys = {row["listing_key"] for row in pinned}
    fill = [row for row in ranked if row.get("listing_key") not in keys]
    rows = [{**row, "source": "pinned"} for row in pinned] + fill
    return rows[:limit], len(pinned)


def _sold_below_row(
    *,
    listing_key: str,
    address: str,
    city: str,
    property_sub_type: str | None,
    bedrooms: int | None,
    bathrooms: int | None,
    close_price: float,
    close_date: str,
    previous_close_price: float,
    previous_close_date: str,
    loss_amount: float,
    image_url: str | None = None,
) -> dict[str, Any]:
    return {
        "listing_key": listing_key,
        "address": address,
        "city": city,
        "property_sub_type": property_sub_type or "",
        "bedrooms": bedrooms,
        "bathrooms": bathrooms,
        "close_price": close_price,
        "close_date": close_date,
        "previous_close_price": previous_close_price,
        "previous_close_date": previous_close_date,
        "loss_amount": loss_amount,
        "image_url": image_url,
    }


def _is_complete_sold_below_row(row: dict[str, Any]) -> bool:
    """Drop incomplete rows so the homepage never renders empty/placeholder cards."""
    try:
        close_price = float(row.get("close_price") or 0)
        previous = float(row.get("previous_close_price") or 0)
        loss = float(row.get("loss_amount") or 0)
    except (TypeError, ValueError):
        return False
    address = (row.get("address") or "").strip()
    city = (row.get("city") or "").strip()
    listing_key = (row.get("listing_key") or "").strip()
    close_date = (row.get("close_date") or "").strip()
    previous_close_date = (row.get("previous_close_date") or "").strip()
    return bool(
        listing_key
        and address
        and city
        and close_date
        and previous_close_date
        and close_price > 0
        and previous > close_price
        and loss > 0
    )


def _has_sold_below_image(row: dict[str, Any]) -> bool:
    """Homepage cards need a real photo; blank slots look like missing sold data."""
    return bool((row.get("image_url") or "").strip())


def _attach_sold_below_photos(rows: list[dict[str, Any]], deadline: float | None = None) -> list[dict[str, Any]]:
    """Fill ``image_url`` from local Media, then AMPRE for keys still missing.

    Sold-below listing keys are AMPRE ListingKeys. Many are not in the local
    DDF Media table, so without the AMPRE fallback every card renders blank.
    """
    if not rows:
        return rows
    local = _photos(row["listing_key"] for row in rows if row.get("listing_key"))
    need_ampre = [
        row["listing_key"]
        for row in rows
        if row.get("listing_key") and not (row.get("image_url") or local.get(row["listing_key"]))
    ]
    ampre_photos = _ampre_primary_photos(need_ampre, deadline=deadline) if need_ampre else {}
    enriched: list[dict[str, Any]] = []
    for row in rows:
        key = row.get("listing_key") or ""
        image = (row.get("image_url") or "").strip() or local.get(key) or ampre_photos.get(key)
        enriched.append({**row, "image_url": image or None})
    return enriched


def _sold_below_from_table(limit: int, cities: list[str] | None) -> tuple[list[dict[str, Any]], str | None]:
    from homepage.models import SoldBelowPurchase

    qs = SoldBelowPurchase.objects.all()
    if cities:
        city_q = Q()
        for city in cities:
            city_q |= Q(city__iexact=city) | Q(city__istartswith=city)
        qs = qs.filter(city_q)
    rows = list(qs.order_by("-close_date")[:limit])
    photos = _photos(row.listing_key for row in rows)
    return (
        [
            _sold_below_row(
                listing_key=row.listing_key,
                address=row.address,
                city=row.city,
                property_sub_type=row.property_sub_type,
                bedrooms=row.bedrooms,
                bathrooms=row.bathrooms,
                close_price=float(row.close_price),
                close_date=row.close_date.isoformat(),
                previous_close_price=float(row.previous_close_price),
                previous_close_date=row.previous_close_date.isoformat(),
                loss_amount=float(row.loss_amount),
                image_url=photos.get(row.listing_key),
            )
            for row in rows
        ],
        rows[0].computed_at.isoformat() if rows else None,
    )


def _sold_below_from_local(limit: int, cities: list[str] | None) -> list[dict[str, Any]]:
    """Repeat-sale losses from Closed rows already in the catalogue."""
    from homepage.services.sold_below import find_repeat_sale_losses

    qs = Property.objects.filter(
        standard_status__iexact="Closed",
        close_price__gt=0,
        close_date__isnull=False,
        unparsed_address__isnull=False,
    ).exclude(unparsed_address="")
    if cities:
        city_q = Q()
        for city in cities:
            city_q |= Q(city__istartswith=city)
        qs = qs.filter(city_q)
    raw = [
        {
            "ListingKey": row["listing_key"],
            "UnparsedAddress": row["unparsed_address"],
            "City": row["city"] or "",
            "PropertySubType": row["property_sub_type"] or "",
            "BedroomsTotal": row["bedrooms_total"],
            "BathroomsTotalInteger": row["bathrooms_total_integer"],
            "ClosePrice": float(row["close_price"]),
            "CloseDate": row["close_date"].isoformat(),
        }
        for row in qs.order_by("-close_date").values(
            "listing_key",
            "unparsed_address",
            "city",
            "property_sub_type",
            "bedrooms_total",
            "bathrooms_total_integer",
            "close_price",
            "close_date",
        )[:12_000]
    ]
    losses = find_repeat_sale_losses(raw)[:limit]
    photos = _photos(loss.listing_key for loss in losses)
    return [
        _sold_below_row(
            listing_key=loss.listing_key,
            address=loss.address,
            city=loss.city,
            property_sub_type=loss.property_sub_type,
            bedrooms=loss.bedrooms,
            bathrooms=loss.bathrooms,
            close_price=loss.close_price,
            close_date=loss.close_date.isoformat(),
            previous_close_price=loss.previous_close_price,
            previous_close_date=loss.previous_close_date.isoformat(),
            loss_amount=loss.previous_close_price - loss.close_price,
            image_url=photos.get(loss.listing_key),
        )
        for loss in losses
    ]


def _sold_below_from_ampre(limit: int, cities: list[str] | None) -> list[dict[str, Any]]:
    """One-city AMPRE pull when the table and local catalogue have no pairs."""
    from homepage.services.sold_below import find_repeat_sale_losses

    targets = cities[:2] if cities else list(GTA_CITIES[:3])
    cache_key = f"home:sold-below:live:{','.join(c.lower() for c in targets)}:{limit}"

    def build() -> list[dict[str, Any]]:
        raw: list[dict[str, Any]] = []
        for city in targets:
            try:
                raw.extend(ampre.fetch_closed_sales(city, days=730, max_rows=8_000))
            except AmpreClientError as exc:
                logger.warning("Sold-below live AMPRE miss for %s: %s", city, exc)
        losses = find_repeat_sale_losses(raw)[:limit]
        # No DB here: this runs on a background thread; photos are attached
        # when the rail is ranked.
        return [
            _sold_below_row(
                listing_key=loss.listing_key,
                address=loss.address,
                city=loss.city,
                property_sub_type=loss.property_sub_type,
                bedrooms=loss.bedrooms,
                bathrooms=loss.bathrooms,
                close_price=loss.close_price,
                close_date=loss.close_date.isoformat(),
                previous_close_price=loss.previous_close_price,
                previous_close_date=loss.previous_close_date.isoformat(),
                loss_amount=loss.previous_close_price - loss.close_price,
            )
            for loss in losses
        ]

    return _cached_in_background(cache_key, 60 * 60, build, [])


REPEAT_SALE_LOCAL_TTL = 30 * 60
REPEAT_SALE_RANKED_TTL = 15 * 60


def _repeat_sale_feed(
    *,
    rail: str,
    limit: int,
    preferred: list[str],
    from_table: Callable[[int, list[str] | None], tuple[list[dict[str, Any]], str | None]],
    from_local: Callable[[int, list[str] | None], list[dict[str, Any]]],
    from_ampre: Callable[[int, list[str] | None], list[dict[str, Any]]],
    is_complete: Callable[[dict[str, Any]], bool],
) -> dict[str, Any]:
    """Shared body of the Sold-below and Profitable-investments rails.

    Candidates come from the nightly table, then Closed rows in the local
    catalogue, then (only when both are short) a live AMPRE pull that is
    warmed on a background thread and never awaited: it takes 15-25 s a city,
    longer than the site's request timeout. Photos are resolved lazily and in
    parallel, only until ``limit`` cards are filled.
    """
    cities = preferred or None
    city_part = ",".join(sorted(c.lower() for c in preferred)) or "all"
    # Pull extra candidates so imageless rows can be skipped after photo attach.
    fetch_limit = max(limit * 4, 12)
    rows, computed_at = from_table(fetch_limit, cities)
    rows = [row for row in rows if is_complete(row)]
    source = "table"

    def merge(extra: list[dict[str, Any]]) -> bool:
        seen = {row["listing_key"] for row in rows}
        added = False
        for row in extra:
            if len(rows) >= fetch_limit:
                break
            if not is_complete(row) or row["listing_key"] in seen:
                continue
            rows.append(row)
            seen.add(row["listing_key"])
            added = True
        return added

    if len(rows) < fetch_limit:
        local = _cached(
            f"home:{rail}:local:v1:{city_part}:{fetch_limit}",
            REPEAT_SALE_LOCAL_TTL,
            lambda: from_local(fetch_limit, cities),
        )
        if merge(local):
            source = "table+local" if computed_at else "local"
            computed_at = computed_at or timezone.now().isoformat()
    if len(rows) < limit:
        try:
            live = from_ampre(fetch_limit, cities)
        except Exception as exc:  # noqa: BLE001 — feed must degrade, not 500
            logger.warning("%s AMPRE fill failed: %s", rail, exc)
            live = []
        if merge(live):
            source = f"{source}+ampre"
            computed_at = computed_at or timezone.now().isoformat()

    pinned = [row for row in _attach_sold_below_photos(rail_pin_rows(rail)) if is_complete(row)][:limit]
    need = limit + len(pinned)
    ranked_key = f"home:{rail}:ranked:v1:{city_part}:{need}"
    ranked = cache.get(ranked_key)
    if ranked is None:
        # Only return cards the homepage can actually show (sale facts + a photo).
        ranked, finished = _rank_with_photos(rows, need, is_complete)
        cache.set(ranked_key, ranked, REPEAT_SALE_RANKED_TTL if finished else 60)
    results, pinned_count = _lead_with_pins(pinned, ranked, limit)
    if pinned_count:
        computed_at = computed_at or timezone.now().isoformat()
        source = f"pinned+{source}"
    if not results and preferred:
        # The visitor's city (often IP-derived, so possibly outside the GTA)
        # had no repeat sales: show the GTA-wide rail rather than an empty one.
        return _repeat_sale_feed(
            rail=rail,
            limit=limit,
            preferred=[],
            from_table=from_table,
            from_local=from_local,
            from_ampre=from_ampre,
            is_complete=is_complete,
        )
    results = with_listing_credit(results)
    return {
        "results": results,
        "count": len(results),
        "pinned_count": pinned_count,
        "empty": len(results) == 0,
        "computed_at": computed_at if results else None,
        "source": source if results else "none",
        "cities": preferred,
    }


REPEAT_SALE_FEED_KEEP = 24 * 60 * 60


def _served_repeat_sale_feed(rail: str, limit: int, preferred: list[str], build: Callable[[], dict[str, Any]]):
    """The whole rail, stale-while-revalidate.

    Building it reads the nightly table, the local catalogue and the pins;
    on a busy database that took over a minute and the homepage card gave up.
    Visitors now get the last copy at once while one rebuild runs behind it.
    A pin change bumps the rail's version, so it still shows straight away.
    """
    from homepage import content_versions
    from mls.services.swr_cache import swr_get

    city_part = ",".join(sorted(c.lower() for c in preferred)) or "all"
    key = f"home:{rail}:feed:v1:{content_versions.version('rail:' + rail)}:{limit}:{city_part}"
    return swr_get(key, build, fresh=REPEAT_SALE_RANKED_TTL, keep=REPEAT_SALE_FEED_KEEP)


def sold_below_purchase(
    limit: int = 3,
    city: str | None = None,
    cities: list[str] | None = None,
) -> dict[str, Any]:
    preferred = [c for c in (cities or ([city] if city else [])) if c]
    return _served_repeat_sale_feed(
        "sold-below",
        limit,
        preferred,
        lambda: _repeat_sale_feed(
            rail="sold-below",
            limit=limit,
            preferred=preferred,
            from_table=_sold_below_from_table,
            from_local=_sold_below_from_local,
            from_ampre=_sold_below_from_ampre,
            is_complete=_is_complete_sold_below_row,
        ),
    )


# --------------------------------------------------------------------------
# Profitable Investments (repeat sales that closed above previous purchase)
# --------------------------------------------------------------------------


def _profitable_row(
    *,
    listing_key: str,
    address: str,
    city: str,
    property_sub_type: str | None,
    bedrooms: int | None,
    bathrooms: int | None,
    close_price: float,
    close_date: str,
    previous_close_price: float,
    previous_close_date: str,
    gain_amount: float,
    image_url: str | None = None,
) -> dict[str, Any]:
    return {
        "listing_key": listing_key,
        "address": address,
        "city": city,
        "property_sub_type": property_sub_type or "",
        "bedrooms": bedrooms,
        "bathrooms": bathrooms,
        "close_price": close_price,
        "close_date": close_date,
        "previous_close_price": previous_close_price,
        "previous_close_date": previous_close_date,
        "gain_amount": gain_amount,
        "image_url": image_url,
    }


def _is_complete_profitable_row(row: dict[str, Any]) -> bool:
    try:
        close_price = float(row.get("close_price") or 0)
        previous = float(row.get("previous_close_price") or 0)
        gain = float(row.get("gain_amount") or 0)
    except (TypeError, ValueError):
        return False
    address = (row.get("address") or "").strip()
    city = (row.get("city") or "").strip()
    listing_key = (row.get("listing_key") or "").strip()
    close_date = (row.get("close_date") or "").strip()
    previous_close_date = (row.get("previous_close_date") or "").strip()
    return bool(
        listing_key
        and address
        and city
        and close_date
        and previous_close_date
        and close_price > 0
        and previous > 0
        and gain > 0
        and close_price > previous
    )


def _profitable_from_table(limit: int, cities: list[str] | None) -> tuple[list[dict[str, Any]], str | None]:
    from homepage.models import ProfitableInvestment

    qs = ProfitableInvestment.objects.all()
    if cities:
        city_q = Q()
        for city in cities:
            city_q |= Q(city__iexact=city) | Q(city__istartswith=city)
        qs = qs.filter(city_q)
    rows = list(qs.order_by("-close_date")[:limit])
    photos = _photos(row.listing_key for row in rows)
    return (
        [
            _profitable_row(
                listing_key=row.listing_key,
                address=row.address,
                city=row.city,
                property_sub_type=row.property_sub_type,
                bedrooms=row.bedrooms,
                bathrooms=row.bathrooms,
                close_price=float(row.close_price),
                close_date=row.close_date.isoformat(),
                previous_close_price=float(row.previous_close_price),
                previous_close_date=row.previous_close_date.isoformat(),
                gain_amount=float(row.gain_amount),
                image_url=photos.get(row.listing_key),
            )
            for row in rows
        ],
        rows[0].computed_at.isoformat() if rows else None,
    )


def _profitable_from_local(limit: int, cities: list[str] | None) -> list[dict[str, Any]]:
    from homepage.services.sold_below import find_repeat_sale_gains

    qs = Property.objects.filter(
        standard_status__iexact="Closed",
        close_price__gt=0,
        close_date__isnull=False,
        unparsed_address__isnull=False,
    ).exclude(unparsed_address="")
    if cities:
        city_q = Q()
        for city in cities:
            city_q |= Q(city__istartswith=city)
        qs = qs.filter(city_q)
    raw = [
        {
            "ListingKey": row["listing_key"],
            "UnparsedAddress": row["unparsed_address"],
            "City": row["city"] or "",
            "PropertySubType": row["property_sub_type"] or "",
            "BedroomsTotal": row["bedrooms_total"],
            "BathroomsTotalInteger": row["bathrooms_total_integer"],
            "ClosePrice": float(row["close_price"]),
            "CloseDate": row["close_date"].isoformat(),
        }
        for row in qs.order_by("-close_date").values(
            "listing_key",
            "unparsed_address",
            "city",
            "property_sub_type",
            "bedrooms_total",
            "bathrooms_total_integer",
            "close_price",
            "close_date",
        )[:12_000]
    ]
    gains = find_repeat_sale_gains(raw)[:limit]
    photos = _photos(gain.listing_key for gain in gains)
    return [
        _profitable_row(
            listing_key=gain.listing_key,
            address=gain.address,
            city=gain.city,
            property_sub_type=gain.property_sub_type,
            bedrooms=gain.bedrooms,
            bathrooms=gain.bathrooms,
            close_price=gain.close_price,
            close_date=gain.close_date.isoformat(),
            previous_close_price=gain.previous_close_price,
            previous_close_date=gain.previous_close_date.isoformat(),
            gain_amount=gain.gain_amount,
            image_url=photos.get(gain.listing_key),
        )
        for gain in gains
    ]


def _profitable_from_ampre(limit: int, cities: list[str] | None) -> list[dict[str, Any]]:
    from homepage.services.sold_below import find_repeat_sale_gains

    targets = cities[:2] if cities else list(GTA_CITIES[:3])
    cache_key = f"home:profitable:live:{','.join(c.lower() for c in targets)}:{limit}"

    def build() -> list[dict[str, Any]]:
        raw: list[dict[str, Any]] = []
        for city in targets:
            try:
                raw.extend(ampre.fetch_closed_sales(city, days=730, max_rows=8_000))
            except AmpreClientError as exc:
                logger.warning("Profitable-investments live AMPRE miss for %s: %s", city, exc)
        gains = find_repeat_sale_gains(raw)[:limit]
        # No DB here: this runs on a background thread; photos are attached
        # when the rail is ranked.
        return [
            _profitable_row(
                listing_key=gain.listing_key,
                address=gain.address,
                city=gain.city,
                property_sub_type=gain.property_sub_type,
                bedrooms=gain.bedrooms,
                bathrooms=gain.bathrooms,
                close_price=gain.close_price,
                close_date=gain.close_date.isoformat(),
                previous_close_price=gain.previous_close_price,
                previous_close_date=gain.previous_close_date.isoformat(),
                gain_amount=gain.gain_amount,
            )
            for gain in gains
        ]

    return _cached_in_background(cache_key, 60 * 60, build, [])


def profitable_investments(
    limit: int = 3,
    city: str | None = None,
    cities: list[str] | None = None,
) -> dict[str, Any]:
    """Homes that resold higher within the last 24 months (homepage + view-all)."""
    preferred = [c for c in (cities or ([city] if city else [])) if c]
    return _served_repeat_sale_feed(
        "profitable",
        limit,
        preferred,
        lambda: _repeat_sale_feed(
            rail="profitable",
            limit=limit,
            preferred=preferred,
            from_table=_profitable_from_table,
            from_local=_profitable_from_local,
            from_ampre=_profitable_from_ampre,
            is_complete=_is_complete_profitable_row,
        ),
    )


# --------------------------------------------------------------------------
# Market snapshot (row kept fresh by a job; recomputed on demand if stale)
# --------------------------------------------------------------------------


def refresh_market_snapshot(scope: str = "gta"):
    from homepage.models import MarketSnapshot

    rows: list[dict[str, Any]] = []
    for city in GTA_CITIES:
        rows.extend(ampre.fetch_closed_sales(city, days=62, max_rows=20000))
    active = Property.objects.filter(standard_status__iexact="active", list_price__gt=0).filter(_gta_q()).count()
    payload = build_snapshot(rows, timezone.localdate(), active)
    snapshot, _ = MarketSnapshot.objects.update_or_create(
        scope=scope, defaults={"payload": payload, "as_of": timezone.now()}
    )
    return snapshot


def market_snapshot(scope: str = "gta") -> dict[str, Any]:
    """Serve the stored snapshot; the ``refresh_market_snapshot`` job keeps it
    fresh. Aggregating 13 cities of AMPRE sales takes tens of seconds, so a
    visitor's request only computes it when no snapshot exists at all — a
    stale one is served with ``stale: true`` instead of blocking the page."""
    from homepage.models import MarketSnapshot
    from mls.services.swr_cache import swr_get

    def load() -> dict[str, Any]:
        snapshot = MarketSnapshot.objects.filter(scope=scope).first()
        if snapshot is None:
            try:
                snapshot = refresh_market_snapshot(scope)
            except AmpreClientError as exc:
                raise FeedUnavailable(str(exc)) from exc
        return {"payload": snapshot.payload, "as_of": snapshot.as_of}

    # The stored row, held in the cache so a busy database never holds the
    # homepage card up; re-read in the background every couple of minutes.
    row = swr_get(f"home:market-snapshot-row:v1:{scope}", load, fresh=SNAPSHOT_ROW_FRESH, keep=24 * 60 * 60)
    age = (timezone.now() - row["as_of"]).total_seconds()
    return {**row["payload"], "scope": scope, "as_of": row["as_of"].isoformat(), "stale": age > SNAPSHOT_MAX_AGE}

# --------------------------------------------------------------------------
# Neighbour activity preview (Just Listed / Price Drop / Open House / Sold)
# --------------------------------------------------------------------------


def neighbour_activity(limit: int = 4, cities: list[str] | None = None) -> dict[str, Any]:
    """Mixed recent activity for the homepage neighbour-alerts panel.

    Prefers visitor cities when provided; otherwise the wider GTA catalogue.
    Builds a diverse set (Just Listed / Price Drop / Open House / Just Sold)
    then backfills from whichever streams still have rows so the rail always
    aims for ``limit`` cards — even when Active inventory is thin and only
    Closed sales are available.
    """
    from mls.models import OpenHouse
    from mls.services.query_helpers import STATUS_GROUPS

    preferred = [c for c in (cities or []) if c]
    city_q = Q()
    for city in preferred:
        city_q |= Q(city__istartswith=city)
    scope_q = city_q if preferred else _gta_q()
    gta_q = _gta_q()

    today = timezone.localdate()
    active_status_q = Q()
    for status_value in STATUS_GROUPS["active"]:
        active_status_q |= Q(standard_status__iexact=status_value)
    sold_status_q = Q()
    for status_value in STATUS_GROUPS["sold"]:
        sold_status_q |= Q(standard_status__iexact=status_value)

    # Sale-priced homes only — monthly rents often share list_price.
    sale_priced = Q(
        list_price__gte=MIN_SALE_PRICE,
        lease_amount__isnull=True,
        total_actual_rent__isnull=True,
    )

    def scoped_values(base_qs, order: str, values: tuple[str, ...], take: int) -> list[dict[str, Any]]:
        """Prefer visitor cities, then fall back to GTA so personalization never blanks."""
        take = max(take, 0)
        if take == 0:
            return []
        rows = list(base_qs.filter(scope_q).order_by(order).values(*values)[:take])
        if len(rows) >= take or not preferred:
            return rows
        seen_keys = {row.get("listing_key") for row in rows}
        for row in base_qs.filter(gta_q).order_by(order).values(*values)[: take * 2]:
            key = row.get("listing_key")
            if not key or key in seen_keys:
                continue
            rows.append(row)
            seen_keys.add(key)
            if len(rows) >= take:
                break
        return rows[:take]

    listed_rows = scoped_values(
        Property.objects.filter(
            active_status_q,
            sale_priced,
            original_entry_timestamp__isnull=False,
        ),
        "-original_entry_timestamp",
        ("listing_key", "unparsed_address", "city", "list_price", "original_entry_timestamp"),
        limit,
    )
    drop_rows = scoped_values(
        Property.objects.filter(
            active_status_q,
            sale_priced,
            previous_list_price__gte=MIN_SALE_PRICE,
            price_change_timestamp__isnull=False,
            list_price__lt=F("previous_list_price"),
        ),
        "-price_change_timestamp",
        (
            "listing_key",
            "unparsed_address",
            "city",
            "list_price",
            "previous_list_price",
            "price_change_timestamp",
        ),
        limit,
    )

    oh_base = OpenHouse.objects.filter(
        date__gte=today,
        property__list_price__gte=MIN_SALE_PRICE,
        property__lease_amount__isnull=True,
        property__total_actual_rent__isnull=True,
    ).filter(
        # Open houses for active-status homes when available.
        Q(property__standard_status__iexact="Active")
        | Q(property__standard_status__iexact="Coming Soon")
        | Q(property__standard_status__iexact="Pending")
    )
    oh_scope = Q()
    for city in preferred:
        oh_scope |= Q(property__city__istartswith=city)
    if not preferred:
        oh_scope = Q(property__in=Property.objects.filter(_gta_q()))
    open_house_rows: list[dict[str, Any]] = []
    oh_list = list(
        oh_base.filter(oh_scope).select_related("property").order_by("date", "start_time")[:limit]
    )
    if not oh_list and preferred:
        gta_oh = Q(property__in=Property.objects.filter(_gta_q()))
        oh_list = list(
            oh_base.filter(gta_oh).select_related("property").order_by("date", "start_time")[:limit]
        )
    for open_house in oh_list:
        prop = open_house.property
        if not prop:
            continue
        open_house_rows.append(
            {
                "listing_key": prop.listing_key,
                "unparsed_address": prop.unparsed_address,
                "city": prop.city,
                "list_price": prop.list_price,
                "occurred_at": open_house.date,
            }
        )

    sold_rows = scoped_values(
        Property.objects.filter(
            sold_status_q,
            close_price__gt=0,
            close_date__isnull=False,
            # Exclude absurd future close dates that float to the top of -close_date.
            close_date__lte=today,
        ),
        "-close_date",
        ("listing_key", "unparsed_address", "city", "close_price", "close_date"),
        max(limit, 8),
    )

    streams: list[tuple[str, list[dict[str, Any]], str, str]] = [
        ("Just Listed", listed_rows, "original_entry_timestamp", "list_price"),
        ("Price Drop", drop_rows, "price_change_timestamp", "list_price"),
        ("Open House", open_house_rows, "occurred_at", "list_price"),
        ("Just Sold", sold_rows, "close_date", "close_price"),
    ]

    picked: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(event: str, prop: dict[str, Any], *, occurred_at, price: float | None) -> bool:
        key = prop.get("listing_key") or ""
        if not key or key in seen or len(picked) >= limit:
            return False
        seen.add(key)
        picked.append(
            {
                "listing_key": key,
                "event": event,
                "address": (prop.get("unparsed_address") or "").split(",")[0].strip() or key,
                "city": base_city(prop.get("city") or ""),
                "list_price": price,
                "occurred_at": occurred_at.isoformat()
                if hasattr(occurred_at, "isoformat")
                else occurred_at,
                "image_url": None,
            }
        )
        return True

    # Pass 1: one card per event type for variety.
    for event, rows, when_key, price_key in streams:
        if not rows:
            continue
        row = rows[0]
        add(
            event,
            row,
            occurred_at=row.get(when_key) or row.get("occurred_at"),
            price=to_float(row.get(price_key)),
        )

    # Pass 2: round-robin the remaining rows so we always fill to ``limit``.
    indexes = {event: 1 for event, _, _, _ in streams}
    while len(picked) < limit:
        progressed = False
        for event, rows, when_key, price_key in streams:
            idx = indexes[event]
            while idx < len(rows) and len(picked) < limit:
                row = rows[idx]
                idx += 1
                if add(
                    event,
                    row,
                    occurred_at=row.get(when_key) or row.get("occurred_at"),
                    price=to_float(row.get(price_key)),
                ):
                    progressed = True
                    break
            indexes[event] = idx
            if len(picked) >= limit:
                break
        if not progressed:
            break

    photos = _photos(item["listing_key"] for item in picked)
    for item in picked:
        item["image_url"] = photos.get(item["listing_key"])

    return _with_brokerage({"results": picked[:limit], "cities": preferred})
