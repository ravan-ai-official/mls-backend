"""Keep PreComProperty's denormalized search columns in sync with admin data.

The pre-con admin stores most searchable facts as free-form ``ContentMeta``
rows ("Project details") and ``Content.taxonomies``. Filtering on those live
would need a join per filter, so ``sync_precon_search_fields`` copies the
normalized values onto ``PreComProperty`` (see the "Denormalized search
columns" block on the model). It only ever uses ``QuerySet.update`` so it is
safe to call from signals without recursion.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Iterable, Mapping

from mls.models import ContentMeta, PreComProperty, Taxonomy

HOME_TYPE_KEYS = ("detached", "semi", "townhouse", "condo")

# Meta keys (first non-empty wins). Includes legacy WordPress/import spellings.
_META_ALIASES: dict[str, tuple[str, ...]] = {
    "city": ("city",),
    "neighbourhood": ("neighbourhood", "neighborhood"),
    "occupancy": ("occupancy_year", "estimated_completion", "fave_estimated-completion"),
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


def home_type_keys_for(label: str) -> set[str]:
    """Map a free-text property type label to canonical HomeAtlas keys."""
    text = (label or "").strip().lower()
    if not text or text in _SKIP_TYPE_NAMES:
        return set()
    keys: set[str] = set()
    if "semi" in text:
        keys.add("semi")
    elif "detached" in text or "single family" in text or "single-family" in text:
        keys.add("detached")
    if "town" in text or "row" in text:
        keys.add("townhouse")
    if any(token in text for token in ("condo", "apartment", "loft", "high-rise", "high rise")):
        keys.add("condo")
    return keys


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
    """Compute the denormalized column values for one project."""
    type_labels = list(property_type_names)
    type_labels.extend(
        part.strip() for part in _meta_value(meta, "property_types").split(",") if part.strip()
    )
    keys: set[str] = set()
    for label in type_labels:
        keys |= home_type_keys_for(label)

    city = _meta_value(meta, "city") or (city_names[0].strip() if city_names else "")
    neighbourhood = _meta_value(meta, "neighbourhood")
    ownership = _meta_value(meta, "ownership_type")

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
    return {
        "city": city[:120],
        "neighbourhood": neighbourhood[:160],
        "home_types": encode_home_types(keys),
        "occupancy_year": parse_year(_meta_value(meta, "occupancy")),
        "ownership_type": ownership[:80],
        "stories": stories if stories is not None and stories <= 32767 else None,
        "basement": _meta_value(meta, "basement")[:80],
        "maintenance_fee": fee if fee is not None and fee < Decimal("100000000") else None,
        "bedrooms_max": bedrooms_max,
        "bathrooms_max": bathrooms_max,
        "area_max": area_max,
        "search_text": search_text,
    }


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
