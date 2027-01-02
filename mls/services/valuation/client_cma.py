"""
Home evaluation and sold-comparables model (client specification, 2026-12).

The pipeline, step by step as the client wrote it:

1. Subject: location, property type, beds, baths, interior sqft, lot size,
   year built, parking, sale history.
2. Comparables: completed sales only (no asking prices). Exact property type
   throughout. Start within 1 km / 6 months, beds and baths within 1,
   interior area within 20%, similar lot; widen to 2 km, 5 km, 12 months,
   then relax beds/baths/size until 5 comparables are found. Use 5-10.
3. Market movement: each sale price × (current index / index at sale), the
   index being the local monthly median sold price (3-month smoothed).
4. Feature adjustments: (subject − comparable) × a locally calibrated rate
   for size, bedrooms, bathrooms, lot and parking ("other"). Rates come from
   a regression on nearby same-type sales when there are enough of them
   (joint estimation avoids double counting size and bedrooms), else bounded
   defaults. Superior comparables are adjusted down, inferior ones up.
5. Similarity: 25% distance, 20% type, 20% sqft, 10% beds, 10% baths,
   10% lot, 5% recency. Distance and recency decay exponentially.
6. Comparable value: similarity-weighted average of adjusted prices, blended
   70:30 with the weighted adjusted $/sqft × subject sqft. When the property
   tax is known, 40% of it comes from nearby same-type sales' price-to-tax
   ratio × the subject's tax: within one municipality tax follows assessed
   value, so it sees what size and room counts cannot. Calibrated 2027-01 on
   homes that had just sold.
7. Historical value: previous purchase × index growth (or compounded annual
   growth when the purchase predates the index).
8. Final: 80% comparable value + 20% historical value (comparables alone
   when there is no usable purchase history).
9. Range: ± an uncertainty margin from the spread of the adjusted prices,
   the number of comparables and how similar they are.
10. Output: every figure above, per comparable and in summary.

The ratios (80:20, 70:30), decay constants and margin floor are initial
values to be calibrated against real outcomes; ``manage.py
valuation_backtest`` measures the error on recent sales.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date
from statistics import median
from typing import Any, Dict, Iterable, List, Optional, Tuple

from django.conf import settings
from django.utils import timezone

from mls.services.query_helpers import city_base_name

# --------------------------------------------------------------------------
# Parameters (initial values; calibrate with valuation_backtest)
# --------------------------------------------------------------------------

WEIGHTS: Dict[str, float] = {
    "distance": 0.25,
    "type": 0.20,
    "sqft": 0.20,
    "bedrooms": 0.10,
    "bathrooms": 0.10,
    "lot": 0.10,
    "recency": 0.05,
}
DISTANCE_DECAY_KM = 1.5  # λ in M = e^(−d/λ)
RECENCY_DECAY_MONTHS = 6.0  # τ in M = e^(−t/τ)
MISSING_MATCH = 0.5  # comparable lacks a value the subject has

# (radius_km, months, beds_tol, baths_tol, sqft_tol, lot_tol); None = not checked.
SEARCH_PASSES: List[Tuple[float, int, Optional[int], Optional[int], Optional[float], Optional[float]]] = [
    (1.0, 6, 1, 1, 0.20, 0.30),
    (2.0, 6, 1, 1, 0.20, 0.30),
    (5.0, 6, 1, 1, 0.20, 0.30),
    (5.0, 12, 1, 1, 0.20, 0.30),
    (5.0, 12, 2, 2, 0.30, 0.50),
    (5.0, 12, None, None, 0.45, None),
]
TARGET_MIN = 5
TARGET_MAX = 10
MIN_FOR_ESTIMATE = 3

COMPS_WEIGHT = 0.80
HISTORICAL_WEIGHT = 0.20
ADJUSTED_WEIGHT = 0.70
PPSF_WEIGHT = 0.30
TAX_WEIGHT = 0.40
TAX_MAX_SALES = 15
TAX_RATIO_BOUNDS = (0.4, 2.5)  # subject tax / comparable tax; beyond this it is another kind of home
MIN_TAX = 300.0
# The two methods this far apart: on 9 such sales the median error was 28%.
TAX_DISAGREEMENT = 0.35
# A range narrower than the model's real error misleads. Floors per confidence
# band, from the same check against completed sales.
CONFIDENCE_MARGIN = {"high": 0.12, "medium": 0.18, "low": 0.25}
MAX_NET_ADJUSTMENT = 0.25  # of the market-adjusted price
INDEX_FACTOR_BOUNDS = (0.85, 1.15)
HISTORICAL_MAX_DEVIATION = 0.40  # vs the comparable value; beyond this it is unreliable
SAME_SALE_DAYS = 120
MIN_PRICE, MAX_PRICE = 50_000.0, 50_000_000.0
REGRESSION_MIN_SALES = 12

SQFT_PER_ACRE = 43_560.0
SQFT_PER_SQM = 10.7639
FEET_PER_METRE = 3.28084


def margin_floor() -> float:
    return float(getattr(settings, "VALUATION_UNCERTAINTY_FLOOR", 0.04))


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def _f(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positive(value: Any) -> Optional[float]:
    number = _f(value)
    return number if number is not None and number > 0 else None


def _date(value: Any) -> Optional[date]:
    if isinstance(value, date):
        return value
    text = str(value or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _weighted_mean(pairs: Iterable[Tuple[float, float]]) -> Optional[float]:
    total = weight = 0.0
    for value, w in pairs:
        total += value * w
        weight += w
    return total / weight if weight > 0 else None


def _round(value: Optional[float], digits: int = 2) -> Optional[float]:
    return None if value is None else round(value, digits)


# --------------------------------------------------------------------------
# Property type
# --------------------------------------------------------------------------

TYPE_LABELS = {
    "detached": "Detached",
    "semi": "Semi-detached",
    "townhouse": "Freehold townhouse",
    "condo_town": "Condo townhouse",
    "condo_apt": "Condo apartment",
    "link": "Link",
    "multiplex": "Duplex / multiplex",
    "rural": "Rural residential",
    "other": "Other",
}

# AMPRE PropertySubType values per class, for the sold query.
AMPRE_SUBTYPES = {
    "detached": ["Detached"],
    "semi": ["Semi-Detached"],
    "townhouse": ["Att/Row/Townhouse"],
    "condo_town": ["Condo Townhouse", "Common Element Condo"],
    "condo_apt": ["Condo Apartment", "Co-op Apartment", "Co-Ownership Apartment"],
    "link": ["Link"],
    "multiplex": ["Duplex", "Triplex", "Fourplex", "Multiplex"],
    "rural": ["Rural Residential"],
}


# Listings the home model has no business pricing.
NOT_A_HOME = (
    "vacant", "land", "farm", "agricultur", "parking", "locker", "commercial", "business",
    "retail", "office", "industrial", "investment", "store", "institution", "hospitality",
)


def home_type_class(
    sub_type: Any = None,
    structure_type: Any = None,
    attached: Any = None,
    style: Any = None,
) -> Optional[str]:
    """One comparable class from TRREB (AMPRE) or CREA DDF labels.

    DDF labels almost every home "Single Family", so its StructureType and
    attached flag decide (House + detached / attached, Apartment, Row).
    """
    text = " ".join(str(v or "") for v in (sub_type, style)).lower()
    structure = str(structure_type or "").lower()
    if "condo" in text and ("town" in text or "row" in text or "common element" in text):
        return "condo_town"
    if any(word in text for word in ("condo apt", "condo apartment", "co-op", "coop", "co-ownership")):
        return "condo_apt"
    if "detached condo" in text:
        return "detached"
    if "semi" in text:
        return "semi"
    if "link" in text:
        return "link"
    if any(word in text for word in ("att/row", "townhouse", "townhome", "row house", "row/town")):
        return "townhouse"
    if any(word in text for word in ("duplex", "triplex", "fourplex", "multiplex")):
        return "multiplex"
    if "rural" in text:
        return "rural"
    # The listing's type only: styles say "2-Storey", which is no store.
    if any(word in str(sub_type or "").lower() for word in NOT_A_HOME) or "mobile" in structure:
        return "other"
    if "detached" in text:
        return "detached"
    if structure:
        if "apartment" in structure:
            return "condo_apt"
        if "row" in structure or "town" in structure:
            return "townhouse"
        if "duplex" in structure or "plex" in structure:
            return "multiplex"
        if "house" in structure:
            return "semi" if attached is True else "detached"
    if "multi-family" in text or "multi family" in text or "multi-family" in structure:
        return "multiplex"
    if "condo" in text or "apartment" in text:
        return "condo_apt"
    return None


def listing_type_class(prop: Any) -> Optional[str]:
    """The comparable class of one of our listings.

    TRREB's own type decides when it names a kind of home. CREA calls nearly
    everything "Single Family", and its StructureType misses condo townhouses:
    they were valued against freehold or even detached homes.
    """
    board = home_type_class(getattr(prop, "board_property_type", None))
    if board not in (None, "other", "rural"):
        return board
    own = home_type_class(
        prop.property_sub_type,
        prop.structure_type,
        prop.property_attached_yn,
        prop.architectural_style,
    )
    return own or board or HOME_TYPE_CLASSES.get(getattr(prop, "home_type", None) or "")


# The site's own home type (listing_classify), when neither feed names one.
HOME_TYPE_CLASSES = {
    "detached": "detached",
    "semi": "semi",
    "townhouse": "townhouse",
    "condo": "condo_apt",
    "multiplex": "multiplex",
    "commercial": "other",
    "land": "other",
    "other": "other",
}


def has_land(type_class: Optional[str]) -> bool:
    """Condos own no lot of their own; a lot adjustment means nothing for them."""
    return type_class not in ("condo_apt", "condo_town")


# --------------------------------------------------------------------------
# Lot size
# --------------------------------------------------------------------------


def lot_sqft(
    *,
    frontage: Any = None,
    depth: Any = None,
    frontage_units: Any = None,
    area: Any = None,
    area_units: Any = None,
    area_units_known: bool = True,
) -> Optional[float]:
    """Lot area in square feet, or None when it cannot be read reliably."""
    width, length = _positive(frontage), _positive(depth)
    if width and length:
        if str(frontage_units or "").lower().startswith("met"):
            width, length = width * FEET_PER_METRE, length * FEET_PER_METRE
        value = width * length
        return value if 400 <= value <= 100 * SQFT_PER_ACRE else None
    size = _positive(area)
    if size is None:
        return None
    units = str(area_units or "").lower()
    if "acre" in units:
        return size * SQFT_PER_ACRE
    if "hect" in units:
        return size * 107_639.0
    if "met" in units or "m2" in units or "sqm" in units:
        return size * SQFT_PER_SQM
    if "feet" in units or "ft" in units:
        return size if size >= 400 else None
    if not area_units_known and size < 50:
        # Unlabelled tiny numbers are acres in practice; anything else is ambiguous.
        return size * SQFT_PER_ACRE
    return None


# --------------------------------------------------------------------------
# Local price index (step 3)
# --------------------------------------------------------------------------


@dataclass
class PriceIndex:
    by_month: Dict[str, float]
    current: Optional[float]
    current_month: Optional[str]
    source: Optional[str]
    movement_12m: Optional[float]  # fraction
    annual_rate: Optional[float] = None  # measured year-over-year change, fraction

    @property
    def available(self) -> bool:
        if self.annual_rate is not None:
            return True
        return self.current is not None and len(self.by_month) >= 4

    def factor(self, sold_on: Optional[date], today: Optional[date] = None) -> Tuple[float, Optional[float]]:
        """(I_current / I_sale clamped, I_sale). 1.0 when the index cannot say."""
        if self.annual_rate is not None and sold_on is not None:
            years = max(0.0, ((today or timezone.localdate()) - sold_on).days / 365.25)
            low, high = INDEX_FACTOR_BOUNDS
            return max(low, min(high, (1.0 + self.annual_rate) ** years)), None
        if not self.available or sold_on is None:
            return 1.0, None
        key = f"{sold_on.year:04d}-{sold_on.month:02d}"
        months = sorted(self.by_month)
        if key not in self.by_month:
            earlier = [m for m in months if m <= key]
            key = earlier[-1] if earlier else months[0]
        at_sale = self.by_month.get(key)
        if not at_sale or not self.current:
            return 1.0, None
        low, high = INDEX_FACTOR_BOUNDS
        return max(low, min(high, self.current / at_sale)), at_sale


def build_price_index(trend: Optional[Dict[str, Any]]) -> PriceIndex:
    """The local index: the measured year-over-year change when the trend has
    one (``annual_change``; None means it could not be measured, so sales are
    not adjusted), else the monthly median sold price smoothed over three
    months. Monthly medians of a small area jump by tens of percent with the
    mix of homes sold, which moved estimates at random."""
    if trend and "annual_change" in trend:
        rate = _f(trend.get("annual_change"))
        return PriceIndex({}, None, None, trend.get("annual_source"), rate, rate)
    series = [
        (str(point.get("month"))[:7], _positive(point.get("median_sold_price")))
        for point in (trend or {}).get("series") or []
        if isinstance(point, dict) and point.get("month")
    ]
    series = sorted((month, price) for month, price in series if price)
    if not series:
        return PriceIndex({}, None, None, (trend or {}).get("source"), None)
    smoothed: Dict[str, float] = {}
    prices = [price for _, price in series]
    for i, (month, _) in enumerate(series):
        window = prices[max(0, i - 1): i + 2]
        smoothed[month] = median(window)
    last_month = series[-1][0]
    current = median(prices[-3:])
    first = smoothed[series[0][0]]
    movement = (current / first - 1.0) if first else None
    return PriceIndex(smoothed, current, last_month, (trend or {}).get("source"), movement)


# --------------------------------------------------------------------------
# Comparable search (sold-comparables steps 2-3)
# --------------------------------------------------------------------------


def months_between(earlier: Optional[date], later: date) -> Optional[float]:
    if earlier is None:
        return None
    return max(0.0, (later - earlier).days / 30.4375)


def _within(subject_value: Optional[float], comp_value: Optional[float], tolerance: Optional[float]) -> bool:
    if tolerance is None or subject_value is None or comp_value is None:
        return True
    return abs(comp_value - subject_value) <= subject_value * tolerance


def _count_within(subject_value: Optional[float], comp_value: Optional[float], tolerance: Optional[int]) -> bool:
    if tolerance is None or subject_value is None or comp_value is None:
        return True
    return abs(comp_value - subject_value) <= tolerance


def clean_candidates(candidates: List[Dict[str, Any]], today: date) -> List[Dict[str, Any]]:
    """Completed sales only, deduplicated, without unusable records."""
    seen_keys: set = set()
    seen_sales: Dict[Tuple[str, int], List[date]] = {}
    out: List[Dict[str, Any]] = []
    for comp in candidates:
        if comp.get("source") != "sold":
            continue  # asking prices never enter the sold set
        price = _positive(comp.get("close_price"))
        sold_on = _date(comp.get("event_date"))
        if price is None or not (MIN_PRICE <= price <= MAX_PRICE) or sold_on is None or sold_on > today:
            continue
        key = comp.get("listing_key")
        address = re.sub(r"[^a-z0-9]", "", str(comp.get("unparsed_address") or "").lower())
        # Both feeds can carry one sale, dated by its offer in one and by its
        # completion in the other: same home, same price, weeks apart.
        sale_id = (address, round(price))
        repeated = any(abs((sold_on - other).days) <= SAME_SALE_DAYS for other in seen_sales.get(sale_id, []))
        if (key and key in seen_keys) or (address and repeated):
            continue
        if key:
            seen_keys.add(key)
        if address:
            seen_sales.setdefault(sale_id, []).append(sold_on)
        row = dict(comp)
        sqft = _positive(row.get("living_area"))
        row["living_area"] = sqft if sqft and 250 <= sqft <= 20_000 else None
        beds = _f(row.get("bedrooms_total"))
        row["bedrooms_total"] = beds if beds is not None and 0 <= beds <= 15 else None
        baths = _f(row.get("bathrooms_total_integer"))
        row["bathrooms_total_integer"] = baths if baths is not None and 0 < baths <= 15 else None
        row["_sold_on"] = sold_on
        row["_price"] = price
        out.append(row)
    return out


def _distance_ok(comp: Dict[str, Any], radius_km: float) -> bool:
    if comp.get("latitude") is not None and comp.get("longitude") is not None:
        return (comp.get("distance_km") or 0) <= radius_km
    # Unmeasured distance (same-city placeholder) only once the search is wide.
    return radius_km >= 5.0


def search_comparables(
    subject: Dict[str, Any],
    candidates: List[Dict[str, Any]],
    today: date,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Progressive search; returns (comparables, how they were found)."""
    sub_type = subject.get("type_class")
    sub_sqft = _positive(subject.get("living_area"))
    sub_beds = _f(subject.get("bedrooms_total"))
    sub_baths = _f(subject.get("bathrooms_total"))
    sub_lot = _positive(subject.get("lot_sqft")) if has_land(sub_type) else None

    def matches(comp: Dict[str, Any], pass_: Tuple, exact_type: bool) -> bool:
        radius, months, beds_tol, baths_tol, sqft_tol, lot_tol = pass_
        if exact_type and sub_type and comp.get("type_class") != sub_type:
            return False
        age = months_between(comp["_sold_on"], today)
        if age is None or age > months:
            return False
        if not _distance_ok(comp, radius):
            return False
        return (
            _count_within(sub_beds, _f(comp.get("bedrooms_total")), beds_tol)
            and _count_within(sub_baths, _f(comp.get("bathrooms_total_integer")), baths_tol)
            and _within(sub_sqft, _positive(comp.get("living_area")), sqft_tol)
            and _within(sub_lot, _positive(comp.get("lot_sqft")), lot_tol)
        )

    best: List[Dict[str, Any]] = []
    used: Dict[str, Any] = {}
    for number, pass_ in enumerate(SEARCH_PASSES, start=1):
        found = [comp for comp in candidates if matches(comp, pass_, exact_type=True)]
        if len(found) > len(best):
            best, used = found, {"pass": number, "radius_km": pass_[0], "months": pass_[1], "mixed_types": False}
        if len(found) >= TARGET_MIN:
            best, used = found, {"pass": number, "radius_km": pass_[0], "months": pass_[1], "mixed_types": False}
            break
    if len(best) < MIN_FOR_ESTIMATE and sub_type:
        # Last resort: other property types nearby, scored low on type.
        wide = SEARCH_PASSES[-1]
        found = [comp for comp in candidates if matches(comp, wide, exact_type=False)]
        if len(found) > len(best):
            best = found
            used = {"pass": len(SEARCH_PASSES) + 1, "radius_km": wide[0], "months": wide[1], "mixed_types": True}
    if not used:
        used = {"pass": None, "radius_km": None, "months": None, "mixed_types": False}
    used["relaxed"] = bool(used.get("pass") and used["pass"] > 1)
    return best, used


