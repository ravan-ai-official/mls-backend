"""Sponsored listings: public list + Studio settings and pickers."""

from __future__ import annotations

from django.core.cache import cache
from django.db.models import Max
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from homepage.models import HomepageRailPin, SponsoredListingsConfig
from homepage.services import sponsored
from mls.serializers import PropertySerializer
from vlog.permissions import IsStaffUser

PUBLIC_MAX_PAGE_SIZE = 48
CACHE_SECONDS = 60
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
        "sort": config.sort,
        "include_brokerage_listings": config.include_brokerage_listings,
        "updated_at": config.updated_at.isoformat() if config.updated_at else None,
    }


class PublicSponsoredListingsView(APIView):
    """GET ?page=&page_size= — pinned listings first, then the rule matches."""

    permission_classes = [AllowAny]
    authentication_classes: list = []

    def get(self, request):
        page = _int(request.query_params.get("page"), 1, 1, 10_000)
        page_size = _int(request.query_params.get("page_size"), 24, 1, PUBLIC_MAX_PAGE_SIZE)
        config = SponsoredListingsConfig.load()
        pins_changed = HomepageRailPin.objects.filter(rail=sponsored.PIN_RAIL).aggregate(m=Max("updated_at"))["m"]
        key = f"sponsored:v1:{config.updated_at.timestamp() if config.updated_at else 0}:{pins_changed}:{page}:{page_size}"
        cached = cache.get(key)
        if cached is not None:
            return Response(cached)
        rows, total, pinned_count = sponsored.sponsored_page(config, offset=(page - 1) * page_size, limit=page_size)
        pinned_ids = {p.id for p in sponsored.pinned_listings()} if pinned_count else set()
        payload = {
            "count": total,
            "page": page,
            "page_size": page_size,
            "pinned_count": pinned_count,
            "include_brokerage_listings": config.include_brokerage_listings,
            "results": _cards(rows, request, pinned_ids),
        }
        cache.set(key, payload, CACHE_SECONDS)
        return Response(payload)


class StudioSponsoredSettingsView(APIView):
    """GET settings + preview. PUT replaces the settings (every field optional)."""

    permission_classes = [IsStaffUser]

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
        if "sort" in data:
            if data["sort"] not in SponsoredListingsConfig.Sort.values:
                return Response({"detail": "Choose a sort order."}, status=status.HTTP_400_BAD_REQUEST)
            config.sort = data["sort"]
        if "include_brokerage_listings" in data:
            if not isinstance(data["include_brokerage_listings"], bool):
                return Response({"detail": "include_brokerage_listings must be true or false."}, status=400)
            config.include_brokerage_listings = data["include_brokerage_listings"]
        config.save()
        return self._response(request, config)


class StudioSponsoredBrokeragesView(APIView):
    """GET ?q= — brokerage names with active listing counts."""

    permission_classes = [IsStaffUser]

    def get(self, request):
        query = (request.query_params.get("q") or "").strip()[:80]
        return Response({"results": sponsored.brokerage_suggestions(query)})


class StudioSponsoredAgentsView(APIView):
    """GET ?q=<name or agent id>&brokerage=<name> — agents with active listings."""

    permission_classes = [IsStaffUser]

    def get(self, request):
        query = (request.query_params.get("q") or "").strip()[:80]
        brokerage = (request.query_params.get("brokerage") or "").strip()[:200]
        return Response({"results": sponsored.agent_suggestions(query, brokerage)})
