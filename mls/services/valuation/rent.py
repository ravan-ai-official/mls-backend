"""Monthly rent a home would bring, from homes that were really leased.

Completed TRREB leases (AMPRE) in the same postal area over the last ten
months: same kind of home, whole homes only (no basements or single floors),
within one bedroom. The closest matches by distance, size, bedrooms, baths
and date give a weighted median. Checked 2027-01 against 52 homes that had
just been leased: median error 4%, where the middle of a dozen of the city's
asking rents, which the site used before, was 23% out.
"""
from __future__ import annotations

import logging
import math
import re
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from django.core.cache import cache
from django.utils import timezone

from mls.services.ampre_client import AmpreClientError, fetch_property_page
from mls.services.valuation.client_cma import _date, _f, _positive, home_type_class
from mls.services.valuation.client_cma_data import _locate, _postal
from mls.services.valuation.comps import _parse_living_area

logger = logging.getLogger(__name__)

WINDOW_DAYS = 300
MAX_ROWS = 600
CACHE_SECONDS = 6 * 60 * 60
MIN_LEASES = 5
MAX_LEASES = 12
MIN_SPREAD = 0.06
RENT_BOUNDS = (500.0, 20_000.0)
UNKNOWN_DISTANCE_KM = 3.0
BASIS = "completed_leases"

SELECT = [
    "ListingKey", "ClosePrice", "CloseDate", "BedroomsTotal", "BedroomsAboveGrade", "BathroomsTotalInteger", "LivingAreaRange",
    "PropertySubType", "PostalCode", "StreetNumber", "StreetName", "City", "PortionPropertyLease",
    "DaysOnMarket", "InternetEntireListingDisplayYN",
]


def _leases(fsa: str) -> List[Dict[str, Any]]:
    key = f"valuation-leases:v3:{fsa}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    today = timezone.localdate()
    try:
        rows = fetch_property_page(
            filter_expression=(
                f"startswith(PostalCode,'{fsa}') and StandardStatus eq 'Closed' "
                "and TransactionType eq 'For Lease' and startswith(PropertyType,'Residential') "
                f"and CloseDate ge {(today - timedelta(days=WINDOW_DAYS)).isoformat()} "
                f"and CloseDate le {today.isoformat()}"
            ),
            select_fields=SELECT,
            orderby="CloseDate desc",
            top=MAX_ROWS,
            max_rows=MAX_ROWS,
            timeout=20,
        )
    except AmpreClientError as exc:
        logger.warning("lease comparables failed for %s: %s", fsa, exc)
        return []
    out = []
    for row in rows:
        rent, leased_on = _positive(row.get("ClosePrice")), _date(row.get("CloseDate"))
        portion = row.get("PortionPropertyLease") or []
        if (
            rent is None
            or not RENT_BOUNDS[0] <= rent <= RENT_BOUNDS[1]
            or leased_on is None
            or row.get("InternetEntireListingDisplayYN") is False
            or (portion and "Entire Property" not in portion)
        ):
            continue
        out.append({
            "listing_key": row.get("ListingKey"),
            "rent": rent,
            "leased_on": leased_on.isoformat(),
            "type_class": home_type_class(row.get("PropertySubType")),
            "bedrooms": _f(row.get("BedroomsTotal")),
            "bedrooms_above": _f(row.get("BedroomsAboveGrade")),
            "bathrooms": _positive(row.get("BathroomsTotalInteger")),
            "sqft": _parse_living_area(row),
            "days_to_lease": _f(row.get("DaysOnMarket")),
            "latitude": None,
            "longitude": None,
            "_street_number": row.get("StreetNumber"),
            "_street_name": row.get("StreetName"),
            "_postal_code": row.get("PostalCode"),
        })
    # Places each lease on the map; the distance it writes is ignored here.
    _locate(out, 0.0, 0.0, "", fsa)
    cache.set(key, out, CACHE_SECONDS)
    return out