# --------------------------------------------------------------------------
# Similarity (home evaluation step 5 / sold-comparables step 4)
# --------------------------------------------------------------------------


def _ratio_match(subject_value: Optional[float], comp_value: Optional[float]) -> Optional[float]:
    if subject_value is None or subject_value <= 0:
        return None  # factor dropped: nothing to compare against
    if comp_value is None:
        return MISSING_MATCH
    return max(0.0, 1.0 - abs(subject_value - comp_value) / subject_value)


def similarity(subject: Dict[str, Any], comp: Dict[str, Any], today: date) -> Tuple[float, Dict[str, Optional[float]]]:
    """S = Σ Wᵢ·Mᵢ over the factors the subject has (weights renormalised)."""
    sub_type = subject.get("type_class")
    distance = _f(comp.get("distance_km"))
    measured = comp.get("latitude") is not None and comp.get("longitude") is not None
    if measured and distance is not None:
        distance_match = math.exp(-distance / DISTANCE_DECAY_KM)
    elif (comp.get("city_region") or "").strip().lower() == (subject.get("city_region") or "").strip().lower() != "":
        distance_match = MISSING_MATCH  # same community, exact spot unknown
    else:
        distance_match = math.exp(-4.0 / DISTANCE_DECAY_KM)  # same city, unknown spot
    age = months_between(comp.get("_sold_on"), today)
    match: Dict[str, Optional[float]] = {
        "distance": distance_match,
        "type": (1.0 if comp.get("type_class") == sub_type else 0.3) if sub_type else None,
        "sqft": _ratio_match(_positive(subject.get("living_area")), _positive(comp.get("living_area"))),
        "bedrooms": _ratio_match(_f(subject.get("bedrooms_total")), _f(comp.get("bedrooms_total"))),
        "bathrooms": _ratio_match(_f(subject.get("bathrooms_total")), _f(comp.get("bathrooms_total_integer"))),
        "lot": (
            _ratio_match(_positive(subject.get("lot_sqft")), _positive(comp.get("lot_sqft")))
            if has_land(sub_type)
            else None
        ),
        "recency": math.exp(-age / RECENCY_DECAY_MONTHS) if age is not None else MISSING_MATCH,
    }
    used = {name: value for name, value in match.items() if value is not None}
    weight = sum(WEIGHTS[name] for name in used)
    score = sum(WEIGHTS[name] * value for name, value in used.items()) / weight if weight else 0.0
    return score, {name: _round(value, 4) for name, value in match.items()}


