"""Unified search cards for MLS, preconstruction projects, and assignments.

``GET /api/mls/properties/filter/`` branches on ``transaction_type``. MLS keeps
its existing serializer shape (plus ``inventory_kind``). Precon and assignment
rows are normalized into a shared card DTO for the listings UI.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from django.core.paginator import Paginator
from django.db.models import Count, F, Max, Min, Q
from django.db.models.functions import ExtractYear

from mls.models import Content, ListingSubmission, ListingSubmissionMedia, PreComProperty
from mls.services.query_helpers import (
    BASEMENT_APARTMENT_Q,
    BASEMENT_WALKOUT_Q,
    OWNERSHIP_UNSPECIFIED,
    keyword_terms,
)
from mls.services.place_match import filter_by_places, place_counts, split_city_list
from mls.serializers_precon import _featured_image_url


NON_MLS_TRANSACTION_TYPES = frozenset({"precon", "assignment"})
SUPPORTED_HOME_TYPES = frozenset({"detached", "semi", "townhouse", "condo"})
# Precon adds the client's townhouse refinements (see precon_search_index).
PRECON_HOME_TYPES = SUPPORTED_HOME_TYPES | {"freehold_townhouse", "condo_townhouse", "stacked_townhouse", "other"}
# The assignment form's property types (ASSIGNMENT_PROPERTY_TYPES), as keys.
ASSIGNMENT_HOME_TYPES = SUPPORTED_HOME_TYPES | {"condo_townhouse", "multiplex", "land", "commercial", "other"}
PRECON_OWNERSHIP_VALUES = ("Freehold", "Condominium", "Leasehold", "POTL")


def is_non_mls_transaction(params: Mapping[str, Any] | None) -> bool:
    txn = str((params or {}).get("transaction_type") or "").strip().lower()
    return txn in NON_MLS_TRANSACTION_TYPES


def _parse_home_types(
    params: Mapping[str, Any] | None, allowed: frozenset[str] = SUPPORTED_HOME_TYPES
) -> list[str]:
    """Parse repeatable or CSV ``home_type`` values into canonical HomeAtlas keys."""
    if not params:
        return []
    raw_values = (
        params.getlist("home_type")
        if hasattr(params, "getlist")
        else [params.get("home_type", "")]
    )
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        for item in str(raw or "").split(","):
            # "condo.Condo Apartment" is a board type of the group "condo".
            key = item.strip().lower().partition(".")[0]
            if key in allowed and key not in seen:
                seen.add(key)
                out.append(key)
    return out


def _precon_home_type_q(home_types: list[str]) -> Q:
    """OR'd match on ``PreComProperty.home_types`` (e.g. ``,detached,condo,``).

    The column is derived from the admin property-type taxonomy and the
    "Property types" project detail, so a project tagged with both Detached and
    Semi-Detached matches ``detached`` and ``semi``.
    """
    combined = Q()
    for ht in home_types:
        if ht == "other":
            # Projects with none of the known home types.
            combined |= ~_precon_home_type_q(sorted(PRECON_HOME_TYPES - {"other"}))
        elif ht in PRECON_HOME_TYPES:
            combined |= Q(home_types__contains=f",{ht},")
    return combined if combined else Q(pk__in=[])


def _ownership_q(field: str, raw: str) -> Q:
    """Match free-text ownership ("Condo / Strata", "Condo/Strata", "Freehold").

    Spacing and slashes are ignored, and any condo-ish spelling matches any
    other, because the assignment form and the MLS feed spell it differently.
    """
    combined = Q()
    for item in [part.strip() for part in (raw or "").split(",") if part.strip()]:
        compact = re.sub(r"[\s/_-]+", "", item.lower())
        if compact == OWNERSHIP_UNSPECIFIED:
            combined |= Q(**{f"{field}__isnull": True}) | Q(**{field: ""})
        elif compact.startswith("condo"):
            combined |= Q(**{f"{field}__icontains": "condo"})
        elif compact.startswith("free"):
            combined |= Q(**{f"{field}__icontains": "freehold"})
        elif compact.startswith("lease"):
            combined |= Q(**{f"{field}__icontains": "leasehold"})
        else:
            combined |= Q(**{f"{field}__icontains": item})
    return combined


def _ownership_facets(qs, field: str, values) -> list[dict]:
    """Ownership options counted with the filter itself, so each count is what
    picking it returns. Adds stored values outside ``values`` and blanks."""
    out, seen = [], set()
    stored = qs.order_by().exclude(**{field: ""}).values_list(field, flat=True).distinct()
    for value in [*values, *sorted(v.strip() for v in stored if v and v.strip())]:
        q = _ownership_q(field, value)
        # Two spellings of one title build the same filter.
        if not q or str(q) in seen:
            continue
        if any(v.lower() in value.lower() for v in values) and value not in values:
            continue  # "Freehold, POTL" is already counted under each
        seen.add(str(q))
        count = qs.order_by().filter(q).count()
        if count:
            out.append({"value": value, "count": count})
    blank = qs.order_by().filter(_ownership_q(field, OWNERSHIP_UNSPECIFIED)).count()
    if out and blank:
        out.append({"value": OWNERSHIP_UNSPECIFIED, "count": blank})
    return out


# Public display ids on our own listings: project 1 is HA101, assignment 1 is HAA101.
_PUBLIC_ID_RE = re.compile(r"^\s*#?\s*(HAA?)[\s-]*(\d{3,9})\s*$", re.IGNORECASE)
_PUBLIC_ID_KIND = {"HA": "precon", "HAA": "assignment"}
_LISTING_ID_RE = re.compile(r"^\s*(?:(precon|assignment)[-\s#]*|#)?(\d{1,9})\s*$", re.IGNORECASE)


def listing_id_from_search(term: str, kind: str) -> int | None:
    """'14', '#14' or 'precon-14' (the card's listing key) -> 14 for that kind.

    The number shown on the card works too: 'HA114' (project) or 'HAA114'
    (assignment) -> 14.
    """
    public = _PUBLIC_ID_RE.match(term or "")
    if public:
        number = int(public.group(2)) - 100
        return number if number > 0 and _PUBLIC_ID_KIND[public.group(1).upper()] == kind else None
    match = _LISTING_ID_RE.match(term or "")
    if not match:
        return None
    prefix = (match.group(1) or "").lower()
    if prefix and prefix != kind:
        return None
    return int(match.group(2))


def text_parts_q(term: str, fields) -> Q:
    """Free text matched per comma-separated part, so a pasted card address
    ('123 Main Street, Uxbridge') matches the street in one field and the
    city in another. Every part must match some field."""
    parts = [p.strip() for p in (term or "").split(",") if p.strip()] or [term]
    combined = Q()
    for part in parts:
        any_field = Q()
        for field in fields:
            any_field |= Q(**{f"{field}__icontains": part})
        combined &= any_field
    return combined


def _has_value_q(field: str) -> Q:
    """True when a free-text amenity field says something other than none/no."""
    return (
        Q(**{f"{field}__isnull": False})
        & ~Q(**{field: ""})
        & ~Q(**{f"{field}__iexact": "none"})
        & ~Q(**{f"{field}__iexact": "no"})
    )


def _basement_q(raw: str) -> Q:
    combined = Q()
    for item in [part.strip().lower() for part in (raw or "").split(",") if part.strip()]:
        if item in {"yes", "any", "true", "1"}:
            combined |= _has_value_q("basement") & ~Q(basement__icontains="no basement")
        elif item == "finished":
            # A project lists one answer per home type ("Unfinished, Finished"):
            # match any "finished" that is not part of "unfinished".
            combined |= Q(basement__iregex=r"(^|[^n])finished")
        elif item == "unfinished":
            combined |= Q(basement__icontains="unfinished")
        elif item in {"none", "no"}:
            combined |= Q(basement="") | Q(basement__iexact="none") | Q(basement__icontains="no basement")
        elif item == "apartment":
            combined |= BASEMENT_APARTMENT_Q
        elif item in {"walkout", "walk-out"}:
            combined |= BASEMENT_WALKOUT_Q
        else:
            combined |= Q(basement__icontains=item)
    return combined


def _assignment_home_type_q(home_types: list[str]) -> Q | None:
    """OR'd ``ListingSubmission.property_type`` filter for assignment listings."""
    combined: Q | None = None
    for ht in home_types:
        if ht == "detached":
            q = Q(property_type__icontains="detached") & ~Q(property_type__icontains="semi")
        elif ht == "semi":
            q = Q(property_type__icontains="semi")
        elif ht == "townhouse":
            # Any townhouse, freehold or condo (as on pre-con).
            q = Q(property_type__icontains="town") | Q(property_type__icontains="row")
        elif ht == "condo_townhouse":
            q = Q(property_type__icontains="condo") & Q(property_type__icontains="town")
        elif ht == "condo":
            # Condo apartment: a condo townhouse is listed under townhouses.
            q = (Q(property_type__icontains="condo") & ~Q(property_type__icontains="town")) | Q(
                property_type__icontains="apartment"
            )
        elif ht == "multiplex":
            q = Q(property_type__icontains="multiplex") | Q(property_type__icontains="plex")
        elif ht == "land":
            q = Q(property_type__icontains="land")
        elif ht == "commercial":
            q = Q(property_type__icontains="commercial")
        elif ht == "other":
            q = ~_assignment_home_type_q(sorted(ASSIGNMENT_HOME_TYPES - {"other"}))
        else:
            continue
        combined = q if combined is None else (combined | q)
    return combined


def _to_float(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_decimal(raw) -> Decimal | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text.lower() in {"null", "undefined"}:
        return None
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError):
        return None


def _to_int(raw) -> int | None:
    value = _to_decimal(raw)
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def stamp_mls_rows(rows: list[dict]) -> list[dict]:
    """Add inventory_kind to MLS PropertySerializer rows (in place copy)."""
    out = []
    for row in rows:
        item = dict(row) if isinstance(row, dict) else {}
        item["inventory_kind"] = "mls"
        out.append(item)
    return out


def _precon_size(obj: PreComProperty) -> dict[str, Any]:
    """Size as the card reads it: a "1,500–2,000 sq ft" band when Studio
    recorded a range, else the single figure."""
    low, high = _to_float(obj.area), _to_float(obj.area_max)
    if low and high and high > low:
        return {"living_area": low, "living_area_minimum": low, "living_area_maximum": high, "building_area_total": None}
    return {"building_area_total": low or high}


def normalize_precon(obj: PreComProperty) -> dict[str, Any]:
    content = getattr(obj, "content", None)
    slug = getattr(content, "slug", "") if content is not None else ""
    title = getattr(content, "title", "") if content is not None else ""
    price = _to_float(obj.price)
    return {
        "inventory_kind": "precon",
        "id": obj.id,
        "listing_key": f"precon-{obj.id}",
        "slug": slug,
        "title": title,
        "unparsed_address": obj.address or title,
        "address": obj.address or "",
        "city": "",
        "list_price": price,
        "price": price,
        "bedrooms": obj.bedrooms,
        "bedrooms_total": obj.bedrooms,
        # The card shows the top of the Studio range (max beds / baths).
        "bedrooms_max": obj.bedrooms_max,
        "bathrooms": _to_float(obj.bathrooms),
        "bathrooms_total_integer": _to_int(obj.bathrooms),
        "bathrooms_max": _to_float(obj.bathrooms_max),
        **_precon_size(obj),
        "area": _to_float(obj.area),
        "area_max": _to_float(obj.area_max),
        "latitude": _to_float(obj.latitude),
        "longitude": _to_float(obj.longitude),
        "developer_name": obj.developer_name or "",
        "sales_stage": obj.sales_stage or "",
        "featured_image_url": _featured_image_url(obj),
        "is_featured": bool(obj.is_featured),
        "detail_path": f"/property/precon-{obj.id}-{slug}" if slug else f"/property/precon-{obj.id}",
        "standard_status": "Active",
    }


def _assignment_photo_url(obj: ListingSubmission, request=None) -> str | None:
    for item in obj.media.all():
        if item.media_type != ListingSubmissionMedia.MediaType.PHOTO:
            continue
        try:
            url = item.file.url if item.file else ""
        except ValueError:
            url = ""
        url = (url or "").strip()
        if not url:
            continue
        if request is not None and url.startswith("/"):
            return request.build_absolute_uri(url)
        return url
    return None


def normalize_assignment(obj: ListingSubmission, *, request=None) -> dict[str, Any]:
    price = _to_float(obj.asking_price)
    parts = [obj.address_line_1 or "", obj.address_line_2 or ""]
    address = ", ".join(p for p in parts if p).strip()
    title = obj.project_name or address or f"Assignment #{obj.id}"
    # The card leads with price, then this address, so it carries the city.
    city = (obj.city or "").strip()
    full_address = ", ".join(p for p in (address, city.title() if city.islower() else city) if p)
    return {
        "inventory_kind": "assignment",
        "id": obj.id,
        "listing_key": f"assignment-{obj.id}",
        "title": title,
        "unparsed_address": full_address or title,
        "address_line_1": obj.address_line_1 or "",
        "address_line_2": obj.address_line_2 or "",
        "city": obj.city or "",
        "province": obj.province or "",
        "postal_code": obj.postal_code or "",
        "list_price": price,
        "price": price,
        "asking_price": price,
        "bedrooms": obj.bedrooms,
        "bedrooms_total": obj.bedrooms,
        "bathrooms": _to_float(obj.bathrooms),
        "bathrooms_total_integer": _to_int(obj.bathrooms),
        "building_area_total": _to_float(obj.interior_area_sqft),
        "property_type": obj.property_type or "",
        "project_name": obj.project_name or "",
        "builder_name": obj.builder_name or "",
        "occupancy_date": obj.occupancy_date.isoformat() if obj.occupancy_date else None,
        "precon_property": obj.precon_property_id,
        "featured_image_url": _assignment_photo_url(obj, request=request),
        "detail_path": f"/property/assignment-{obj.id}",
        "latitude": _to_float(obj.latitude),
        "longitude": _to_float(obj.longitude),
        "standard_status": "Active",
        "purpose": obj.purpose,
    }


def _precon_base_qs():
    return (
        PreComProperty.objects.select_related("content")
        .filter(content__status=Content.PUBLISH)
        .prefetch_related("content__attachments")
    )


def filter_precon_queryset(params: Mapping[str, Any]):
    """Apply precon filters. Defaults to excluding sold_out unless overridden."""
    qs = _precon_base_qs()

    exclude_raw = (params.get("exclude_stage") or "").strip()
    if exclude_raw:
        stages = [s.strip() for s in exclude_raw.split(",") if s.strip()]
    else:
        stages = [PreComProperty.SALES_STAGE_SOLD_OUT]
    if stages:
        qs = qs.exclude(sales_stage__in=stages)

    sales_stage = (params.get("sales_stage") or "").strip()
    if sales_stage:
        qs = qs.filter(sales_stage=sales_stage)

    developer = (params.get("developer_name") or "").strip()
    if developer:
        qs = qs.filter(developer_name__icontains=developer)

    # Every picked city (a region sends dozens), matched forgivingly: project
    # cities are typed by hand ("Woodbridge", "Bradford").
    cities = split_city_list(params.get("cities") or params.get("city"))
    if cities:
        qs = filter_by_places(qs, cities, field="city", fallback="address")

    neighbourhood = (params.get("neighbourhood") or params.get("neighborhood") or "").strip()
    if neighbourhood:
        qs = qs.filter(neighbourhood__icontains=neighbourhood)

    # Free text (search bar / advanced keywords): matches project facts, never
    # treated as a city name.
    text_terms = keyword_terms(params.get("keywords") or "")
    search = (params.get("search") or "").strip()
    if search and search.lower() not in {"null", "undefined"}:
        text_terms.append(search)
    for term in text_terms:
        listing_id = listing_id_from_search(term, "precon")
        id_q = Q(pk=listing_id) if listing_id is not None else Q(pk__in=[])
        qs = qs.filter(
            id_q
            | text_parts_q(
                term,
                ("content__title", "address", "developer_name", "city", "neighbourhood", "search_text"),
            )
        )

    # Beds/baths/area are ranges on a project (min column + *_max column).
    beds_min = _to_int(params.get("beds_min") or params.get("bedrooms"))
    if beds_min is not None:
        qs = qs.filter(Q(bedrooms_max__gte=beds_min) | Q(bedrooms_max__isnull=True, bedrooms__gte=beds_min))
    baths_min = _to_decimal(params.get("baths_min") or params.get("bathrooms"))
    if baths_min is not None:
        qs = qs.filter(Q(bathrooms_max__gte=baths_min) | Q(bathrooms_max__isnull=True, bathrooms__gte=baths_min))

    price_min = _to_decimal(params.get("price_min"))
    if price_min is not None:
        qs = qs.filter(price__gte=price_min)
    price_max = _to_decimal(params.get("price_max"))
    if price_max is not None:
        qs = qs.filter(price__lte=price_max)

    area_min = _to_decimal(params.get("building_area_min") or params.get("sqft_min"))
    if area_min is not None:
        qs = qs.filter(Q(area_max__gte=area_min) | Q(area_max__isnull=True, area__gte=area_min))
    area_max = _to_decimal(params.get("building_area_max") or params.get("sqft_max"))
    if area_max is not None:
        qs = qs.filter(Q(area__lte=area_max) | Q(area__isnull=True, area_max__lte=area_max))

    # Garage, storeys, fee and lot are ranges across a project's home types:
    # a project matches when any of its home types could.
    garages_min = _to_int(params.get("garages_min"))
    if garages_min is not None:
        qs = qs.filter(
            Q(garages_max__gte=garages_min) | Q(garages_max__isnull=True, garages__gte=garages_min)
        )

    # Precon lots are stated as frontage in feet ("36'", "38 Ft.").
    lot_min = _to_decimal(params.get("lot_size_min"))
    if lot_min is not None:
        qs = qs.filter(lot_frontage_max__gte=lot_min)
    lot_max = _to_decimal(params.get("lot_size_max"))
    if lot_max is not None:
        qs = qs.filter(lot_frontage_min__lte=lot_max)

    stories_min = _to_int(params.get("stories_min"))
    if stories_min is not None:
        qs = qs.filter(
            Q(stories_max__gte=stories_min) | Q(stories_max__isnull=True, stories__gte=stories_min)
        )
    stories_max = _to_int(params.get("stories_max"))
    if stories_max is not None:
        qs = qs.filter(stories__lte=stories_max)

    if str(params.get("has_parking") or "").strip().lower() in {"1", "true", "yes"}:
        qs = qs.filter(has_parking=True)
    if str(params.get("has_locker") or "").strip().lower() in {"1", "true", "yes"}:
        qs = qs.filter(has_locker=True)

    basement_raw = (params.get("basement") or "").strip()
    if basement_raw:
        basement_q = _basement_q(basement_raw)
        if basement_q:
            qs = qs.filter(basement_q)

    fee_min = _to_decimal(params.get("association_fee_min") or params.get("maintenance_fee_min"))
    if fee_min is not None:
        qs = qs.filter(
            Q(maintenance_fee_max__gte=fee_min)
            | Q(maintenance_fee_max__isnull=True, maintenance_fee__gte=fee_min)
        )
    fee_max = _to_decimal(params.get("association_fee_max") or params.get("maintenance_fee_max"))
    if fee_max is not None:
        qs = qs.filter(maintenance_fee__lte=fee_max)

    # Closing years overlap: a project closing 2027–2029 matches "2028 to 2030".
    occ_min = _to_int(params.get("occupancy_year_min"))
    if occ_min is not None:
        qs = qs.filter(
            Q(occupancy_year_max__gte=occ_min)
            | Q(occupancy_year_max__isnull=True, occupancy_year__gte=occ_min)
        )
    occ_max = _to_int(params.get("occupancy_year_max"))
    if occ_max is not None:
        qs = qs.filter(occupancy_year__lte=occ_max)

    ownership_q = _ownership_q("ownership_type", params.get("common_interest") or "")
    if ownership_q:
        qs = qs.filter(ownership_q)

    home_types = _parse_home_types(params, PRECON_HOME_TYPES)
    if home_types:
        qs = qs.filter(_precon_home_type_q(home_types))

    # Optional map bounds — only rows with coordinates.
    if all(params.get(k) not in (None, "") for k in ("lat_min", "lat_max", "lng_min", "lng_max")):
        try:
            qs = qs.filter(
                latitude__isnull=False,
                longitude__isnull=False,
                latitude__gte=float(params.get("lat_min")),
                latitude__lte=float(params.get("lat_max")),
                longitude__gte=float(params.get("lng_min")),
                longitude__lte=float(params.get("lng_max")),
            )
        except (TypeError, ValueError):
            pass

    orderby = (params.get("orderby") or params.get("ordering") or "newest").strip().lower()
    if orderby in {"price_asc", "list_price"}:
        qs = qs.order_by(F("price").asc(nulls_last=True), "-id")
    elif orderby in {"price_desc", "-list_price"}:
        qs = qs.order_by(F("price").desc(nulls_last=True), "-id")
    elif orderby == "featured":
        qs = qs.order_by(
            "-is_featured",
            F("featured_order").asc(nulls_last=True),
            F("content__published_at").desc(nulls_last=True),
            "-id",
        )
    else:
        qs = qs.order_by(F("content__published_at").desc(nulls_last=True), "-id")
    return qs


def public_assignments_queryset():
    """Assignments the public site lists: approved, consenting, with a price.

    The one definition of an assignment's publish rules, used by /assignments
    (unified listings) and listing-submissions/public/?purpose=assignment.
    Listings without photos are included (the /assignments grid shows them).
    """
    return (
        ListingSubmission.objects.filter(
            status=ListingSubmission.Status.APPROVED,
            publication_consent=True,
            purpose=ListingSubmission.Purpose.ASSIGNMENT,
            asking_price__isnull=False,
            # Hidden while the seller's account is archived (accounts/archive.py).
            submitted_by__archived_at__isnull=True,
        )
        .prefetch_related("media")
        .order_by("-reviewed_at", "-submitted_at", "-id")
    )


_public_assignments_qs = public_assignments_queryset


def filter_assignment_queryset(params: Mapping[str, Any]):
    qs = _public_assignments_qs()

    # One city or several, comma-separated (the search panel's multi-city pick).
    cities = split_city_list(params.get("city"))
    if cities:
        qs = filter_by_places(qs, cities, field="city")

    search = (params.get("search") or params.get("keywords") or "").strip()
    if search:
        listing_id = listing_id_from_search(search, "assignment")
        id_q = Q(pk=listing_id) if listing_id is not None else Q(pk__in=[])
        qs = qs.filter(
            id_q
            | text_parts_q(
                search,
                ("project_name", "builder_name", "address_line_1", "city", "description"),
            )
        )

    price_min = _to_int(params.get("price_min"))
    if price_min is not None:
        qs = qs.filter(asking_price__gte=price_min)
    price_max = _to_int(params.get("price_max"))
    if price_max is not None:
        qs = qs.filter(asking_price__lte=price_max)

    beds_min = _to_int(params.get("beds_min") or params.get("bedrooms"))
    if beds_min is not None:
        qs = qs.filter(bedrooms__gte=beds_min)
    baths_min = _to_decimal(params.get("baths_min") or params.get("bathrooms"))
    if baths_min is not None:
        qs = qs.filter(bathrooms__gte=baths_min)

    home_types = _parse_home_types(params, ASSIGNMENT_HOME_TYPES)
    if home_types:
        ht_q = _assignment_home_type_q(home_types)
        if ht_q is not None:
            qs = qs.filter(ht_q)
    else:
        property_type = (params.get("property_type") or params.get("property_type_group") or "").strip()
        if property_type:
            qs = qs.filter(property_type__icontains=property_type)

    sqft_min = _to_int(params.get("building_area_min") or params.get("sqft_min"))
    if sqft_min is not None:
        qs = qs.filter(interior_area_sqft__gte=sqft_min)
    sqft_max = _to_int(params.get("building_area_max") or params.get("sqft_max"))
    if sqft_max is not None:
        qs = qs.filter(interior_area_sqft__lte=sqft_max)

    stories_min = _to_int(params.get("stories_min"))
    if stories_min is not None:
        qs = qs.filter(storeys__gte=stories_min)
    stories_max = _to_int(params.get("stories_max"))
    if stories_max is not None:
        qs = qs.filter(storeys__lte=stories_max)

    fee_min = _to_decimal(params.get("maintenance_fee_min") or params.get("association_fee_min"))
    if fee_min is not None:
        qs = qs.filter(maintenance_fees__gte=fee_min)
    fee_max = _to_decimal(params.get("maintenance_fee_max") or params.get("association_fee_max"))
    if fee_max is not None:
        qs = qs.filter(maintenance_fees__lte=fee_max)

    ownership_q = _ownership_q("ownership_title", params.get("common_interest") or "")
    if ownership_q:
        qs = qs.filter(ownership_q)

    occ_min = _to_int(params.get("occupancy_year_min"))
    if occ_min is not None:
        qs = qs.filter(occupancy_date__year__gte=occ_min)
    occ_max = _to_int(params.get("occupancy_year_max"))
    if occ_max is not None:
        qs = qs.filter(occupancy_date__year__lte=occ_max)

    builder = (params.get("builder_name") or "").strip()
    if builder:
        qs = qs.filter(builder_name__icontains=builder)

    if str(params.get("has_parking") or "").strip().lower() in {"1", "true", "yes"}:
        qs = qs.filter(_has_value_q("parking"))
    if str(params.get("has_locker") or "").strip().lower() in {"1", "true", "yes"}:
        qs = qs.filter(_has_value_q("locker"))

    postal_raw = (params.get("postal_code") or "").strip()
    if postal_raw:
        postal_q = Q()
        for raw_code in [part.strip() for part in postal_raw.split(",") if part.strip()]:
            compact = raw_code.replace(" ", "").upper()
            if not compact:
                continue
            if len(compact) >= 6:
                spaced = f"{compact[:3]} {compact[3:6]}"
                postal_q |= Q(postal_code__istartswith=compact) | Q(postal_code__istartswith=spaced)
            else:
                postal_q |= Q(postal_code__istartswith=compact)
        if postal_q:
            qs = qs.filter(postal_q)

    project = _to_int(params.get("precon_property"))
    if project is not None:
        qs = qs.filter(precon_property_id=project)

    # Optional map bounds — only assignments with a pin.
    if all(params.get(k) not in (None, "") for k in ("lat_min", "lat_max", "lng_min", "lng_max")):
        try:
            qs = qs.filter(
                latitude__isnull=False,
                longitude__isnull=False,
                latitude__gte=float(params.get("lat_min")),
                latitude__lte=float(params.get("lat_max")),
                longitude__gte=float(params.get("lng_min")),
                longitude__lte=float(params.get("lng_max")),
            )
        except (TypeError, ValueError):
            pass

    orderby = (params.get("orderby") or "").strip().lower()
    if orderby in {"price_asc", "list_price"}:
        qs = qs.order_by(F("asking_price").asc(nulls_last=True), "-id")
    elif orderby in {"price_desc", "-list_price"}:
        qs = qs.order_by(F("asking_price").desc(nulls_last=True), "-id")
    return qs


def paginate_queryset(qs, *, limit: int, offset: int):
    paginator = Paginator(qs, limit)
    page_number = (offset // limit) + 1
    page = paginator.get_page(page_number)
    return paginator, page


def build_non_mls_filter_payload(*, request, transaction_type: str, limit: int, offset: int) -> dict:
    """Paginated filter payload for precon or assignment inventory."""
    txn = (transaction_type or "").strip().lower()
    if txn == "precon":
        qs = filter_precon_queryset(request.GET)
        paginator, page = paginate_queryset(qs, limit=limit, offset=offset)
        results = [normalize_precon(obj) for obj in page.object_list]
    elif txn == "assignment":
        qs = filter_assignment_queryset(request.GET)
        paginator, page = paginate_queryset(qs, limit=limit, offset=offset)
        results = [normalize_assignment(obj, request=request) for obj in page.object_list]
    else:
        raise ValueError(f"unsupported non-MLS transaction_type: {txn}")

    return {
        "count": paginator.count,
        "next": offset + limit if page.has_next() else None,
        "previous": offset - limit if offset >= limit else None,
        "results": results,
        "inventory_kind": txn,
        "fallback_applied": False,
        "fallback_stage": None,
        "suggested_locations": [],
        "ranked_by_relevance": False,
    }


def empty_non_mls_facets(*, inventory_kind: str) -> dict:
    """Reduced facet payload so FE chips do not crash on non-MLS searches."""
    return {
        "inventory_kind": inventory_kind,
        "total": 0,
        "property_types": {},
        "sales_stages": [],
        "cities": [],
        "neighbourhoods": [],
        "developers": [],
        "builders": [],
        "occupancy_years": [],
        "ownership_types": [],
        "ranges": {},
        "available_fields": [],
        "status": {},
        "status_group": {"active": 0, "sold": 0, "de-listed": 0},
        "property_sub_type": {},
        "price_buckets": [],
        "open_house": 0,
    }


def _num(value) -> float | int | None:
    if value is None:
        return None
    f = float(value)
    return int(f) if f.is_integer() else f


def _value_counts(qs, field: str) -> list[dict]:
    """``[{value, count}]`` for a text column, skipping blanks, biggest first."""
    rows = qs.order_by().values(field).annotate(count=Count("id")).order_by("-count", field)
    return [
        {"value": row[field], "count": row["count"]}
        for row in rows
        if row[field] not in (None, "")
    ]


def _range(qs, low_field: str, high_field: str | None = None) -> dict | None:
    agg = qs.order_by().aggregate(lo=Min(low_field), hi=Max(high_field or low_field))
    if agg["lo"] is None and agg["hi"] is None:
        return None
    lo, hi = agg["lo"], agg["hi"]
    if lo is None:
        lo = hi
    if hi is None:
        hi = lo
    return {"min": _num(lo), "max": _num(hi)}


def _merge_range(*ranges: dict | None) -> dict | None:
    present = [r for r in ranges if r]
    if not present:
        return None
    return {
        "min": min(r["min"] for r in present),
        "max": max(r["max"] for r in present),
    }


def _precon_facets(qs) -> dict:
    types = qs.order_by().aggregate(
        **{ht: Count("id", filter=_precon_home_type_q([ht])) for ht in sorted(PRECON_HOME_TYPES)}
    )
    ranges = {
        "price": _range(qs, "price"),
        "bedrooms": _merge_range(_range(qs, "bedrooms"), _range(qs, "bedrooms_max")),
        "bathrooms": _merge_range(_range(qs, "bathrooms"), _range(qs, "bathrooms_max")),
        "area": _merge_range(_range(qs, "area"), _range(qs, "area_max")),
        "lot_size": _merge_range(_range(qs, "lot_frontage_min"), _range(qs, "lot_frontage_max")),
        "stories": _merge_range(_range(qs, "stories"), _range(qs, "stories_max")),
        "maintenance_fee": _merge_range(_range(qs, "maintenance_fee"), _range(qs, "maintenance_fee_max")),
    }
    occupancy = [
        {"value": row["occupancy_year"], "count": row["count"]}
        for row in qs.order_by().filter(occupancy_year__isnull=False)
        .values("occupancy_year").annotate(count=Count("id")).order_by("occupancy_year")
    ]
    stages = _value_counts(qs, "sales_stage")
    # Per municipality, as the city picker offers and the city filter matches.
    cities = place_counts(qs.order_by().values_list("city", flat=True))
    # The form's vocabulary first; a project with Freehold and POTL home types
    # counts in both.
    ownership = _ownership_facets(qs, "ownership_type", PRECON_OWNERSHIP_VALUES)
    developers = _value_counts(qs, "developer_name")

    available = {"keywords"}
    if cities:
        available.add("city")
    if _value_counts(qs, "neighbourhood"):
        available.add("neighbourhood")
    if developers:
        available.add("developer_name")
    if stages:
        available.add("sales_stage")
    if occupancy:
        available.update({"occupancy_year_min", "occupancy_year_max"})
    if ownership:
        available.add("common_interest")
    if ranges["area"]:
        available.update({"building_area_min", "building_area_max"})
    if ranges["lot_size"]:
        available.update({"lot_size_min", "lot_size_max"})
    if qs.filter(Q(garages__isnull=False) | Q(garages_max__isnull=False)).exists():
        available.add("garages")
    if ranges["stories"]:
        available.update({"stories_min", "stories_max"})
    if qs.exclude(basement="").exists():
        available.add("basement")
    if ranges["maintenance_fee"]:
        available.update({"association_fee_min", "association_fee_max"})
    if qs.filter(has_parking=True).exists():
        available.add("has_parking")
    if qs.filter(has_locker=True).exists():
        available.add("has_locker")
    return {
        "property_types": types,
        "sales_stages": stages,
        "cities": cities,
        "neighbourhoods": _value_counts(qs, "neighbourhood"),
        "developers": developers,
        "builders": [],
        "occupancy_years": occupancy,
        "ownership_types": ownership,
        "ranges": ranges,
        "available_fields": sorted(available),
    }


def _assignment_facets(qs) -> dict:
    types = {
        ht: qs.order_by().filter(_assignment_home_type_q([ht])).count()
        for ht in sorted(ASSIGNMENT_HOME_TYPES)
    }
    ranges = {
        "price": _range(qs, "asking_price"),
        "bedrooms": _range(qs, "bedrooms"),
        "bathrooms": _range(qs, "bathrooms"),
        "area": _range(qs, "interior_area_sqft"),
        "stories": _range(qs, "storeys"),
        "maintenance_fee": _range(qs, "maintenance_fees"),
    }
    occupancy = [
        {"value": row["year"], "count": row["count"]}
        for row in qs.order_by().filter(occupancy_date__isnull=False)
        .annotate(year=ExtractYear("occupancy_date"))
        .values("year").annotate(count=Count("id")).order_by("year")
    ]
    cities = place_counts(qs.order_by().values_list("city", flat=True))
    builders = _value_counts(qs, "builder_name")
    ownership = _ownership_facets(qs, "ownership_title", ())

    available = {"keywords"}
    if cities:
        available.add("city")
    if qs.exclude(postal_code="").exists():
        available.add("postal_code")
    if ranges["area"]:
        available.update({"building_area_min", "building_area_max"})
    if occupancy:
        available.update({"occupancy_year_min", "occupancy_year_max"})
    if builders:
        available.add("builder_name")
    if ownership:
        available.add("common_interest")
    if qs.filter(precon_property__isnull=False).exists():
        available.add("precon_property")
    if qs.filter(_has_value_q("parking")).exists():
        available.add("has_parking")
    if qs.filter(_has_value_q("locker")).exists():
        available.add("has_locker")
    if ranges["stories"]:
        available.update({"stories_min", "stories_max"})
    if ranges["maintenance_fee"]:
        available.update({"association_fee_min", "association_fee_max"})
    return {
        "property_types": types,
        "sales_stages": [],
        "cities": cities,
        "neighbourhoods": [],
        "developers": [],
        "builders": builders,
        "occupancy_years": occupancy,
        "ownership_types": ownership,
        "ranges": ranges,
        "available_fields": sorted(available),
    }


def non_mls_facets(*, inventory_kind: str) -> dict:
    """Facets for the whole public precon / assignment inventory.

    Drives the dynamic filter UI: option lists come from real data, ``ranges``
    bound sliders and steppers, and ``available_fields`` lists the schema filter
    ids that have at least one populated row (the FE hides the rest).
    Legacy MLS facet keys are kept (empty) so older clients do not break.
    """
    txn = (inventory_kind or "").strip().lower()
    payload = empty_non_mls_facets(inventory_kind=txn)
    if txn == "precon":
        qs = filter_precon_queryset({}).order_by()
        payload.update(_precon_facets(qs))
    elif txn == "assignment":
        qs = filter_assignment_queryset({}).order_by()
        payload.update(_assignment_facets(qs))
    else:
        return payload
    payload["total"] = qs.count()
    return payload


def empty_non_mls_map_aggregates(*, inventory_kind: str, message: str = "") -> dict:
    return {
        "mode": "listings",
        "resolution": None,
        "results": [],
        "inventory_kind": inventory_kind,
        "message": message
        or (
            "Map aggregates are MLS-only for this zoom; use listing markers from "
            "the filter endpoint when coordinates are present."
        ),
        "meta": {"cached": False},
    }
