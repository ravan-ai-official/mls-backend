import logging
import re
from decimal import Decimal, InvalidOperation
from io import BytesIO

import pandas as pd
import requests
from django.conf import settings
from django.core import signing
from django.db import transaction
from django.db.models import F, Q
from django.http import StreamingHttpResponse
from django.urls import reverse
from django.utils.text import slugify
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.generics import ListAPIView, RetrieveAPIView
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from access.permissions import ModulePermission
from mls.models import Content, PreComFloorPlanIntent, PreComProperty
from mls.serializers_precon import (
    PRECON_DOCUMENT_ENTRY,
    PRECON_DOCUMENT_TYPES,
    PreComBulkUploadResponseSerializer,
    PreComBulkUploadSerializer,
    PreComPropertyDetailSerializer,
    PreComPropertySerializer,
    resolve_precon_document_url,
)
# Same host allowlist and bounded streaming as the estate-document proxy, so
# pre-con documents get identical SSRF / size protections.
from mls.services.estate_documents import _is_allowed_source_url, iter_bounded_content

logger = logging.getLogger(__name__)


PRECON_BULK_COLUMNS = {
    "wp_id",
    "title",
    "slug",
    "content_type",
    "status",
    "price",
    "bedrooms",
    "bathrooms",
    "garages",
    "area",
    "lot_size",
    "latitude",
    "longitude",
    "address",
}


def _clean(value):
    if value is None:
        return None
    if isinstance(value, float) and pd.isna(value):
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


def _to_decimal(value):
    value = _clean(value)
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"invalid decimal value: {value!r}")


def _to_int(value):
    value = _clean(value)
    if value is None:
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        raise ValueError(f"invalid integer value: {value!r}")


def _read_upload_to_dataframe(uploaded_file):
    name = (uploaded_file.name or "").lower()
    data = uploaded_file.read()
    buffer = BytesIO(data)
    if name.endswith((".xlsx", ".xls")):
        return pd.read_excel(buffer)
    if name.endswith(".csv") or not name:
        return pd.read_csv(buffer)
    raise ValueError("Unsupported file type. Upload a .csv, .xlsx, or .xls file.")


class PreComPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 200


class PreComPropertyDetailAPIView(RetrieveAPIView):
    """Retrieve a single pre-construction property by its primary key."""

    queryset = (
        PreComProperty.objects.select_related("content", "content__author")
        .filter(content__status=Content.PUBLISH)
        .prefetch_related(
            "content__taxonomies",
            "content__attachments",
            "content__meta",
        )
    )
    serializer_class = PreComPropertyDetailSerializer
    permission_classes = [AllowAny]
    lookup_field = "pk"