# --------------------------------------------------------------------------
# Local adjustment rates (home evaluation step 4)
# --------------------------------------------------------------------------


def _bounds(median_price: float, median_ppsf: Optional[float]) -> Dict[str, Tuple[float, float]]:
    ppsf = median_ppsf or 0.0
    return {
        "sqft": (0.25 * ppsf, 0.75 * ppsf),
        "bedrooms": (0.0, 0.04 * median_price),
        "bathrooms": (0.0, 0.03 * median_price),
        "lot": (0.0, 0.15 * ppsf),
        "parking": (0.0, 0.02 * median_price),
    }


def _defaults(median_price: float, median_ppsf: Optional[float], have_sqft: bool) -> Dict[str, float]:
    ppsf = median_ppsf or 0.0
    return {
        "sqft": 0.5 * ppsf,
        # With a size adjustment in place, a bedroom adds less on its own.
        "bedrooms": (0.015 if have_sqft else 0.03) * median_price,
        "bathrooms": 0.015 * median_price,
        "lot": 0.08 * ppsf,
        "parking": 0.01 * median_price,
    }


def calibrate_rates(subject: Dict[str, Any], pool: List[Dict[str, Any]]) -> Dict[str, Any]:
    """$ per unit of each feature, estimated from nearby same-type sales.

    A joint (ridge) regression of market-adjusted price on size, bedrooms,
    bathrooms, lot and parking gives each feature's contribution *holding the
    others fixed*, so a bigger home's extra bedroom is not paid for twice.
    Results are bounded to sensible shares of the local price; too few sales
    fall back to the bounded defaults.
    """
    prices = [row["_current"] for row in pool if row.get("_current")]
    ppsfs = [row["_current"] / row["living_area"] for row in pool if row.get("_current") and row.get("living_area")]
    median_price = median(prices) if prices else 0.0
    median_ppsf = median(ppsfs) if ppsfs else None
    have_sqft = bool(_positive(subject.get("living_area")))
    bounds = _bounds(median_price, median_ppsf)
    rates = _defaults(median_price, median_ppsf, have_sqft)
    basis = "default"
    sample = 0

    use_lot = has_land(subject.get("type_class"))
    features = ["sqft", "bedrooms", "bathrooms", "parking"] + (["lot"] if use_lot else [])
    source = {
        "sqft": "living_area",
        "bedrooms": "bedrooms_total",
        "bathrooms": "bathrooms_total_integer",
        "parking": "parking_total",
        "lot": "lot_sqft",
    }
    rows = [
        row
        for row in pool
        if row.get("_current") and all(_f(row.get(source[name])) is not None for name in features)
    ]
    if use_lot and len(rows) < REGRESSION_MIN_SALES:
        features.remove("lot")
        rows = [
            row
            for row in pool
            if row.get("_current") and all(_f(row.get(source[name])) is not None for name in features)
        ]
    if len(rows) >= REGRESSION_MIN_SALES and median_price > 0:
        try:
            import numpy as np

            X = np.array([[float(row[source[name]]) for name in features] for row in rows], dtype=float)
            y = np.array([row["_current"] for row in rows], dtype=float)
            mean_x, std_x = X.mean(axis=0), X.std(axis=0)
            std_x[std_x == 0] = 1.0
            Z = (X - mean_x) / std_x
            Z = np.hstack([np.ones((len(rows), 1)), Z])
            ridge = 1.0 * np.eye(Z.shape[1])
            ridge[0, 0] = 0.0
            beta = np.linalg.solve(Z.T @ Z + ridge, Z.T @ (y - y.mean()))
            for i, name in enumerate(features, start=1):
                low, high = bounds[name]
                rates[name] = float(min(high, max(low, beta[i] / std_x[i - 1])))
            basis = "local_regression"
            sample = len(rows)
        except Exception:  # noqa: BLE001 - a bad fit just keeps the defaults
            basis = "default"
    for name in rates:
        low, high = bounds[name]
        rates[name] = min(high, max(low, rates[name])) if high > 0 else rates[name]
    return {
        "rates": {name: round(value, 2) for name, value in rates.items()},
        "basis": basis,
        "sample_size": sample,
        "median_price": round(median_price, 2),
        "median_ppsf": _round(median_ppsf),
    }


