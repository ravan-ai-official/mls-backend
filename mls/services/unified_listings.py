"""Unified search cards for MLS, preconstruction projects, and assignments.

``GET /api/mls/properties/filter/`` branches on ``transaction_type``. MLS keeps
its existing serializer shape (plus ``inventory_kind``). Precon and assignment
rows are normalized into a shared card DTO for the listings UI.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from django.core.paginator import Paginator
from django.db.models import F, Q

from mls.models import Content, ListingSubmission, ListingSubmissionMedia, PreComProperty
from mls.serializers_precon import _featured_image_url


NON_MLS_TRANSACTION_TYPES = frozenset({"precon", "assignment"})


def is_non_mls_transaction(params: Mapping[str, Any] | None) -> bool:
    txn = str((params or {}).get("transaction_type") or "").strip().lower()
    return txn in NON_MLS_TRANSACTION_TYPES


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
        "bathrooms": _to_float(obj.bathrooms),
        "bathrooms_total_integer": _to_int(obj.bathrooms),
        "building_area_total": _to_float(obj.area),
        "area": _to_float(obj.area),
        "latitude": _to_float(obj.latitude),
        "longitude": _to_float(obj.longitude),
        "developer_name": obj.developer_name or "",
        "sales_stage": obj.sales_stage or "",
        "featured_image_url": _featured_image_url(obj),
        "is_featured": bool(obj.is_featured),
        "detail_path": f"/preconstruction/{slug or obj.id}",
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
    return {
        "inventory_kind": "assignment",
        "id": obj.id,
        "listing_key": f"assignment-{obj.id}",
        "title": title,
        "unparsed_address": address or title,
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
        "detail_path": f"/assignments/{obj.id}",
        "latitude": None,
        "longitude": None,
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
    from mls.services.visitor_place import parse_cities_param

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

    cities = parse_cities_param(params.get("cities") or params.get("city")) or []
    place = (params.get("city") or params.get("search") or params.get("keywords") or "").strip()
    if not cities and place and place.lower() not in {"null", "undefined"}:
        cities = [place]
    if cities:
        place_q = Q()
        for city in cities:
            place_q |= (
                Q(address__icontains=city)
                | Q(content__title__icontains=city)
                | Q(developer_name__icontains=city)
            )
        qs = qs.filter(place_q)

    beds_min = _to_int(params.get("beds_min") or params.get("bedrooms"))
    if beds_min is not None:
        qs = qs.filter(bedrooms__gte=beds_min)
    baths_min = _to_decimal(params.get("baths_min") or params.get("bathrooms"))
    if baths_min is not None:
        qs = qs.filter(bathrooms__gte=baths_min)

    price_min = _to_decimal(params.get("price_min"))
    if price_min is not None:
        qs = qs.filter(price__gte=price_min)
    price_max = _to_decimal(params.get("price_max"))
    if price_max is not None:
        qs = qs.filter(price__lte=price_max)

    area_min = _to_decimal(params.get("building_area_min") or params.get("sqft_min"))
    if area_min is not None:
        qs = qs.filter(area__gte=area_min)
    area_max = _to_decimal(params.get("building_area_max") or params.get("sqft_max"))
    if area_max is not None:
        qs = qs.filter(area__lte=area_max)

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


def _public_assignments_qs():
    return (
        ListingSubmission.objects.filter(
            status=ListingSubmission.Status.APPROVED,
            publication_consent=True,
            purpose=ListingSubmission.Purpose.ASSIGNMENT,
            asking_price__isnull=False,
        )
        .prefetch_related("media")
        .order_by("-reviewed_at", "-submitted_at", "-id")
    )


def filter_assignment_queryset(params: Mapping[str, Any]):
    qs = _public_assignments_qs()

    city = (params.get("city") or "").strip()
    if city:
        qs = qs.filter(city__iexact=city)

    search = (params.get("search") or params.get("keywords") or "").strip()
    if search:
        qs = qs.filter(
            Q(project_name__icontains=search)
            | Q(builder_name__icontains=search)
            | Q(address_line_1__icontains=search)
            | Q(city__icontains=search)
            | Q(description__icontains=search)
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

    property_type = (params.get("property_type") or params.get("property_type_group") or "").strip()
    if property_type:
        qs = qs.filter(property_type__icontains=property_type)

    project = _to_int(params.get("precon_property"))
    if project is not None:
        qs = qs.filter(precon_property_id=project)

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
        "status": {},
        "status_group": {"active": 0, "sold": 0, "de-listed": 0},
        "property_sub_type": {},
        "price_buckets": [],
        "open_house": 0,
    }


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
