"""Keep PreComProperty's denormalized search columns in sync with admin data.

The pre-con admin stores most searchable facts as free-form ``ContentMeta``
rows ("Project details") and ``Content.taxonomies``. Filtering on those live
would need a join per filter, so ``sync_precon_search_fields`` copies the
normalized values onto ``PreComProperty`` (see the "Denormalized search
columns" block on the model). It only ever uses ``QuerySet.update`` so it is
safe to call from signals without recursion.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Iterable, Mapping

from mls.models import ContentMeta, PreComProperty, Taxonomy

# Shared with MLS search: detached, semi, townhouse (any town), condo (apartment).
# The last three are precon-only refinements of "townhouse".
HOME_TYPE_KEYS = (
    "detached",
    "semi",
    "townhouse",
    "condo",
    "freehold_townhouse",
    "condo_townhouse",
    "stacked_townhouse",
)

# Precon ownership vocabulary (the client's form). Stored normalised so the
# filter and facets see four clean values.
OWNERSHIP_VALUES = ("Freehold", "Condominium", "Leasehold", "POTL")

# Per-home-type records written by the Studio form (see serializers_studio).
HOME_COLLECTIONS_KEY = "home_collections_json"

# Meta keys (first non-empty wins). Includes legacy WordPress/import spellings.
_META_ALIASES: dict[str, tuple[str, ...]] = {
    "city": ("city",),
    "neighbourhood": ("neighbourhood", "neighborhood"),
    # The client form's "Minimum closing" / "Maximum closing" come first.
    "occupancy": ("closing_min", "occupancy_year", "estimated_completion", "fave_estimated-completion"),
    "occupancy_max": ("closing_max",),
    "ownership_type": ("ownership_type",),
    "property_types": ("property_types", "property_style"),
    "stories": ("stories", "storeys"),
    "basement": ("basement", "fave_basement"),
    "maintenance_fees": ("maintenance_fees",),
    "bedrooms_min": ("bedrooms_min",),
    "bedrooms_max": ("bedrooms_max", "fave_max-bedroom"),
    "bathrooms_min": ("bathrooms_min",),
    "bathrooms_max": ("bathrooms_max",),
    "area_min": ("area_min",),
    "area_max": ("area_max",),
    "incentives": ("incentives",),
    "amenities": ("amenities",),
}

_INT_RE = re.compile(r"\d+")
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")
_NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_SKIP_TYPE_NAMES = {"pre construction", "pre-construction", "preconstruction"}
_SINGLES_RE = re.compile(r"\bsingles?\b")
_ROW_RE = re.compile(r"\brow(?:s|house|houses)?\b|\brow-house")


def _meta_value(meta: Mapping[str, str], logical_key: str) -> str:
    for key in _META_ALIASES.get(logical_key, (logical_key,)):
        value = (meta.get(key) or "").strip()
        if value:
            return value
    return ""


def parse_int(text: str | None) -> int | None:
    match = _INT_RE.search((text or "").replace(",", ""))
    if not match:
        return None
    try:
        return int(match.group(0))
    except ValueError:
        return None


def parse_year(text: str | None) -> int | None:
    match = _YEAR_RE.search(text or "")
    return int(match.group(0)) if match else None


def parse_decimal(text: str | None) -> Decimal | None:
    match = _NUM_RE.search(text or "")
    if not match:
        return None
    try:
        return Decimal(match.group(0).replace(",", ""))
    except InvalidOperation:
        return None


def normalize_ownership(text: str | None) -> str:
    """'Common Element Condominium' → 'POTL', 'Condo' → 'Condominium', … ('' when unknown)."""
    value = re.sub(r"\s+", " ", (text or "").strip().lower())
    if not value:
        return ""
    if "potl" in value or "common element" in value or "parcel of tied land" in value:
        return "POTL"
    if value.startswith("free"):
        return "Freehold"
    if "condo" in value or "strata" in value:
        return "Condominium"
    if value.startswith("lease"):
        return "Leasehold"
    return ""


def home_type_keys_for(label: str, ownership: str = "") -> set[str]:
    """Map a free-text property type label to canonical HomeAtlas keys.

    ``ownership`` (a home type's own ownership) refines townhouses into the
    freehold / condo variants when the label alone doesn't say.
    """
    text = (label or "").strip().lower()
    if not text or text in _SKIP_TYPE_NAMES:
        return set()
    keys: set[str] = set()
    if "semi" in text:
        keys.add("semi")
    elif "detached" in text or "single family" in text or "single-family" in text or _SINGLES_RE.search(text):
        keys.add("detached")
    town = "town" in text or bool(_ROW_RE.search(text))
    if town:
        keys.add("townhouse")
        owned = normalize_ownership(ownership)
        if "stacked" in text:
            keys.add("stacked_townhouse")
        if "condo" in text or "common element" in text or owned == "Condominium":
            keys.add("condo_townhouse")
        elif "freehold" in text or owned == "Freehold":
            keys.add("freehold_townhouse")
    apartment = any(token in text for token in ("apartment", "loft", "high-rise", "high rise", "suite"))
    if apartment or ("condo" in text and not town):
        keys.add("condo")
    return keys


def home_collections(meta: Mapping[str, str]) -> list[dict]:
    """The per-home-type records, or [] when absent / not valid JSON."""
    raw = (meta.get(HOME_COLLECTIONS_KEY) or "").strip()
    if not raw:
        return []
    try:
        rows = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _first(row: dict, *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def derive_from_home_types(rows: list[dict]) -> dict:
    """Project-level search values implied by the per-home-type records.

    Only keys with at least one value are returned, so a project without
    per-type data keeps whatever the flat fields say.
    """
    prices, beds, baths, areas, years = [], [], [], [], []
    labels: list[tuple[str, str]] = []
    ownerships: list[str] = []
    for row in rows:
        price = parse_decimal(_first(row, "starting_price"))
        if price is not None and price > 0:
            prices.append(price)
        for target, keys in (
            (beds, ("bedrooms_min", "bedrooms", "bedrooms_max")),
            (baths, ("bathrooms_min", "bathrooms", "bathrooms_max")),
            (areas, ("area_min", "area", "area_max")),
        ):
            for key in keys:
                for number in _NUM_RE.findall(str(row.get(key) or "")):
                    try:
                        target.append(Decimal(number.replace(",", "")))
                    except InvalidOperation:
                        pass
        years.extend(int(y) for y in _YEAR_RE.findall(_first(row, "closing")))
        owned = normalize_ownership(_first(row, "ownership"))
        if owned:
            ownerships.append(owned)
        labels.append((" ".join(filter(None, [_first(row, "home_type"), _first(row, "name")])), owned))

    out: dict = {"labels": labels}
    if prices:
        out["price"] = min(prices)
    if beds:
        out["bedrooms"], out["bedrooms_max"] = int(min(beds)), int(max(beds))
    tenth, cent = Decimal("0.1"), Decimal("0.01")
    if baths:
        out["bathrooms"] = min(min(baths), Decimal("999.9")).quantize(tenth)
        out["bathrooms_max"] = min(max(baths), Decimal("999.9")).quantize(tenth)
    if areas:
        out["area"], out["area_max"] = min(areas).quantize(cent), max(areas).quantize(cent)
    if years:
        out["occupancy_year"], out["occupancy_year_max"] = min(years), max(years)
    if ownerships:
        out["ownership"] = ", ".join(value for value in OWNERSHIP_VALUES if value in ownerships)
    return out


def encode_home_types(keys: Iterable[str]) -> str:
    ordered = [key for key in HOME_TYPE_KEYS if key in set(keys)]
    return f",{','.join(ordered)}," if ordered else ""


def _clamp_max(low, parsed_high):
    """The upper bound must never be below the stored lower bound."""
    if parsed_high is None:
        return low
    if low is not None and parsed_high < low:
        return low
    return parsed_high


def build_search_fields(
    precon: PreComProperty,
    meta: Mapping[str, str],
    property_type_names: list[str],
    city_names: list[str],
) -> dict:
    """Compute the denormalized column values for one project.

    When the project has per-home-type records they win for price, size,
    closing, ownership and home types; the project's own structured price /
    bedrooms / bathrooms / area are then overwritten as well (returned here),
    so every filter reads one consistent set of numbers.
    """
    derived = derive_from_home_types(home_collections(meta))
    type_labels = list(property_type_names)
    type_labels.extend(
        part.strip() for part in _meta_value(meta, "property_types").split(",") if part.strip()
    )
    project_ownership = _meta_value(meta, "ownership_type")
    keys: set[str] = set()
    for label in type_labels:
        keys |= home_type_keys_for(label, project_ownership)
    for label, owned in derived["labels"]:
        keys |= home_type_keys_for(label, owned or project_ownership)
    type_labels.extend(label for label, _ in derived["labels"] if label)

    city = _meta_value(meta, "city") or (city_names[0].strip() if city_names else "")
    neighbourhood = _meta_value(meta, "neighbourhood")
    ownership = derived.get("ownership") or normalize_ownership(project_ownership) or project_ownership
    for column in ("bedrooms", "bathrooms", "area"):
        if column in derived:
            setattr(precon, column, derived[column])

    bedrooms_max = _clamp_max(precon.bedrooms, parse_int(_meta_value(meta, "bedrooms_max")))
    if bedrooms_max is None:
        bedrooms_max = parse_int(_meta_value(meta, "bedrooms_min"))
    bathrooms_max = _clamp_max(precon.bathrooms, parse_decimal(_meta_value(meta, "bathrooms_max")))
    if bathrooms_max is None:
        bathrooms_max = parse_decimal(_meta_value(meta, "bathrooms_min"))
    if bathrooms_max is not None:
        bathrooms_max = min(bathrooms_max, Decimal("999.9")).quantize(Decimal("0.1"))
    area_max = _clamp_max(precon.area, parse_decimal(_meta_value(meta, "area_max")))
    if area_max is None:
        area_max = parse_decimal(_meta_value(meta, "area_min"))

    search_parts = [
        *type_labels,
        neighbourhood,
        ownership,
        _meta_value(meta, "incentives").replace("|", " "),
        _meta_value(meta, "amenities").replace("|", " "),
    ]
    search_text = " ".join(part for part in search_parts if part).lower()[:6000]

    fee = parse_decimal(_meta_value(meta, "maintenance_fees"))
    stories = parse_int(_meta_value(meta, "stories"))
    occupancy = derived.get("occupancy_year") or parse_year(_meta_value(meta, "occupancy"))
    occupancy_max = (
        derived.get("occupancy_year_max")
        or parse_year(_meta_value(meta, "occupancy_max"))
        # "2027–2028" in one field: its last year.
        or max((int(y) for y in _YEAR_RE.findall(_meta_value(meta, "occupancy"))), default=None)
        or occupancy
    )
    if occupancy and occupancy_max and occupancy_max < occupancy:
        occupancy_max = occupancy
    if "bedrooms_max" in derived:
        bedrooms_max = derived["bedrooms_max"]
    if "bathrooms_max" in derived:
        bathrooms_max = min(derived["bathrooms_max"], Decimal("999.9")).quantize(Decimal("0.1"))
    if "area_max" in derived:
        area_max = derived["area_max"]
    fields = {
        "city": city[:120],
        "neighbourhood": neighbourhood[:160],
        "home_types": encode_home_types(keys),
        "occupancy_year": occupancy,
        "occupancy_year_max": occupancy_max,
        "ownership_type": ownership[:80],
        "stories": stories if stories is not None and stories <= 32767 else None,
        "basement": _meta_value(meta, "basement")[:80],
        "maintenance_fee": fee if fee is not None and fee < Decimal("100000000") else None,
        "bedrooms_max": bedrooms_max,
        "bathrooms_max": bathrooms_max,
        "area_max": area_max,
        "search_text": search_text,
    }
    if "price" in derived:
        fields["price"] = derived["price"]
    for column in ("bedrooms", "bathrooms", "area"):
        if column in derived:
            fields[column] = derived[column]
    return fields


def sync_precon_search_fields(precon: PreComProperty | int) -> bool:
    """Recompute and persist the search columns. Returns False if the row is gone."""
    # Always re-read the row: an in-memory instance can still hold raw input
    # (e.g. "2.0" strings from forms) where the DB returns typed Decimals.
    pk = precon.pk if isinstance(precon, PreComProperty) else precon
    precon = PreComProperty.objects.filter(pk=pk).select_related("content").first()
    if precon is None:
        return False
    meta = dict(
        ContentMeta.objects.filter(content_id=precon.content_id).values_list("key", "value")
    )
    taxonomies = list(
        precon.content.taxonomies.filter(
            taxonomy__in=[Taxonomy.PROPERTY_TYPE, Taxonomy.PROPERTY_CITY]
        ).values_list("taxonomy", "name")
    )
    type_names = [name for kind, name in taxonomies if kind == Taxonomy.PROPERTY_TYPE]
    city_names = [name for kind, name in taxonomies if kind == Taxonomy.PROPERTY_CITY]
    fields = build_search_fields(precon, meta, type_names, city_names)
    return bool(PreComProperty.objects.filter(pk=precon.pk).update(**fields))


def sync_precon_for_content(content_id: int) -> None:
    precon = PreComProperty.objects.filter(content_id=content_id).select_related("content").first()
    if precon is not None:
        sync_precon_search_fields(precon)