class PreComPropertyRecommendationsAPIView(APIView):
    """Return related pre-construction projects without mixing MLS inventory."""

    permission_classes = [AllowAny]

    def get(self, request, pk):
        try:
            target = (
                PreComProperty.objects.select_related("content")
                .get(pk=pk, content__status=Content.PUBLISH)
            )
        except PreComProperty.DoesNotExist:
            return Response(
                {"detail": "Pre-construction property not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # A non-integer ?limit= used to 500; fall back to the default instead.
        try:
            limit = int(request.query_params.get("limit", "4"))
        except (TypeError, ValueError):
            limit = 4
        limit = max(2, min(limit, 8))
        candidates = list(
            PreComProperty.objects.select_related("content")
            .filter(content__status=Content.PUBLISH)
            .prefetch_related("content__attachments")
            .exclude(pk=target.pk)
            .order_by("-id")[:120]
        )

        target_price = float(target.price) if target.price is not None else None
        target_terms = {
            term
            for term in re.findall(r"[a-z0-9]+", f"{target.content.title} {target.address}".lower())
            if len(term) > 3 and term not in {"homes", "towns", "community", "communities", "the", "with"}
        }

        def score(candidate):
            candidate_terms = set(
                re.findall(r"[a-z0-9]+", f"{candidate.content.title} {candidate.address}".lower())
            )
            shared_terms = len(target_terms & candidate_terms)
            price_score = 0.0
            if target_price and candidate.price is not None:
                delta = abs(float(candidate.price) - target_price) / target_price
                price_score = max(0.0, 1.0 - min(delta, 1.0))
            return (shared_terms * 2) + price_score

        candidates.sort(key=score, reverse=True)
        return Response(
            PreComPropertySerializer(candidates[:limit], many=True).data,
            status=status.HTTP_200_OK,
        )


class PreComFloorPlanIntentAPIView(APIView):
    """Record an authenticated user's request before returning its floor-plan URL."""

    permission_classes = [IsAuthenticated]

    @staticmethod
    def _floor_plan_url(property):
        meta = {item.key: item.value for item in property.content.meta.all()}
        meta_url = str(meta.get("floor_plan_url") or "").strip()
        if meta_url:
            return meta_url

        attachment = next(
            (
                item
                for item in property.content.attachments.all()
                if item.url and "floor" in (item.title or "").lower()
            ),
            None,
        )
        return attachment.url if attachment else ""

    def post(self, request, pk):
        try:
            property = (
                PreComProperty.objects.select_related("content")
                .prefetch_related("content__attachments", "content__meta")
                .get(pk=pk, content__status=Content.PUBLISH)
            )
        except PreComProperty.DoesNotExist:
            return Response(
                {"detail": "Pre-construction property not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not request.user.phone_verified:
            return Response(
                {"detail": "Phone verification is required."},
                status=status.HTTP_403_FORBIDDEN,
            )

        source_url = self._floor_plan_url(property)
        if not source_url:
            return Response(
                {"detail": "Floor plans are unavailable for this property."},
                status=status.HTTP_404_NOT_FOUND,
            )

        intent = PreComFloorPlanIntent.objects.create(
            property=property,
            user=request.user,
            source_url=source_url,
        )
        return Response(
            {"intent_id": intent.id, "access_url": source_url},
            status=status.HTTP_201_CREATED,
        )


PRECON_DOCUMENT_TOKEN_SALT = "precon-document-access"
PRECON_DOCUMENT_UNAVAILABLE = {
    "floor_plan": "Floor plans are not available for this project yet.",
    "price_list": "Pricing is not available for this project yet.",
    "brochure": "A brochure is not available for this project yet.",
    "document": "That document is not available for this project.",
}
# Upstream types safe to render inline from the API origin. Anything else
# (notably text/html or SVG, which can carry script) is forced to download.
PRECON_INLINE_CONTENT_TYPES = (
    "application/pdf",
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
)


def _published_precon(pk):
    return (
        PreComProperty.objects.select_related("content")
        .prefetch_related("content__attachments", "content__meta")
        .get(pk=pk, content__status=Content.PUBLISH)
    )


class PreComDocumentIntentAPIView(APIView):
    """Release a gated pre-con document (floor plan, price list, brochure).

    POST {"type": "floor_plan" | "price_list" | "brochure", "home_type"?: name}.
    ``home_type`` asks for that home type's own floor plan. Requires a
    signed-in user with a verified phone. Returns a short-lived signed proxy
    URL when the source host is allowlisted (ESTATE_DOCUMENT_ALLOWED_HOSTS), so
    the raw document URL never reaches the browser; for any other host it
    falls back to the raw URL, as `floor-plan-intent/` always did.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        doc_type = str(request.data.get("type") or "").strip()
        index = None
        if doc_type == PRECON_DOCUMENT_ENTRY:
            try:
                index = int(request.data.get("index"))
            except (TypeError, ValueError):
                index = -1
            if index < 0:
                return Response({"detail": "index must be a document's position."}, status=status.HTTP_400_BAD_REQUEST)
        elif doc_type not in PRECON_DOCUMENT_TYPES:
            return Response(
                {"detail": "type must be one of floor_plan, price_list, brochure, document."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            property = _published_precon(pk)
        except PreComProperty.DoesNotExist:
            return Response(
                {"detail": "Pre-construction property not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not request.user.phone_verified:
            return Response(
                {"detail": "Verify your phone number to view this document."},
                status=status.HTTP_403_FORBIDDEN,
            )

        home_type = str(request.data.get("home_type") or "").strip()[:255] if doc_type == "floor_plan" else ""
        source_url = resolve_precon_document_url(property.content, doc_type, home_type, index)
        if not source_url:
            return Response(
                {"detail": PRECON_DOCUMENT_UNAVAILABLE[doc_type]},
                status=status.HTTP_404_NOT_FOUND,
            )

        # The intent model has no type column, so only floor-plan requests are
        # recorded; logging a price list as a "floor plan intent" would mislead.
        if doc_type == "floor_plan":
            PreComFloorPlanIntent.objects.create(
                property=property,
                user=request.user,
                source_url=source_url[:3000],
            )

        if not _is_allowed_source_url(source_url):
            return Response({"access_url": source_url}, status=status.HTTP_201_CREATED)

        token = signing.dumps(
            {"property_id": property.pk, "type": doc_type, "user_id": request.user.pk, "home_type": home_type,
             "index": index},
            salt=PRECON_DOCUMENT_TOKEN_SALT,
        )
        proxy_path = reverse("precon-document-proxy")
        return Response(
            {"access_url": request.build_absolute_uri(f"{proxy_path}?token={token}")},
            status=status.HTTP_201_CREATED,
        )


class PreComDocumentProxyAPIView(APIView):
    """Stream a gated pre-con document for a valid short-lived signed token.

    Opened directly by the browser in a new tab, so it takes no auth header;
    the token binds property, document type and user, and expires after
    ESTATE_DOCUMENT_ACCESS_MAX_AGE seconds.
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        not_found = Response({"detail": "Document not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            payload = signing.loads(
                request.query_params.get("token", ""),
                salt=PRECON_DOCUMENT_TOKEN_SALT,
                max_age=settings.ESTATE_DOCUMENT_ACCESS_MAX_AGE,
            )
            property_id = int(payload["property_id"])
            doc_type = str(payload["type"])
            home_type = str(payload.get("home_type") or "")[:255]
            index = payload.get("index")
            index = int(index) if index is not None else None
            int(payload["user_id"])
        except (signing.BadSignature, KeyError, TypeError, ValueError):
            return not_found

        try:
            property = _published_precon(property_id)
        except PreComProperty.DoesNotExist:
            return not_found

        # Re-resolved rather than carried in the token: signed tokens are
        # readable, and the URL is exactly what is being kept private.
        source_url = resolve_precon_document_url(property.content, doc_type, home_type, index)
        if not source_url or not _is_allowed_source_url(source_url):
            return not_found

        try:
            upstream = requests.get(source_url, stream=True, timeout=(5, 20), allow_redirects=False)
        except (requests.ConnectionError, requests.Timeout):
            logger.exception("Pre-con document service unavailable for %s", property_id)
            return Response(
                {"detail": "External document service unavailable."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except requests.RequestException:
            logger.exception("Unable to fetch pre-con document for %s", property_id)
            return Response(
                {"detail": "Upstream document fetch failed."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        if upstream.status_code != 200:
            upstream.close()
            return Response(
                {"detail": "Upstream document fetch failed."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        try:
            content_length = int(upstream.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            content_length = 0
        if content_length > settings.ESTATE_DOCUMENT_MAX_BYTES:
            upstream.close()
            return Response(
                {"detail": "Document exceeds the response size limit."},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )

        content_type = (upstream.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        inline = content_type in PRECON_INLINE_CONTENT_TYPES
        response = StreamingHttpResponse(
            iter_bounded_content(upstream),
            content_type=content_type if inline else "application/octet-stream",
        )
        filename = f"precon-{property_id}-{doc_type.replace('_', '-')}"
        disposition = "inline" if inline else "attachment"
        response["Content-Disposition"] = f'{disposition}; filename="{filename}"'
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response


PRECON_HISTORY_FILTER_KEYS = frozenset(
    {
        "cities",
        "city",
        "search",
        "beds_min",
        "bedrooms",
        "baths_min",
        "bathrooms",
        "price_min",
        "price_max",
    }
)


def _precon_parse_decimal(raw) -> Decimal | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text in {"null", "undefined"}:
        return None
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError):
        return None


def _precon_parse_int(raw) -> int | None:
    value = _precon_parse_decimal(raw)
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _precon_explicit_cities(params) -> list[str]:
    """Cities from frontend search history only — never IP."""
    from mls.services.visitor_place import parse_cities_param

    cities = parse_cities_param(params.get("cities") or params.get("city"))
    if cities:
        return cities
    # Free-text search/city that did not canonicalize still counts as a place filter.
    place = (params.get("city") or params.get("search") or "").strip()
    if place and place.lower() not in {"null", "undefined"}:
        return [place]
    return []


def _precon_has_search_history(params) -> bool:
    for key in PRECON_HISTORY_FILTER_KEYS:
        raw = params.get(key)
        if raw is None:
            continue
        if str(raw).strip() not in {"", "null", "undefined"}:
            return True
    return False


def _precon_place_q(cities: list[str]) -> Q:
    place_q = Q()
    for city in cities:
        place_q |= (
            Q(address__icontains=city)
            | Q(content__title__icontains=city)
            | Q(developer_name__icontains=city)
        )
    return place_q


class PreComDealsAPIView(APIView):
    """Homepage Pre-Construction Deals rail.

    GET /api/mls/precon-properties/deals/

    Order: team pins (published, not sold out) → search-history matches
    (cities + beds/baths/price) or near-visitor IP city → newest fill.
    ``deal_source``: pinned | history | local | newest.
    """

    permission_classes = [AllowAny]

    @extend_schema(
        tags=["Pre-construction"],
        summary="Homepage pre-construction deals rail",
        auth=[],
    )
    def get(self, request):
        from mls.services.precon_deals import (
            PRECON_DEALS_DEFAULT_LIMIT,
            build_precon_deals,
        )

        try:
            limit = max(
                1,
                min(int(request.query_params.get("limit", PRECON_DEALS_DEFAULT_LIMIT)), 12),
            )
        except (TypeError, ValueError):
            return Response({"error": "limit must be an integer."}, status=status.HTTP_400_BAD_REQUEST)
        fill = str(request.query_params.get("fill", "true")).lower() not in {"0", "false", "no"}
        return Response(build_precon_deals(request, limit=limit, fill=fill))


class PreComPropertyListAPIView(ListAPIView):
    """Paginated list of pre-construction properties.

    Only published projects are public. The endpoint is intentionally not
    response-cached: a manual admin save should appear on the frontend
    immediately.

    Query params:
    - ``ordering``: ``newest`` (latest published first), ``featured``
      (admin-pinned projects in ``featured_order``, then newest). Omitted
      keeps the historical ``-id`` order.
    - ``exclude_stage``: comma-separated ``sales_stage`` values to drop,
      e.g. ``sold_out``.
    - ``cities`` / ``city`` / ``search``: match address, title or developer
      (case-insensitive). ``cities`` accepts a CSV. IP city is never implied.
    - ``beds_min`` / ``bedrooms``, ``baths_min`` / ``bathrooms``,
      ``price_min`` / ``price_max``: last-search numeric filters for the
      homepage precon deals rail.
    """

    ORDERINGS = {
        "newest": (F("content__published_at").desc(nulls_last=True), "-id"),
        "featured": (
            "-is_featured",
            F("featured_order").asc(nulls_last=True),
            F("content__published_at").desc(nulls_last=True),
            "-id",
        ),
    }

    queryset = (
        PreComProperty.objects.select_related("content")
        .filter(content__status=Content.PUBLISH)
        .prefetch_related("content__attachments")
        .only(
            "id",
            "price",
            "bedrooms",
            "bathrooms",
            "garages",
            "area",
            "lot_size",
            "latitude",
            "longitude",
            "address",
            "developer_name",
            "sales_stage",
            "is_featured",
            "featured_order",
            "content__id",
            "content__wp_id",
            "content__title",
            "content__slug",
            "content__status",
            "content__published_at",
        )
        .order_by("-id")
    )
    serializer_class = PreComPropertySerializer
    pagination_class = PreComPagination
    permission_classes = [AllowAny]

    def get_queryset(self):
        qs = super().get_queryset()
        params = self.request.query_params
        stages = [s.strip() for s in (params.get("exclude_stage") or "").split(",") if s.strip()]
        if stages:
            qs = qs.exclude(sales_stage__in=stages)

        cities = _precon_explicit_cities(params)
        if cities:
            qs = qs.filter(_precon_place_q(cities))

        beds_min = _precon_parse_int(params.get("beds_min") or params.get("bedrooms"))
        if beds_min is not None:
            qs = qs.filter(bedrooms__gte=beds_min)

        baths_min = _precon_parse_decimal(params.get("baths_min") or params.get("bathrooms"))
        if baths_min is not None:
            qs = qs.filter(bathrooms__gte=baths_min)

        price_min = _precon_parse_decimal(params.get("price_min"))
        if price_min is not None:
            qs = qs.filter(price__gte=price_min)
        price_max = _precon_parse_decimal(params.get("price_max"))
        if price_max is not None:
            qs = qs.filter(price__lte=price_max)

        ordering = self.ORDERINGS.get((params.get("ordering") or "").strip().lower())
        if ordering:
            qs = qs.order_by(*ordering)
        return qs

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        params = request.query_params
        cities = _precon_explicit_cities(params)
        # Echo canonical cities when parse succeeded; otherwise the raw place tokens.
        from mls.services.visitor_place import parse_cities_param

        echoed = parse_cities_param(params.get("cities") or params.get("city")) or cities
        if isinstance(response.data, dict):
            response.data["has_search_history"] = _precon_has_search_history(params)
            response.data["cities"] = echoed
        return response


class PreComPropertyBulkUploadAPIView(APIView):
    """
    Accepts a CSV or Excel file and upserts PreComProperty rows.

    Each row must include a ``wp_id`` that identifies the underlying Content.
    A new Content record is created on first import; subsequent uploads with
    the same ``wp_id`` update the existing PreComProperty in place.
    """

    parser_classes = [MultiPartParser, FormParser]
    # Imports create and change public project pages. Rows are published by
    # default and a row's status can also unpublish or archive a project, so
    # the upload needs every non-destructive pre-con permission.
    permission_classes = [ModulePermission]
    access_module = "precon"
    access_actions = {"POST": ["add", "edit", "publish", "unpublish", "archive"]}

    @extend_schema(
        request=PreComBulkUploadSerializer,
        responses={
            200: PreComBulkUploadResponseSerializer,
            400: OpenApiResponse(description="Malformed upload"),
        },
    )
    def post(self, request):
        serializer = PreComBulkUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        uploaded = serializer.validated_data["file"]

        try:
            df = _read_upload_to_dataframe(uploaded)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.exception("Failed to parse pre-con upload")
            return Response(
                {"detail": f"Could not parse file: {exc}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if "wp_id" not in df.columns:
            return Response(
                {"detail": "Missing required column: wp_id"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Parse all rows into memory first — no DB traffic in this loop.
        parsed_rows = []
        errors = []
        seen_wp_ids = set()

        for idx, row in df.iterrows():
            row_number = int(idx) + 2
            row_dict = row.to_dict()
            try:
                wp_id = _to_int(row_dict.get("wp_id"))
                if wp_id is None:
                    raise ValueError("wp_id is required")
                if wp_id in seen_wp_ids:
                    raise ValueError(f"duplicate wp_id in file: {wp_id}")
                seen_wp_ids.add(wp_id)

                title = _clean(row_dict.get("title")) or f"Property {wp_id}"
                slug = _clean(row_dict.get("slug")) or slugify(title)

                content_data = {
                    "wp_id": wp_id,
                    "content_type": _clean(row_dict.get("content_type"))
                    or Content.PROPERTY,
                    "title": title,
                    "slug": slug,
                    "status": _clean(row_dict.get("status")) or "publish",
                }
                property_data = {
                    "price": _to_decimal(row_dict.get("price")),
                    "bedrooms": _to_int(row_dict.get("bedrooms")),
                    "bathrooms": _to_decimal(row_dict.get("bathrooms")),
                    "garages": _to_int(row_dict.get("garages")),
                    "area": _to_decimal(row_dict.get("area")),
                    "lot_size": _to_decimal(row_dict.get("lot_size")),
                    "latitude": _to_decimal(row_dict.get("latitude")),
                    "longitude": _to_decimal(row_dict.get("longitude")),
                    "address": _clean(row_dict.get("address")) or "",
                }
                parsed_rows.append(
                    {"content": content_data, "property": property_data}
                )
            except Exception as exc:
                errors.append(
                    {
                        "row": row_number,
                        "wp_id": str(row_dict.get("wp_id", "")),
                        "error": str(exc),
                    }
                )

        if not parsed_rows:
            return Response(
                {
                    "created": 0,
                    "updated": 0,
                    "skipped": len(errors),
                    "errors": errors,
                },
                status=status.HTTP_200_OK,
            )

        wp_ids = [r["content"]["wp_id"] for r in parsed_rows]
        content_fields = ["content_type", "title", "slug", "status"]
        property_fields = [
            "price",
            "bedrooms",
            "bathrooms",
            "garages",
            "area",
            "lot_size",
            "latitude",
            "longitude",
            "address",
        ]

        created = 0
        updated = 0

        with transaction.atomic():
            # 1) Single query: existing Content by wp_id.
            existing_content = {
                c.wp_id: c for c in Content.objects.filter(wp_id__in=wp_ids)
            }

            contents_to_create = []
            contents_to_update = []
            for r in parsed_rows:
                cdata = r["content"]
                existing = existing_content.get(cdata["wp_id"])
                if existing:
                    for f in content_fields:
                        setattr(existing, f, cdata[f])
                    contents_to_update.append(existing)
                else:
                    contents_to_create.append(Content(**cdata))

            # 2) Bulk create new Content rows (Postgres populates PKs).
            if contents_to_create:
                Content.objects.bulk_create(contents_to_create)
            # 3) Bulk update existing Content rows.
            if contents_to_update:
                Content.objects.bulk_update(contents_to_update, content_fields)

            content_by_wp_id = {c.wp_id: c for c in contents_to_update}
            for c in contents_to_create:
                content_by_wp_id[c.wp_id] = c

            content_ids = [c.pk for c in content_by_wp_id.values()]

            # 4) Single query: existing PreComProperty by content_id.
            existing_props = {
                p.content_id: p
                for p in PreComProperty.objects.filter(content_id__in=content_ids)
            }

            props_to_create = []
            props_to_update = []
            for r in parsed_rows:
                content_obj = content_by_wp_id[r["content"]["wp_id"]]
                pdata = r["property"]
                existing_prop = existing_props.get(content_obj.pk)
                if existing_prop:
                    for f in property_fields:
                        setattr(existing_prop, f, pdata[f])
                    props_to_update.append(existing_prop)
                    updated += 1
                else:
                    props_to_create.append(
                        PreComProperty(content=content_obj, **pdata)
                    )
                    created += 1

            # 5) Bulk create/update PreComProperty rows.
            if props_to_create:
                PreComProperty.objects.bulk_create(props_to_create)
            if props_to_update:
                PreComProperty.objects.bulk_update(props_to_update, property_fields)

        payload = {
            "created": created,
            "updated": updated,
            "skipped": len(errors),
            "errors": errors,
        }
        return Response(payload, status=status.HTTP_200_OK)
