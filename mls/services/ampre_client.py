"""Thin OData client for the AMPRE (TRREB) feed used for sold data.

The AMPRE feed carries closed/sold listings with ``CloseDate`` and
``ClosePrice`` fields that DDF does not expose. It is queried directly
(no local mirror) and each query is short-cached to avoid hammering
the upstream on repeated dashboard views.
"""
from __future__ import annotations

import logging
from typing import Any, Iterable
from urllib.parse import quote

import requests
from django.conf import settings


logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 30
# Raised so --full AMPRE sync can pull large per-city Closed histories
# (1000 rows/page × 100 pages = 100k rows/query family).
MAX_PAGES_SAFETY = 100

# "$" stays literal so the OData system options read as $filter/$top/$select.
_SAFE_KEY_CHARS = "$"
# OData expression punctuation is left as-is; only spaces and the like are
# escaped. Single quotes in particular must survive, since string literals in
# a filter are quoted ('Toronto') and callers already double any embedded ones.
_SAFE_VALUE_CHARS = "$,()'"


class AmpreClientError(RuntimeError):
    """Raised when the AMPRE API returns an unrecoverable error."""


def _headers() -> dict[str, str]:
    token = getattr(settings, "AMPRE_ODATA_BEARER_TOKEN", "") or ""
    if not token:
        raise AmpreClientError("AMPRE_ODATA_BEARER_TOKEN is not configured.")
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        # Cloudflare on query.ampre.ca rejects bare Python UA signatures.
        "User-Agent": (
            "Mozilla/5.0 (compatible; HomeAtlas/1.0; +https://homeatlas.ca)"
        ),
    }


def _base_url() -> str:
    return getattr(settings, "AMPRE_ODATA_BASE_URL", "https://query.ampre.ca/odata").rstrip("/")


