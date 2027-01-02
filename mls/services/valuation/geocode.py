"""Nominatim geocode helper when a listing has no lat/lng."""

from __future__ import annotations

import logging
import os
import re
from math import cos, hypot, radians
from statistics import median
from typing import TYPE_CHECKING, Optional

import requests
from django.core.cache import cache

if TYPE_CHECKING:
    from mls.models import Property

logger = logging.getLogger(__name__)


def _nominatim_search(query: str) -> tuple[Optional[float], Optional[float]]:
    cleaned = " ".join((query or "").split()).strip()
    if len(cleaned) < 5:
        return None, None

    cache_key = f"valuation-geocode:{cleaned.lower()[:200]}"
    cached = cache.get(cache_key)
    if isinstance(cached, dict):
        try:
            return float(cached["lat"]), float(cached["lng"])
        except (KeyError, TypeError, ValueError):
            pass

    try:
        response = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={
                "q": cleaned,
                "format": "jsonv2",
                "limit": 1,
                "countrycodes": "ca,us",
            },
            headers={
                "User-Agent": os.environ.get(
                    "MAP_GEOCODER_USER_AGENT", "HomeAtlasValuation/1.0"
                ),
                "Accept-Language": "en",
            },
            timeout=8,
        )
        response.raise_for_status()
        rows = response.json()
    except (requests.RequestException, ValueError, TypeError):
        logger.exception("Valuation geocode failed for %r", cleaned)
        return None, None

    if not isinstance(rows, list) or not rows:
        return None, None
    row = rows[0] if isinstance(rows[0], dict) else {}
    try:
        lat = float(row["lat"])
        lng = float(row["lon"])
    except (KeyError, TypeError, ValueError):
        return None, None

    cache.set(cache_key, {"lat": lat, "lng": lng}, 60 * 60 * 24)
    return lat, lng


def geocode_address(
    query: str,
    *,
    city: str | None = None,
    postal_code: str | None = None,
    province: str = "Ontario",
    country: str = "Canada",
) -> tuple[Optional[float], Optional[float]]:
    """Return (lat, lng) for an address, trying postal-aware fallbacks."""
    primary = " ".join((query or "").split()).strip()
    city = (city or "").strip()
    postal = " ".join((postal_code or "").split()).strip().upper()
    province = (province or "").strip()
    country = (country or "").strip()

    candidates: list[str] = []
    if primary:
        candidates.append(primary)
    # Street + city + postal is usually more reliable than a long free-text blob.
    street = primary.split(",")[0].strip() if primary else ""
    compact = ", ".join(
        part for part in (street or primary, city, postal, province, country) if part
    )
    if compact and compact not in candidates:
        candidates.append(compact)
    if street and city:
        short = ", ".join(part for part in (street, city, province, country) if part)
        if short not in candidates:
            candidates.append(short)
    if postal and city:
        postal_only = ", ".join(part for part in (postal, city, province, country) if part)
        if postal_only not in candidates:
            candidates.append(postal_only)

    for candidate in candidates:
        lat, lng = _nominatim_search(candidate)
        if lat is not None and lng is not None:
            return lat, lng
    return None, None


# A listing this far outside where its postal area's homes are is misplaced.
MIN_AREA_KM = 5.0
AREA_SPREAD = 4


def _middle(points) -> tuple[float, float]:
    """The median: one wrongly placed listing cannot move it."""
    return float(median(p[0] for p in points)), float(median(p[1] for p in points))


def _km_between(a, b) -> float:
    north = (float(a[0]) - float(b[0])) * 111.2
    east = (float(a[1]) - float(b[1])) * 111.2 * cos(radians(float(b[0])))
    return hypot(north, east)


# How many of our records to take the middle of; plenty for one postal area.
AREA_SAMPLE = 1500


def approximate_location(
    postal_code: str | None, street_name: str | None = None
) -> tuple[Optional[float], Optional[float], Optional[str]]:
    """(lat, lng, how) of a home no map knows, from our other listings.

    New streets are on no map for months, but homes around them are in our
    records: the same postal code ("postal_code"), the same street ("street"),
    or the same postal area ("area", good to a few kilometres). Only for
    finding comparables; never store it or show it as the home's own place.
    """
    from mls.models import Property

    code = re.sub(r"[^A-Z0-9]", "", str(postal_code or "").upper())
    fsa = code[:3]
    if not re.fullmatch(r"[A-Z][0-9][A-Z]", fsa):
        return None, None, None
    placed = Property.objects.filter(latitude__isnull=False, longitude__isnull=False)
    steps = []
    if len(code) == 6:
        steps.append(("postal_code", placed.filter(postal_code__in=[f"{fsa} {code[3:]}", code])))
    street = (street_name or "").strip()
    if street:
        steps.append(("street", placed.filter(postal_code__startswith=fsa, street_name__iexact=street)))
    if len(code) == 6:
        # One character short: a handful of neighbouring blocks.
        steps.append(("area", placed.filter(postal_code__startswith=f"{fsa} {code[3:5]}")))
    area = list(placed.filter(postal_code__startswith=fsa).values_list("latitude", "longitude")[:AREA_SAMPLE])
    if not area:
        return None, None, None
    # A closer step may rest on one listing, and that one can be pinned in the
    # wrong part of the city: only points the postal area agrees with count.
    centre = _middle(area)
    reach = max(MIN_AREA_KM, AREA_SPREAD * median(_km_between(point, centre) for point in area))
    for how, rows in steps:
        points = [
            point
            for point in rows.values_list("latitude", "longitude")[:AREA_SAMPLE]
            if _km_between(point, centre) <= reach
        ]
        if points:
            return (*_middle(points), how)
    return (*centre, "area")


GEOCODE_MISS_SECONDS = 24 * 60 * 60


def ensure_property_coordinates(p: "Property") -> tuple[Optional[float], Optional[float]]:
    """Return stored coords, or geocode + persist so detail/schools/valuation share one location.

    Property detail and the schools tab read ``latitude``/``longitude`` from the
    listing payload. Valuation used to geocode on the side, so Network could show
    coords on an estimate request while the property page still said location was
    missing. Filling here keeps those surfaces aligned.
    """
    lat = float(p.latitude) if p.latitude is not None else None
    lng = float(p.longitude) if p.longitude is not None else None
    if lat is not None and lng is not None:
        return lat, lng

    from mls.services.display_rules import hides_address

    if hides_address(p):  # the seller does not allow a pin
        return None, None

    # A listing no address form finds is not asked about again for a day:
    # each attempt is up to 4 Nominatim calls of 8 s.
    miss_key = f"geocode-miss:{p.pk}" if p.pk else None
    if miss_key and cache.get(miss_key):
        return None, None
    geo_lat, geo_lng = geocode_address(
        p.unparsed_address or "",
        city=p.city or "",
        postal_code=p.postal_code or "",
    )
    if geo_lat is None or geo_lng is None:
        if miss_key:
            cache.set(miss_key, 1, GEOCODE_MISS_SECONDS)
        return None, None

    from mls.models import Property

    Property.objects.filter(pk=p.pk).update(latitude=geo_lat, longitude=geo_lng)
    p.latitude = geo_lat
    p.longitude = geo_lng
    return geo_lat, geo_lng
