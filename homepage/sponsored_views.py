"""Sponsored listings: public list + Studio settings and pickers."""

from __future__ import annotations

from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from homepage.models import SponsoredListingsConfig
from homepage.services import sponsored
from mls.serializers import PropertySerializer
from access.permissions import ModulePermission

PUBLIC_MAX_PAGE_SIZE = 48
CACHE_SECONDS = 300
# A stale copy is served (and rebuilt in the background) for this long.
KEEP_SECONDS = 24 * 60 * 60
PREVIEW_SIZE = 8


def _int(value, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def _cards(rows, request, pinned_ids: set[int]) -> list[dict]:
    data = PropertySerializer(rows, many=True, context={"request": request}).data
    return [{**item, "badge": "Sponsored", "is_sponsored": True, "is_pinned": row.id in pinned_ids} for item, row in zip(data, rows)]


def config_payload(config: SponsoredListingsConfig) -> dict:
    return {
        "brokerages": config.brokerages or [],
        "agents": config.agents or [],
        "mls_numbers": config.mls_numbers or [],
        "excluded_mls_numbers": config.excluded_mls_numbers or [],
        "cities": config.cities or [],
        "transaction": config.transaction,
        "property_class": config.property_class,
        "sort": config.sort,
        "updated_at": config.updated_at.isoformat() if config.updated_at else None,
    }


class PublicSponsoredListingsView(APIView):
    """GET ?page=&page_size= — pinned listings first, then the rule matches."""

    permission_classes = [AllowAny]
    authentication_classes: list = []

    def get(self, request):
        page = _int(request.query_params.get("page"), 1, 1, 10_000)
        page_size = _int(request.query_params.get("page_size"), 24, 1, PUBLIC_MAX_PAGE_SIZE)
        from homepage import content_versions
        from mls.services.swr_cache import swr_get

        def build() -> dict:
            config = SponsoredListingsConfig.load()
            rows, total, pinned_count = sponsored.sponsored_page(config, offset=(page - 1) * page_size, limit=page_size)
            pinned_ids = {p.id for p in sponsored.pinned_listings()} if pinned_count else set()
            return {
                "count": total,
                "page": page,
                "page_size": page_size,
                "pinned_count": pinned_count,
                "results": _cards(rows, request, pinned_ids),
            }

        # No database read on a cache hit: settings and pin saves bump these
        # versions (homepage/content_versions.py), so changes still show at
        # once, and a busy database can't hold the homepage rail up.
        key = (
            f"sponsored:v2:{content_versions.version('sponsored-settings')}:"
            f"{content_versions.version('rail:' + sponsored.PIN_RAIL)}:{page}:{page_size}"
        )
        return Response(swr_get(key, build, fresh=CACHE_SECONDS, keep=KEEP_SECONDS))


class StudioSponsoredSettingsView(APIView):
    """GET settings + preview (promotions.view). PUT replaces the settings (promotions.edit)."""

    permission_classes = [ModulePermission]
    access_module = "promotions"

    def _response(self, request, config):
        rows, total, pinned_count = sponsored.sponsored_page(config, offset=0, limit=PREVIEW_SIZE)
        pinned_ids = {p.id for p in sponsored.pinned_listings()}
        return Response(
            {
                "settings": config_payload(config),
                "preview": {
                    "count": total,
                    "pinned_count": pinned_count,
                    "matching_count": total - pinned_count,
                    "results": _cards(rows, request, pinned_ids),
                },
            }
        )

    def get(self, request):
        return self._response(request, SponsoredListingsConfig.load())

    def put(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        config = SponsoredListingsConfig.load()
        try:
            if "brokerages" in data:
                config.brokerages = sponsored.clean_texts(data["brokerages"], label="Brokerages")
            if "agents" in data:
                config.agents = sponsored.clean_agents(data["agents"])
            if "mls_numbers" in data:
                config.mls_numbers = sponsored.clean_mls_numbers(data["mls_numbers"], label="MLS® numbers")
            if "excluded_mls_numbers" in data:
                config.excluded_mls_numbers = sponsored.clean_mls_numbers(
                    data["excluded_mls_numbers"], label="Hidden MLS® numbers"
                )
            if "cities" in data:
                config.cities = sponsored.clean_texts(data["cities"], label="Cities", limit=50)
        except ValueError as error:
            return Response({"detail": str(error)}, status=status.HTTP_400_BAD_REQUEST)
        if "transaction" in data:
            if data["transaction"] not in SponsoredListingsConfig.Transaction.values:
                return Response({"detail": "Choose sale, rent or both."}, status=status.HTTP_400_BAD_REQUEST)
            config.transaction = data["transaction"]
        if "property_class" in data:
            if data["property_class"] not in SponsoredListingsConfig.PropertyClass.values:
                return Response(
                    {"detail": "Choose any type, residential or commercial."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            config.property_class = data["property_class"]
        if "sort" in data:
            if data["sort"] not in SponsoredListingsConfig.Sort.values:
                return Response({"detail": "Choose a sort order."}, status=status.HTTP_400_BAD_REQUEST)
            config.sort = data["sort"]
        config.save()
        return self._response(request, config)


class StudioSponsoredBrokeragesView(APIView):
    """GET ?q= — brokerage names with active listing counts (promotions.view)."""

    permission_classes = [ModulePermission]
    access_module = "promotions"

    def get(self, request):
        query = (request.query_params.get("q") or "").strip()[:80]
        return Response({"results": sponsored.brokerage_suggestions(query)})


class StudioSponsoredAgentsView(APIView):
    """GET ?q=<name or agent id>&brokerage=<name> — agents with active listings (promotions.view)."""

    permission_classes = [ModulePermission]
    access_module = "promotions"

    def get(self, request):
        query = (request.query_params.get("q") or "").strip()[:80]
        brokerage = (request.query_params.get("brokerage") or "").strip()[:200]
        return Response({"results": sponsored.agent_suggestions(query, brokerage)})