def adjustments(subject: Dict[str, Any], comp: Dict[str, Any], rates: Dict[str, float]) -> Dict[str, Any]:
    """A = (subject − comparable) × R per feature, net capped at ±25%."""
    def diff(sub_key: str, comp_key: str) -> Optional[float]:
        a, b = _f(subject.get(sub_key)), _f(comp.get(comp_key))
        return None if a is None or b is None else a - b

    parts = {
        "size": diff("living_area", "living_area"),
        "bedrooms": diff("bedrooms_total", "bedrooms_total"),
        "bathrooms": diff("bathrooms_total", "bathrooms_total_integer"),
        "lot": diff("lot_sqft", "lot_sqft") if has_land(subject.get("type_class")) else None,
        "other": diff("parking_total", "parking_total"),
    }
    rate_for = {"size": "sqft", "bedrooms": "bedrooms", "bathrooms": "bathrooms", "lot": "lot", "other": "parking"}
    amounts = {name: (delta * rates[rate_for[name]] if delta is not None else 0.0) for name, delta in parts.items()}
    if parts["other"] is not None:
        # Parking: at most two spaces of difference count.
        amounts["other"] = max(-2.0, min(2.0, parts["other"])) * rates["parking"]
    net = sum(amounts.values())
    cap = MAX_NET_ADJUSTMENT * comp["_current"]
    capped = abs(net) > cap > 0
    if capped:
        scale = cap / abs(net)
        amounts = {name: value * scale for name, value in amounts.items()}
        net = sum(amounts.values())
    return {
        "amounts": {name: round(value, 2) for name, value in amounts.items()},
        "differences": {name: _round(value, 2) for name, value in parts.items()},
        "net": round(net, 2),
        "capped": capped,
    }


