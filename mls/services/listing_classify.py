"""Search classification stored on each listing.

The listings page filters on four facts the feeds do not state plainly:

* ``txn_type``: for sale or for rent. Neither feed has one clean field: DDF
  puts monthly rent in ``lease_amount`` / ``total_actual_rent`` (but income
  properties for sale also fill ``total_actual_rent``), AMPRE has
  ``TransactionType``, kept in ``board_txn_type``. The board's answer always
  wins; amounts are only a guess for listings TRREB does not carry.
* ``home_type``: detached / semi / townhouse / condo / multiplex / land /
  commercial / other, from
  ``structure_type`` (DDF) or the TRREB sub-type.
* ``storeys`` + ``storeys_label`` for houses: DDF ``Stories``, or TRREB's
  ``ArchitecturalStyle`` ("2-Storey", "Bungalow", "Backsplit 4").
* ``unit_floor`` + ``is_penthouse`` for condos: the floor the unit is on,
  read from the unit number (1504 is on floor 15).

They are computed once when a listing is written (``classify_property``) and
stored in indexed columns, so search does not re-derive them with slow text
matches on every request. ``classify_listings`` backfills existing rows.
"""
from __future__ import annotations

import re
from decimal import Decimal

SALE = "sale"
RENT = "rent"

HOME_TYPES = ("detached", "semi", "townhouse", "condo", "multiplex", "land", "commercial", "other")
# Types that are not homes; hidden from a search unless picked.
NON_HOME_TYPES = ("commercial",)

# storeys_label values, in display order.
STOREY_LABELS = ("1", "1.5", "2", "2.5", "3+", "split")

# A list price this low is a monthly rent typed into the price field.
RENT_PRICE_CEILING = Decimal("10000")
# Below this an amount is a placeholder ("$1", price on request), not a real
# price or rent. Agents list homes for sale at $1; the feed may copy it into
# LeaseAmount too, which made them $1/month rentals.
PLACEHOLDER_AMOUNT = Decimal("100")

CLASSIFIED_FIELDS = (
    "txn_type",
    "home_type",
    "storeys",
    "storeys_label",
    "unit_floor",
    "is_penthouse",
)


def _text(value) -> str:
    return str(value or "").strip().lower()