def fetch_property_page(
    filter_expression: str | None = None,
    select_fields: Iterable[str] | None = None,
    orderby: str | None = None,
    top: int = 500,
    max_rows: int | None = None,
    timeout: float | None = None,
    progress_callback=None,
    skip: int | None = None,
    raw: bool = False,
) -> list[dict[str, Any]]:
    """Fetch AMPRE Property rows and return the combined ``value`` arrays.

    Rows with an address come back with the sellers' display permissions
    applied (mls/services/display_rules.py). ``raw`` skips that, for callers
    that save the rows: the rules are then applied to the saved listing.

    ``top`` is the page size, capped at 1000 by AMPRE. ``max_rows`` is the
    total the caller wants across pages; it defaults to ``top``, so a plain
    ``top=5`` probe costs exactly one request. Pagination follows
    ``@odata.nextLink`` until the budget is met or ``MAX_PAGES_SAFETY`` pages.
    """
    select_fields = list(select_fields or [])
    redact = not raw and (not select_fields or "UnparsedAddress" in select_fields)
    if redact and select_fields:
        select_fields = list(dict.fromkeys(
            [*select_fields, "InternetAddressDisplayYN", "InternetEntireListingDisplayYN"]
        ))
    requested_top = min(int(top or 500), 1000)
    row_budget = max(int(max_rows), 1) if max_rows else requested_top
    request_timeout = DEFAULT_TIMEOUT_SECONDS if timeout is None else float(timeout)
    params: dict[str, Any] = {"$top": requested_top}
    if filter_expression:
        params["$filter"] = filter_expression
    if select_fields:
        params["$select"] = ",".join(select_fields)
    if orderby:
        params["$orderby"] = orderby
    if skip:
        params["$skip"] = int(skip)

    # AMPRE's OData parser does not decode "+" as a space, which is how
    # requests encodes spaces when it builds a query string from `params`.
    # "City+eq+'Toronto'" therefore reaches the server as one meaningless
    # token and comes back as HTTP 400 "The types 'Edm.Boolean' and
    # 'Edm.String' are not compatible" -- an error about our syntax, not
    # about the data, which made it look like the upstream was down.
    # Encoding the query ourselves with quote() emits %20 instead.
    query = "&".join(
        quote(str(key), safe=_SAFE_KEY_CHARS)
        + "="
        + quote(str(value), safe=_SAFE_VALUE_CHARS)
        for key, value in params.items()
    )
    # The first URL carries the query above; every @odata.nextLink is already
    # a fully formed absolute URL, so no request here passes `params`.
    url = f"{_base_url()}/Property?{query}"
    all_rows: list[dict[str, Any]] = []
    pages = 0

    while url and pages < MAX_PAGES_SAFETY:
        try:
            response = requests.get(
                url,
                headers=_headers(),
                timeout=request_timeout,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.warning("AMPRE Property fetch failed: %s", exc)
            raise AmpreClientError(str(exc)) from exc

        data = response.json() or {}
        page_rows = data.get("value") or []
        all_rows.extend(page_rows)
        url = data.get("@odata.nextLink")
        pages += 1

        if progress_callback:
            progress_callback(
                f"  fetched page {pages}: +{len(page_rows):,} "
                f"(total {len(all_rows):,})"
            )

        # Stop at the caller's budget. AMPRE returns a nextLink on every page,
        # so without this the loop always ran to MAX_PAGES_SAFETY: a top=3
        # probe pulled 50 pages, and the GTA scope took long enough to time
        # the request out. This was invisible while every query 400'd.
        if len(all_rows) >= row_budget:
            del all_rows[row_budget:]
            break

    if redact:
        from mls.services.display_rules import redact_feed_rows

        return redact_feed_rows(all_rows)
    return all_rows


def fetch_property_count(filter_expression: str, timeout: float | None = None) -> int:
    """How many AMPRE Property rows match, without fetching any (``$count``)."""
    query = "&".join(
        quote(key, safe=_SAFE_KEY_CHARS) + "=" + quote(value, safe=_SAFE_VALUE_CHARS)
        for key, value in (("$filter", filter_expression), ("$top", "0"), ("$count", "true"))
    )
    try:
        response = requests.get(
            f"{_base_url()}/Property?{query}",
            headers=_headers(),
            timeout=DEFAULT_TIMEOUT_SECONDS if timeout is None else float(timeout),
        )
        response.raise_for_status()
        count = (response.json() or {}).get("@odata.count")
    except (requests.RequestException, ValueError) as exc:
        logger.warning("AMPRE Property count failed: %s", exc)
        raise AmpreClientError(str(exc)) from exc
    if not isinstance(count, int):
        raise AmpreClientError("AMPRE did not return a count.")
    return count


def fetch_media_page(
    filter_expression: str | None = None,
    select_fields: Iterable[str] | None = None,
    orderby: str | None = None,
    top: int = 200,
    max_rows: int | None = None,
) -> list[dict[str, Any]]:
    """Fetch AMPRE ``Media`` rows (photo URLs for a ListingKey / ResourceRecordKey).

    Same pagination / encoding rules as :func:`fetch_property_page`. Used to
    refresh gallery URLs when DDF CDN links 404 but AMPRE still hosts the
    images on ``trreb-image.ampre.ca``.
    """
    requested_top = min(int(top or 200), 1000)
    row_budget = max(int(max_rows), 1) if max_rows else requested_top
    params: dict[str, Any] = {"$top": requested_top}
    if filter_expression:
        params["$filter"] = filter_expression
    if select_fields:
        params["$select"] = ",".join(select_fields)
    if orderby:
        params["$orderby"] = orderby

    query = "&".join(
        quote(str(key), safe=_SAFE_KEY_CHARS)
        + "="
        + quote(str(value), safe=_SAFE_VALUE_CHARS)
        for key, value in params.items()
    )
    url = f"{_base_url()}/Media?{query}"
    all_rows: list[dict[str, Any]] = []
    pages = 0

    while url and pages < MAX_PAGES_SAFETY:
        try:
            response = requests.get(
                url,
                headers=_headers(),
                timeout=DEFAULT_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            data = response.json() or {}
        except (requests.RequestException, ValueError) as exc:
            # ValueError covers JSONDecodeError from truncated AMPRE bodies.
            logger.warning("AMPRE Media fetch failed: %s", exc)
            raise AmpreClientError(str(exc)) from exc

        all_rows.extend(data.get("value") or [])
        url = data.get("@odata.nextLink")
        pages += 1

        if len(all_rows) >= row_budget:
            del all_rows[row_budget:]
            break

    return all_rows


def fetch_rooms_page(
    filter_expression: str | None = None,
    select_fields: Iterable[str] | None = None,
    orderby: str | None = None,
    top: int = 100,
    max_rows: int | None = None,
) -> list[dict[str, Any]]:
    """Fetch AMPRE ``PropertyRooms`` rows for a listing.

    Same pagination / encoding rules as :func:`fetch_media_page`. Used to
    backfill the Rooms table when DDF omitted nested ``Rooms`` but TRREB
    still has dimensions on PropertyRooms.
    """
    requested_top = min(int(top or 100), 1000)
    row_budget = max(int(max_rows), 1) if max_rows else requested_top
    params: dict[str, Any] = {"$top": requested_top}
    if filter_expression:
        params["$filter"] = filter_expression
    if select_fields:
        params["$select"] = ",".join(select_fields)
    if orderby:
        params["$orderby"] = orderby

    query = "&".join(
        quote(str(key), safe=_SAFE_KEY_CHARS)
        + "="
        + quote(str(value), safe=_SAFE_VALUE_CHARS)
        for key, value in params.items()
    )
    # Amplify maps Property.Rooms → PropertyRooms entity set.
    url = f"{_base_url()}/PropertyRooms?{query}"
    all_rows: list[dict[str, Any]] = []
    pages = 0

    while url and pages < MAX_PAGES_SAFETY:
        try:
            response = requests.get(
                url,
                headers=_headers(),
                timeout=DEFAULT_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            data = response.json() or {}
        except (requests.RequestException, ValueError) as exc:
            logger.warning("AMPRE PropertyRooms fetch failed: %s", exc)
            raise AmpreClientError(str(exc)) from exc

        all_rows.extend(data.get("value") or [])
        url = data.get("@odata.nextLink")
        pages += 1

        if len(all_rows) >= row_budget:
            del all_rows[row_budget:]
            break

    return all_rows