# --------------------------------------------------------------------------
# Historical value (home evaluation step 7)
# --------------------------------------------------------------------------


def long_run_rate(index: PriceIndex) -> float:
    """Annual growth r for purchases older than the local index (12 months).

    A setting (VALUATION_LONG_RUN_ANNUAL_RATE, e.g. 0.03) wins. Otherwise the
    latest 12-month local change is used, bounded to ±5% a year: one year's
    move compounded over many years would otherwise swamp the result.
    """
    configured = getattr(settings, "VALUATION_LONG_RUN_ANNUAL_RATE", None)
    if configured not in (None, ""):
        return float(configured)
    rate = index.movement_12m or 0.0
    return max(-0.05, min(0.05, rate))


def historical_value(subject: Dict[str, Any], index: PriceIndex, today: date) -> Dict[str, Any]:
    price = _positive(subject.get("last_sold_price"))
    bought = _date(subject.get("last_sold_date"))
    if price is None or bought is None or bought > today:
        return {"value": None, "method": None, "purchase_price": price, "purchase_date": bought.isoformat() if bought else None}
    years = (today - bought).days / 365.25
    method = None
    value = None
    month_key = f"{bought.year:04d}-{bought.month:02d}"
    recent = years <= 1.0 if index.annual_rate is not None else (
        index.available and month_key >= min(index.by_month)
    )
    if recent:
        factor, _ = index.factor(bought, today)
        value, method = price * factor, "price_index"
    else:
        rate = long_run_rate(index)
        growth = (1.0 + rate) ** years - 1.0
        growth = max(-0.5, min(2.0, growth))
        value, method = price * (1.0 + growth), "compound_growth"
    return {
        "value": round(value, 2),
        "method": method,
        "purchase_price": price,
        "purchase_date": bought.isoformat(),
        "years_since_purchase": round(years, 2),
        "annual_rate": _round(long_run_rate(index), 4) if method == "compound_growth" else None,
    }