def _amount(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        amount = Decimal(str(value))
    except Exception:
        return None
    return amount if amount > 0 else None


def _real_amount(value) -> Decimal | None:
    amount = _amount(value)
    return amount if amount is not None and amount >= PLACEHOLDER_AMOUNT else None


# --------------------------------------------------------------------------
# Transaction
# --------------------------------------------------------------------------


def transaction_from_ampre(value) -> str | None:
    """AMPRE ``TransactionType``: 'For Lease' / 'For Sale' / 'For Sale or Lease'."""
    text = _text(value)
    if not text:
        return None
    if "sale" in text:
        return SALE
    if "lease" in text or "rent" in text:
        return RENT
    return None


def classify_transaction(
    *,
    list_price=None,
    lease_amount=None,
    total_actual_rent=None,
    standard_status=None,
    current=None,
    board=None,
) -> str:
    if board in (SALE, RENT):
        # A rental can be listed at $1 (W14117710) or $15,000 a month: no
        # rule on amounts gets those right, the board's own field does.
        return board
    status = _text(standard_status)
    if status in {"leased", "rented"}:
        return RENT
    raw_amounts = [_amount(v) for v in (lease_amount, total_actual_rent, list_price)]
    if any(raw_amounts) and all(a is None or a < PLACEHOLDER_AMOUNT for a in raw_amounts):
        return SALE  # only placeholder amounts: a home for sale, price on request
    rent = _real_amount(lease_amount) or _real_amount(total_actual_rent)
    price = _real_amount(list_price)
    if rent:
        # Income properties for sale state their rent roll too; their asking
        # price is many times the monthly rent.
        if price and price > rent * 3:
            return SALE
        return RENT
    if price:
        # A monthly rent typed into the price field; else a real asking price.
        return RENT if price < RENT_PRICE_CEILING else SALE
    if current in (SALE, RENT):
        return current  # no amounts at all: keep AMPRE's TransactionType
    return SALE


# --------------------------------------------------------------------------
# Home type
# --------------------------------------------------------------------------


_COMMERCIAL_STRUCTURES = (
    "office", "retail", "residential commercial mix", "commercial", "industrial",
    "parking", "warehouse", "hotel", "motel",
)
_COMMERCIAL_SUBTYPES = (
    "retail", "office", "business", "industrial", "commercial", "parking",
    "hospitality", "institutional", "investment", "store w/apt", "warehouse",
)
_MULTIPLEX_WORDS = ("duplex", "triplex", "fourplex", "multiplex", "multi-family", "multi family", "multi-unit")
_LAND_SUBTYPES = ("vacant land", "agricultur", "farm", "land")


# What a description calls the home; the earliest match wins. "Detached" skips
# "semi-detached" and "detached double garage".
_DESCRIBED_AS = (
    ("semi", re.compile(r"semi[\s-]*detached", re.I)),
    ("townhouse", re.compile(r"\btown[\s-]?(?:house|home)s?\b|\brow (?:house|unit)", re.I)),
    (
        "detached",
        re.compile(
            r"(?<!semi)(?<!semi-)(?<!semi )\bdetached\b"
            r"(?!\s+(?:\w+[\s-]+){0,3}?(?:garage|workshop|shop\b|garden|studio|shed))",
            re.I,
        ),
    ),
    (
        "condo",
        re.compile(
            r"\bapartments?\b|\bpenthouse\b|\bcondo(?:minium)? building|\b(?:low|mid|high)[\s-]rise"
            r"|(?:first|second|third|fourth|main|ground|top|\d+(?:st|nd|rd|th))[\s-]floor "
            r"(?:\d[\s-]bed\w*[\s-]+)?(?:unit|condo|suite)",
            re.I,
        ),
    ),
)
_STORAGE = re.compile(r"\blockers?\b|\bstorage\b|\bparking\b|\bboat slip|\bdock\b", re.I)
# Studios often have no bedroom count and mention parking or a locker too.
_LIVED_IN = re.compile(r"\bbed|\bbath|\bkitchen|\bbungalow|\bsuites?\b|\bstudio|\bapartments?\b", re.I)
_LEADING_UNIT = re.compile(r"^\s*(?:(?:unit|suite|apt)\s*|#\s*)?(\w{1,6})\s*-\s*\d", re.I)


def _described_as(remarks) -> str | None:
    hits = [(m.start(), kind) for kind, rule in _DESCRIBED_AS if (m := rule.search(remarks or ""))]
    return min(hits)[1] if hits else None


def _condo_owned_type(structure, remarks, address, unit, beds, baths) -> str | None:
    """Home type of a condo-owned "Single Family" listing.

    DDF files apartments, townhouses, shared cottages and even lockers under
    "Single Family", often with no building type, so that alone never means
    detached here. None: the feed's "House" stands (a real detached condo).
    """
    if structure in {"", "other"}:
        text = remarks or ""
        storage = not beds and not baths and _STORAGE.search(text) and not _LIVED_IN.search(text)
        if storage or re.search(r"\blocker\b", address or "", re.I):
            return "other"
        return _described_as(remarks) or "condo"
    if structure == "house":
        unit = str(unit or "").strip()
        if not unit and (match := _LEADING_UNIT.match(address or "")):
            unit = match.group(1)
        # An apartment number (704) on a "House" nobody calls a house.
        if re.fullmatch(r"\d{3,4}[a-z]?", unit, re.I):
            return _described_as(remarks) or "condo"
    return None


def classify_home_type(
    *,
    structure_type=None,
    property_sub_type=None,
    architectural_style=None,
    property_attached_yn=None,
    common_interest=None,
    public_remarks=None,
    unparsed_address=None,
    unit_number=None,
    bedrooms_total=None,
    bathrooms_total=None,
) -> str:
    """detached / semi / townhouse / condo / multiplex / land / commercial / other.

    Order matters: a condo or townhouse stays one even when its sub-type
    mentions something broader; mixed-use (store with apartment) counts as
    commercial; a building with 2-4+ units is a multiplex before it is a house.
    """
    structure = _text(structure_type)
    sub = _text(property_sub_type)
    style = _text(architectural_style)

    if "apartment" in structure or any(
        k in sub for k in ("condo apartment", "co-op apartment", "coop apartment", "co-ownership apartment")
    ):
        return "condo"
    if (
        "townhouse" in structure
        or "row" in structure
        or any(k in sub for k in ("att/row", "townhouse", "townhome", "condo townhouse", "co-op townhouse"))
    ):
        return "townhouse"
    if any(k in text for text in (sub, style) for k in ("semi-detached", "semi detached")) or sub == "link":
        return "semi"
    if any(k in structure for k in _COMMERCIAL_STRUCTURES) or any(k in sub for k in _COMMERCIAL_SUBTYPES):
        return "commercial"
    if structure == "no building":
        return "land"
    if any(k in structure or k in sub for k in _MULTIPLEX_WORDS):
        return "multiplex"
    # Factory-built homes: the board lists them apart from detached houses.
    if any(k in text for text in (structure, sub) for k in ("mobile", "modular")):
        return "other"
    if sub in {"single family", "single family residence"} and _text(common_interest).startswith("condo"):
        owned = _condo_owned_type(
            structure, public_remarks, unparsed_address, unit_number, bedrooms_total, bathrooms_total
        )
        if owned:
            return owned
    if "house" in structure or sub in {"single family", "single family residence"}:
        return "semi" if property_attached_yn else "detached"
    if sub in {"detached", "single family residence"} or sub.startswith("detached"):
        return "detached"
    if any(k in sub for k in _LAND_SUBTYPES):
        return "land"
    return "other"


# --------------------------------------------------------------------------
# Storeys (houses)
# --------------------------------------------------------------------------

_HALF = r"(?:\s*1/2|\.5|\s+and\s+a\s+half|\s+½|½)"


def _label_for(storeys: Decimal | None) -> str | None:
    if storeys is None:
        return None
    if storeys >= 3:
        return "3+"
    return {
        Decimal("1"): "1",
        Decimal("1.5"): "1.5",
        Decimal("2"): "2",
        Decimal("2.5"): "2.5",
    }.get(storeys)


def storeys_from_style(style) -> tuple[Decimal | None, str | None]:
    """'2-Storey' -> 2; '1 1/2 Storey' -> 1.5; 'Bungalow' -> 1; 'Backsplit 4' -> split."""
    text = _text(style)
    if not text:
        return None, None
    if any(k in text for k in ("backsplit", "sidesplit", "split level", "split-level", "multi-level")):
        return None, "split"
    if "bungaloft" in text:
        return Decimal("1.5"), "1.5"
    match = re.search(r"(\d)" + f"({_HALF})?" + r"\s*-?\s*stor", text)
    if match:
        value = Decimal(match.group(1)) + (Decimal("0.5") if match.group(2) else 0)
        return value, _label_for(value)
    if "bungalow" in text or "1 storey" in text or "one storey" in text or "ranch" in text:
        return Decimal("1"), "1"
    if "two storey" in text:
        return Decimal("2"), "2"
    if "three storey" in text:
        return Decimal("3"), "3+"
    return None, None


def classify_storeys(*, stories=None, architectural_style=None, home_type=None):
    """Storeys for houses and townhouses; condos use ``unit_floor`` instead."""
    if home_type in ("condo", "land", "commercial"):
        return None, None
    value, label = storeys_from_style(architectural_style)
    if value is not None or label is not None:
        return value, label
    try:
        number = Decimal(str(stories)) if stories not in (None, "") else None
    except Exception:
        number = None
    if number is not None and 0 < number <= 6:
        number = (number * 2).to_integral_value() / 2  # nearest half storey
        return number, _label_for(number)
    return None, None


# --------------------------------------------------------------------------
# Unit floor (condos)
# --------------------------------------------------------------------------

_UNIT_PREFIX = re.compile(r"^(?:UNIT|SUITE|APT|APARTMENT|STE|NO\.?|#)\s*", re.I)
_PENTHOUSE = re.compile(r"^(?:L|U|S|LOWER |UPPER )?PH|^PENTHOUSE", re.I)

# Floors above this are a misread, not a real floor in the GTA.
MAX_FLOOR = 99

FLOOR_BUCKETS = (
    ("1-5", 1, 5),
    ("6-10", 6, 10),
    ("11-20", 11, 20),
    ("21-30", 21, 30),
    ("31+", 31, MAX_FLOOR),
)


def classify_unit_floor(unit_number, unparsed_address=None) -> tuple[int | None, bool]:
    """(floor, is_penthouse). '1504' -> 15; '803' -> 8; 'PH3' -> penthouse.

    Two-digit units ('12'), townhouse units ('TH5') and lettered units ('G01')
    say nothing reliable about the floor: unknown.
    """
    unit = str(unit_number or "").strip()
    if not unit and unparsed_address:
        from mls.services.cross_listings import parse_unparsed_address

        parsed = parse_unparsed_address(unparsed_address)
        unit = parsed.unit if parsed else ""
    unit = _UNIT_PREFIX.sub("", unit.upper()).strip()
    if not unit:
        return None, False
    if _PENTHOUSE.match(unit):
        return None, True
    if unit.startswith("TH"):
        return None, False
    match = re.match(r"^(\d{3,4})[A-Z]?$", unit.replace(" ", ""))
    if not match:
        return None, False
    floor = int(match.group(1)[:-2])
    if floor < 1 or floor > MAX_FLOOR:
        return None, False
    return floor, False


def floor_bucket(floor: int | None, is_penthouse: bool = False) -> str | None:
    if is_penthouse:
        return "ph"
    if floor is None:
        return None
    for key, low, high in FLOOR_BUCKETS:
        if low <= floor <= high:
            return key
    return None


# --------------------------------------------------------------------------
# Whole listing
# --------------------------------------------------------------------------


def classify_values(values: dict, *, current_txn=None) -> dict:
    """The classified fields for a listing given as a dict of Property fields."""
    get = values.get
    home_type = classify_home_type(
        structure_type=get("structure_type"),
        property_sub_type=get("property_sub_type"),
        architectural_style=get("architectural_style"),
        property_attached_yn=get("property_attached_yn"),
        common_interest=get("common_interest"),
        public_remarks=get("public_remarks"),
        unparsed_address=get("unparsed_address"),
        unit_number=get("unit_number"),
        bedrooms_total=get("bedrooms_total"),
        bathrooms_total=get("bathrooms_total_integer"),
    )
    # ``storeys`` holds DDF's exact value (1.5) when the mapper set it;
    # ``stories`` is the older integer column.
    storeys, storeys_label = classify_storeys(
        stories=get("storeys") if get("storeys") is not None else get("stories"),
        architectural_style=get("architectural_style"),
        home_type=home_type,
    )
    floor, penthouse = (None, False)
    if home_type == "condo":
        floor, penthouse = classify_unit_floor(get("unit_number"), get("unparsed_address"))
    return {
        "txn_type": classify_transaction(
            list_price=get("list_price"),
            lease_amount=get("lease_amount"),
            total_actual_rent=get("total_actual_rent"),
            standard_status=get("standard_status"),
            current=current_txn if current_txn is not None else get("txn_type"),
            board=get("board_txn_type"),
        ),
        "home_type": home_type,
        "storeys": storeys,
        "storeys_label": storeys_label,
        "unit_floor": floor,
        "is_penthouse": penthouse,
    }


def classify_property(prop) -> list[str]:
    """Set the classified fields on a Property instance; return those changed."""
    values = {
        name: getattr(prop, name, None)
        for name in (
            "structure_type",
            "property_sub_type",
            "architectural_style",
            "property_attached_yn",
            "common_interest",
            "public_remarks",
            "bedrooms_total",
            "bathrooms_total_integer",
            "stories",
            "storeys",
            "unit_number",
            "unparsed_address",
            "list_price",
            "lease_amount",
            "total_actual_rent",
            "standard_status",
            "txn_type",
            "board_txn_type",
        )
    }
    # A hidden address or listing is still classified by what it really is.
    for name, real in (getattr(prop, "private_location", None) or {}).items():
        if name in values and values[name] in (None, "", "Withheld"):
            values[name] = real
    changed = []
    for name, value in classify_values(values).items():
        if getattr(prop, name, None) != value:
            setattr(prop, name, value)
            changed.append(name)
    # AMPRE gives a lease's monthly rent as ListPrice only. Rentals are found
    # by their rent everywhere (comparables, rails, valuation excludes them),
    # so a rental without one was treated as a home for sale at $2,700.
    if (
        getattr(prop, "txn_type", None) == RENT
        and getattr(prop, "lease_amount", None) is None
        and getattr(prop, "total_actual_rent", None) is None
        and getattr(prop, "list_price", None) is not None
        and hasattr(prop, "lease_amount")
    ):
        prop.lease_amount = prop.list_price
        changed.append("lease_amount")
    # A sale whose lease field holds only a placeholder ($1) is not a rental;
    # the cards treat any lease amount as a rent.
    lease = _amount(getattr(prop, "lease_amount", None))
    if (
        getattr(prop, "txn_type", None) == SALE
        and lease is not None
        and lease < PLACEHOLDER_AMOUNT
    ):
        prop.lease_amount = None
        changed.append("lease_amount")
    # Every sync save passes here, so what the seller hides is never saved to
    # the columns the site reads.
    from mls.services.display_rules import enforce_display_rules

    return [*changed, *enforce_display_rules(prop)]


def sync_board_rent(prop, price) -> list[str]:
    """Show TRREB's current rent on a rental: cards read ``lease_amount``, which
    kept the old rent when only the board's price moved. Returns changes."""
    price = _amount(price)
    if price is None or getattr(prop, "txn_type", None) != RENT or getattr(prop, "board_txn_type", None) != RENT:
        return []
    shown = _amount(getattr(prop, "lease_amount", None)) or _amount(getattr(prop, "total_actual_rent", None))
    if shown == price:
        return []
    prop.lease_amount = price
    return ["lease_amount"]