def _weight(subject: Dict[str, Any], lease: Dict[str, Any], today: date) -> Optional[float]:
    kind, lease_kind = subject.get("type_class"), lease["type_class"]
    if (kind == "condo_apt") != (lease_kind == "condo_apt") or lease_kind in (None, "other"):
        return None
    beds, lease_beds = _f(subject.get("bedrooms_total")), lease["bedrooms"]
    if beds is None or lease_beds is None or abs(beds - lease_beds) > 1:
        return None
    from mls.services.valuation.comps import haversine_km

    distance = UNKNOWN_DISTANCE_KM
    if lease["latitude"] is not None:
        distance = haversine_km(
            float(subject["latitude"]), float(subject["longitude"]), lease["latitude"], lease["longitude"]
        )
    weight = math.exp(-distance / 1.5)
    weight *= 1.0 if lease_kind == kind else 0.6
    weight *= 1.0 if beds == lease_beds else 0.35
    # The total counts a den as a bedroom: "1+1" rents for less than a true two.
    above, lease_above = _f(subject.get("bedrooms_above")), lease["bedrooms_above"]
    if above is not None and lease_above is not None and above != lease_above:
        weight *= 0.4
    sqft = _positive(subject.get("living_area"))
    if sqft and lease["sqft"]:
        weight *= math.exp(-abs(math.log(lease["sqft"] / sqft)) / 0.25)
    baths = _positive(subject.get("bathrooms_total"))
    if baths and lease["bathrooms"]:
        weight *= math.exp(-0.35 * abs(baths - lease["bathrooms"]))
    leased_on = _date(lease["leased_on"]) or today
    return weight * math.exp(-max(0, (today - leased_on).days) / 365)


def _quantile(pairs: List[tuple], share: float) -> float:
    target, seen = share * sum(w for _, w in pairs), 0.0
    for rent, weight in pairs:
        seen += weight
        if seen >= target:
            return rent
    return pairs[-1][0]


FEE_PERIODS = {"monthly": 12, "quarterly": 4, "annually": 1, "yearly": 1}


def yearly_costs(tax: Any, fee: Any, fee_frequency: Any, type_class: Optional[str]) -> Dict[str, Optional[float]]:
    """What the owner pays whoever lives there: property tax and condo fee.

    A cost that should exist but is not known is None, so nobody mistakes a
    missing tax bill for none. Homes without a condo fee have a fee of 0.
    """
    tax, fee = _positive(tax), _positive(fee)
    periods = FEE_PERIODS.get(str(fee_frequency or "monthly").strip().lower())
    if fee is not None:
        fee = round(fee * periods, 2) if periods else None
    elif type_class not in ("condo_apt", "condo_town"):
        fee = 0.0
    return {"property_tax": tax, "condo_fee": fee}


def estimate_rent(subject: Dict[str, Any], today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """{"monthly", "low", "high", "count", "days_to_lease", "basis"}, or None when too few
    similar homes were leased nearby to say."""
    fsa = _postal(subject.get("postal_code"))[:3]
    if subject.get("type_class") in (None, "other") or not re.fullmatch(r"[A-Z][0-9][A-Z]", fsa):
        return None
    today = today or timezone.localdate()
    keep_out = {str(key) for key in subject.get("exclude_keys") or []}
    weighted = []
    for lease in _leases(fsa):
        if str(lease["listing_key"]) in keep_out:
            continue
        weight = _weight(subject, lease, today)
        if weight:
            weighted.append((weight, lease["rent"], lease.get("days_to_lease")))
    weighted = sorted(weighted, key=lambda item: item[:2], reverse=True)[:MAX_LEASES]
    if len(weighted) < MIN_LEASES:
        return None
    pairs = sorted((rent, weight) for weight, rent, _ in weighted)
    monthly = _quantile(pairs, 0.5)
    waits = sorted((days, weight) for weight, _, days in weighted if days is not None and 0 <= days <= 365)
    return {
        "monthly": round(monthly),
        # Never narrower than the estimate's own typical error.
        "low": round(min(_quantile(pairs, 0.1), monthly * (1 - MIN_SPREAD))),
        "high": round(max(_quantile(pairs, 0.9), monthly * (1 + MIN_SPREAD))),
        "count": len(pairs),
        # How long those homes were listed before they were leased.
        "days_to_lease": round(_quantile(waits, 0.5)) if len(waits) >= MIN_LEASES else None,
        "basis": BASIS,
    }