# --------------------------------------------------------------------------
# Whole valuation
# --------------------------------------------------------------------------


def _confidence(count: int, margin: float, mean_similarity: float, mixed: bool) -> str:
    if count < MIN_FOR_ESTIMATE:
        return "insufficient"
    if count >= TARGET_MIN and margin <= 0.07 and mean_similarity >= 0.65 and not mixed:
        return "high"
    if margin <= 0.12 and not mixed:
        return "medium"
    return "low"


def tax_value(subject: Dict[str, Any], pool: List[Dict[str, Any]], today: date) -> Dict[str, Any]:
    """Subject tax × the price-to-tax ratio of the most similar local sales."""
    none = {"value": None, "count": 0, "price_to_tax": None}
    tax = _positive(subject.get("tax_annual_amount"))
    city = city_base_name(subject.get("city") or "").lower()
    if tax is None or tax < MIN_TAX or not city:
        return none
    ratios = []
    for comp in pool:
        comp_tax = _positive(comp.get("tax_annual_amount"))
        if (
            comp_tax is None
            or comp_tax < MIN_TAX
            or comp.get("type_class") != subject.get("type_class")
            # Tax rates differ between municipalities.
            or city_base_name(comp.get("city") or "").lower() != city
            or not TAX_RATIO_BOUNDS[0] <= tax / comp_tax <= TAX_RATIO_BOUNDS[1]
        ):
            continue
        ratios.append((similarity(subject, comp, today)[0], comp["_current"] / comp_tax))
    ratios = sorted(ratios, reverse=True)[:TAX_MAX_SALES]
    if len(ratios) < TARGET_MIN:
        return none
    # Weighted median: one mistyped tax bill cannot move it.
    half, seen = sum(score**2 for score, _ in ratios) / 2, 0.0
    for score, ratio in sorted(ratios, key=lambda item: item[1]):
        seen += score**2
        if seen >= half:
            return {"value": round(tax * ratio, 2), "count": len(ratios), "price_to_tax": round(ratio, 2)}
    return none


def value_home(
    subject: Dict[str, Any],
    candidates: List[Dict[str, Any]],
    trend: Optional[Dict[str, Any]],
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """Run the full model. ``candidates`` are raw sold rows; ``trend`` the local monthly series."""
    today = today or timezone.localdate()
    index = build_price_index(trend)
    pool = clean_candidates(candidates, today)

    for row in pool:
        factor, index_at_sale = index.factor(row["_sold_on"], today)
        row["_index_factor"] = factor
        row["_index_at_sale"] = index_at_sale
        row["_current"] = row["_price"] * factor

    # Drop gross outliers within the same type (bad records, non-arm's-length sales).
    same_type = [row["_current"] for row in pool if row.get("type_class") == subject.get("type_class")]
    if len(same_type) >= 5:
        mid = median(same_type)
        pool = [row for row in pool if 0.4 * mid <= row["_current"] <= 2.5 * mid or row.get("type_class") != subject.get("type_class")]

    comps, search = search_comparables(subject, pool, today)

    # Rates from the wider same-type pool nearby (more sales, steadier estimates).
    calibration_pool = [
        row for row in pool
        if (not subject.get("type_class") or row.get("type_class") == subject.get("type_class"))
        and _distance_ok(row, 5.0)
    ]
    calibration = calibrate_rates(subject, calibration_pool or comps)
    rates = calibration["rates"]

    scored = []
    for comp in comps:
        score, match = similarity(subject, comp, today)
        adj = adjustments(subject, comp, rates)
        scored.append((score, match, adj, comp))
    scored.sort(key=lambda item: item[0], reverse=True)
    scored = scored[:TARGET_MAX]

    sub_sqft = _positive(subject.get("living_area"))
    rows_out: List[Dict[str, Any]] = []
    for score, match, adj, comp in scored:
        sqft = _positive(comp.get("living_area"))
        adjusted_price = comp["_current"] + adj["net"]
        rows_out.append(
            {
                "listing_key": comp.get("listing_key"),
                "similarity": round(score, 4),
                "match": match,
                "sold_price": round(comp["_price"], 2),
                "sold_date": comp["_sold_on"].isoformat(),
                "days_since_sale": (today - comp["_sold_on"]).days,
                "distance_km": _round(_f(comp.get("distance_km")), 3),
                "distance_measured": comp.get("latitude") is not None and comp.get("longitude") is not None,
                "property_type": TYPE_LABELS.get(comp.get("type_class") or "", None) or (comp.get("property_sub_type") or None),
                "bedrooms": _f(comp.get("bedrooms_total")),
                "bathrooms": _f(comp.get("bathrooms_total_integer")),
                "interior_sqft": _round(sqft, 0),
                "lot_sqft": _round(_positive(comp.get("lot_sqft")), 0),
                "price_per_sqft": _round(comp["_price"] / sqft) if sqft else None,
                "index_factor": round(comp["_index_factor"], 4),
                "market_adjusted_price": round(comp["_current"], 2),
                "adjusted_price_per_sqft": _round(comp["_current"] / sqft) if sqft else None,
                "adjustments": adj["amounts"],
                "differences": adj["differences"],
                "net_adjustment": adj["net"],
                "adjustment_capped": adj["capped"],
                "adjusted_value": round(adjusted_price, 2),
                "source": comp.get("data_source") or "MLS® sold record",
            }
        )

    count = len(rows_out)
    weights = [row["similarity"] for row in rows_out]
    total_weight = sum(weights)

    v_adjusted = _weighted_mean((row["adjusted_value"], row["similarity"]) for row in rows_out) if rows_out else None
    with_sqft = [row for row in rows_out if row["adjusted_price_per_sqft"]]
    wappsf = _weighted_mean((row["adjusted_price_per_sqft"], row["similarity"]) for row in with_sqft) if with_sqft else None
    v_ppsf = wappsf * sub_sqft if wappsf and sub_sqft and len(with_sqft) >= MIN_FOR_ESTIMATE else None
    if v_adjusted and v_ppsf:
        v_comparable = ADJUSTED_WEIGHT * v_adjusted + PPSF_WEIGHT * v_ppsf
        comparable_weights = {"adjusted": ADJUSTED_WEIGHT, "ppsf": PPSF_WEIGHT}
    else:
        v_comparable = v_adjusted
        comparable_weights = {"adjusted": 1.0, "ppsf": 0.0}
    by_tax = tax_value(subject, pool, today) if v_comparable else {"value": None, "count": 0, "price_to_tax": None}
    disagreement = None
    if by_tax["value"]:
        disagreement = abs(by_tax["value"] - v_comparable) / v_comparable
        v_comparable = (1 - TAX_WEIGHT) * v_comparable + TAX_WEIGHT * by_tax["value"]
        comparable_weights = {name: round(w * (1 - TAX_WEIGHT), 4) for name, w in comparable_weights.items()}
    comparable_weights["tax"] = TAX_WEIGHT if by_tax["value"] else 0.0

    history = historical_value(subject, index, today)
    history["used"] = False
    history["excluded_reason"] = None
    v_final = v_comparable
    final_weights = {"comparables": 1.0, "historical": 0.0}
    if history.get("value") and v_comparable:
        deviation = abs(history["value"] - v_comparable) / v_comparable
        if deviation > HISTORICAL_MAX_DEVIATION:
            history["excluded_reason"] = (
                f"Differs from the comparable value by {round(deviation * 100)}%, so the previous sale "
                "is treated as unreliable."
            )
        else:
            v_final = COMPS_WEIGHT * v_comparable + HISTORICAL_WEIGHT * history["value"]
            final_weights = {"comparables": COMPS_WEIGHT, "historical": HISTORICAL_WEIGHT}
            history["used"] = True
    elif history.get("value") and not v_comparable:
        # No usable comparables: the previous sale is all there is, at low confidence.
        v_final = history["value"]
        final_weights = {"comparables": 0.0, "historical": 1.0}
        history["used"] = True

    # Uncertainty margin c (step 9).
    mean_similarity = (total_weight / count) if count else 0.0
    if count >= 2 and v_adjusted:
        variance = sum(w * (row["adjusted_value"] - v_adjusted) ** 2 for row, w in zip(rows_out, weights)) / total_weight
        spread = math.sqrt(variance) / v_adjusted
    else:
        spread = 0.15
    margin = max(margin_floor(), min(0.15, spread))
    if count < TARGET_MIN:
        margin += 0.02
    if mean_similarity < 0.6:
        margin += 0.02
    if search.get("mixed_types"):
        margin += 0.03
    if count < MIN_FOR_ESTIMATE:
        margin = max(margin, 0.15)
    margin = round(min(0.20, margin), 4)
    confidence = _confidence(count, margin, mean_similarity, bool(search.get("mixed_types")))
    if disagreement is not None and disagreement > TAX_DISAGREEMENT and confidence in ("high", "medium"):
        confidence = "low"
    margin = max(margin, CONFIDENCE_MARGIN.get(confidence, margin))

    sold_prices = [row["sold_price"] for row in rows_out]
    ppsf_values = [row["price_per_sqft"] for row in rows_out if row["price_per_sqft"]]
    distances = [row["distance_km"] for row in rows_out if row["distance_km"] is not None and row["distance_measured"]]
    summary = {
        "count": count,
        "average_sold_price": _round(sum(sold_prices) / count) if count else None,
        "median_sold_price": _round(median(sold_prices)) if count else None,
        "lowest_sold_price": _round(min(sold_prices)) if count else None,
        "highest_sold_price": _round(max(sold_prices)) if count else None,
        "weighted_average_sold_price": _round(
            _weighted_mean((row["sold_price"], row["similarity"]) for row in rows_out)
        ) if count else None,
        "average_price_per_sqft": _round(sum(ppsf_values) / len(ppsf_values)) if ppsf_values else None,
        "weighted_adjusted_price_per_sqft": _round(wappsf),
        "average_distance_km": _round(sum(distances) / len(distances), 2) if distances else None,
        "average_days_since_sale": _round(sum(row["days_since_sale"] for row in rows_out) / count, 0) if count else None,
        "average_similarity": _round(mean_similarity, 4),
    }

    return {
        "method": "client_cma_v3",
        "final_value": _round(v_final),
        "low": _round(v_final * (1 - margin)) if v_final else None,
        "high": _round(v_final * (1 + margin)) if v_final else None,
        "uncertainty_margin": margin,
        "confidence": confidence,
        "comparable_value": _round(v_comparable),
        "adjusted_value": _round(v_adjusted),
        "ppsf_value": _round(v_ppsf),
        "tax_value": by_tax["value"],
        "tax_sales": by_tax["count"],
        "conflicting": disagreement is not None and disagreement > TAX_DISAGREEMENT,
        "comparable_weights": comparable_weights,
        "final_weights": final_weights,
        "historical": history,
        "market": {
            "movement_pct": _round(index.movement_12m * 100, 2) if index.movement_12m is not None else None,
            "index_available": index.available,
            "index_source": index.source,
            "index_current": _round(index.current),
            "index_month": index.current_month,
        },
        "rates": calibration,
        "search": search,
        "subject_type": TYPE_LABELS.get(subject.get("type_class") or "", None),
        "summary": summary,
        "comparables": rows_out,
        "weights": WEIGHTS,
        "parameters": {
            "distance_decay_km": DISTANCE_DECAY_KM,
            "recency_decay_months": RECENCY_DECAY_MONTHS,
            "max_net_adjustment": MAX_NET_ADJUSTMENT,
        },
    }


def widen_to_low_confidence(result: Dict[str, Any]) -> Dict[str, Any]:
    """The same value, for a home whose place is only roughly known."""
    margin = max(result["uncertainty_margin"], CONFIDENCE_MARGIN["low"])
    value = result["final_value"]
    return {
        **result,
        "confidence": "low",
        "uncertainty_margin": margin,
        "low": _round(value * (1 - margin)) if value else None,
        "high": _round(value * (1 + margin)) if value else None,
    }


def breakdown_rows(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Similarity-weighted average adjustment per feature, for the report list."""
    rows = result.get("comparables") or []
    total = sum(row["similarity"] for row in rows)
    if not rows or total <= 0:
        return []
    out = []
    labels = {
        "size": ("living_area", "Interior size"),
        "bedrooms": ("bedrooms_total", "Bedrooms"),
        "bathrooms": ("bathrooms_total", "Bathrooms"),
        "lot": ("lot_size", "Lot size"),
        "other": ("parking_total", "Parking"),
    }
    for name, (feature, _) in labels.items():
        delta = sum(row["adjustments"].get(name, 0.0) * row["similarity"] for row in rows) / total
        if abs(delta) >= 1:
            out.append({"feature": feature, "delta": round(delta, 2), "source": "comparables"})
    movement = sum((row["market_adjusted_price"] - row["sold_price"]) * row["similarity"] for row in rows) / total
    if abs(movement) >= 1:
        out.insert(0, {"feature": "market_movement", "delta": round(movement, 2), "source": "comparables"})
    return out
