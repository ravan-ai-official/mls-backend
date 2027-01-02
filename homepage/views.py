"""Homepage API (/api/home/…). Views are thin: parse, call a service, shape.

Reads are public and cached by the services; writes are throttled. Every
AMPRE-backed read answers 503 with a readable message when the upstream is
down and nothing is cached — the frontend then shows its unavailable state
rather than an empty section that looks like "no data".
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.core.mail import send_mail

from backend.email_layout import button, details, paragraph, quote, render_email, site_url
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from mls.services.request_meta import client_ip

from .models import (
    BuyerIncentive,
    CommunityImage,
    NearbyAlert,
    NewsArticle,
    NewsletterSubscriber,
    Partner,
)
from .serializers import (
    BuyerIncentiveSerializer,
    CommunityImageSerializer,
    NearbyAlertCreateSerializer,
    NearbyAlertSerializer,
    NewsArticleSerializer,
    NewsletterSubscribeSerializer,
    PartnerSerializer,
    TokenSerializer,
)
from .services import feeds
from .services.subscriptions import (
    MAX_ALERTS_PER_EMAIL,
    NEARBY_CONSENT_TEXT,
    listings_near,
    subscribe_newsletter,
    unsubscribe_url,
)

logger = logging.getLogger(__name__)


def _int_param(request, name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(request.query_params.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


_client_ip = client_ip


def _unavailable(message: str) -> Response:
    return Response({"error": message}, status=status.HTTP_503_SERVICE_UNAVAILABLE)


class PublicView(APIView):
    permission_classes = [AllowAny]
    authentication_classes: list = []


class PublicAuthenticatedOptionalView(APIView):
    """AllowAny but still parse JWT so sold rails can detect logged-in users."""

    permission_classes = [AllowAny]


# --------------------------------------------------------------------------
# Editorial content
# --------------------------------------------------------------------------


class BuyerIncentiveListView(PublicView):
    def get(self, request):
        rows = BuyerIncentive.objects.filter(is_active=True)
        return Response({"results": BuyerIncentiveSerializer(rows, many=True).data})


class PartnerListView(PublicView):
    def get(self, request):
        rows = Partner.objects.filter(is_active=True)
        return Response({"results": PartnerSerializer(rows, many=True).data})


class CommunityImageListView(PublicView):
    def get(self, request):
        return Response({"results": CommunityImageSerializer(CommunityImage.objects.all(), many=True).data})


class NewsListView(PublicView):
    def get(self, request):
        # 48: the /news page and story pages look stories up in this list.
        limit = _int_param(request, "limit", 3, 1, 48)
        # Feed news only (no hand-entered items), with a picture, newest first:
        # the section refreshes itself as the hourly ingest brings in new stories.
        # Stories hidden one by one, or with their whole source, stay out.
        rows = (
            NewsArticle.objects.filter(
                is_hidden=False, source__is_hidden=False, source__feed_url__startswith="http"
            )
            .exclude(image_url="")
            .select_related("source")[:limit]
        )
        return Response({"results": NewsArticleSerializer(rows, many=True).data})


# --------------------------------------------------------------------------
# Derived feeds
# --------------------------------------------------------------------------


class InvestorPicksView(PublicView):
    """Homepage high-return rail (limit=3) and /high-return view-all (higher limit).

    Do not pass listing filters here — the page is the feed itself (pins + yield fill).
    """

    def get(self, request):
        # Cap 48 so the dedicated view-all page can show the full ranked set.
        limit = _int_param(request, "limit", 3, 1, 48)
        city = (request.query_params.get("city") or "").strip() or None
        return Response(feeds.investor_picks(limit=limit, city=city))


class MarketDealsView(PublicAuthenticatedOptionalView):
    """Price drops. The earlier price needs an account (VOW data)."""

    def get(self, request):
        from mls.services.sold_access import viewer_can_view_sold

        try:
            payload = feeds.market_deals(limit=_int_param(request, "limit", 4, 1, 12))
        except feeds.FeedUnavailable:
            return _unavailable("Deals are temporarily unavailable.")
        if not viewer_can_view_sold(request.user):
            hide = ("original_price", "drop_amount", "drop_pct", "changed_on")
            payload = {**payload, "sold_locked": True, "results": [
                {key: (None if key in hide else value) for key, value in row.items()} for row in payload["results"]
            ]}
        return Response(payload)


class SoldBelowPurchaseView(PublicAuthenticatedOptionalView):
    """Homepage rail (limit=3) and sold-below view-all page (higher limit)."""

    def get(self, request):
        from mls.services.sold_access import redact_repeat_sale_feed, viewer_can_view_sold
        from mls.services.visitor_place import cities_for_request

        # Signed-out viewers get the same cards, locked: no prices or dates.
        can_view_sold = viewer_can_view_sold(request.user)

        # Homepage uses 3; view-all page can request more.
        limit = _int_param(request, "limit", 3, 1, 48)
        cities = cities_for_request(request)
        raw_cities = (request.query_params.get("cities") or "").strip()
        if raw_cities:
            cities = [c.strip() for c in raw_cities.split(",") if c.strip()]
        city = (request.query_params.get("city") or "").strip() or None
        payload = feeds.sold_below_purchase(
            limit=limit,
            city=city,
            cities=cities or None,
        )
        return Response(payload if can_view_sold else redact_repeat_sale_feed(payload))


class ProfitableInvestmentsView(PublicAuthenticatedOptionalView):
    """Homepage rail (limit=3) and /profitable-investments view-all (higher limit)."""

    def get(self, request):
        from mls.services.sold_access import redact_repeat_sale_feed, viewer_can_view_sold
        from mls.services.visitor_place import cities_for_request

        # Signed-out viewers get the same cards, locked: no prices or dates.
        can_view_sold = viewer_can_view_sold(request.user)

        limit = _int_param(request, "limit", 3, 1, 48)
        cities = cities_for_request(request)
        city = (request.query_params.get("city") or "").strip() or None
        payload = feeds.profitable_investments(
            limit=limit,
            city=city,
            cities=cities or None,
        )
        return Response(payload if can_view_sold else redact_repeat_sale_feed(payload))


class MarketSnapshotView(PublicAuthenticatedOptionalView):
    """Public active-listing KPIs; sold / DOM / sale-to-list require login."""

    def get(self, request):
        from mls.services.sold_access import viewer_can_view_sold

        try:
            payload = feeds.market_snapshot("gta")
        except feeds.FeedUnavailable:
            return _unavailable("Market data is temporarily unavailable.")
        if viewer_can_view_sold(request.user):
            return Response(payload)
        locked = dict(payload or {})
        for key in (
            "median_sold_price",
            "median_sold_price_change_pct",
            "avg_days_on_market",
            "sale_to_list_ratio",
            "over_asking_share",
            "units_sold",
            "units_sold_change_pct",
        ):
            if key in locked:
                locked[key] = None
        locked["sold_locked"] = True
        locked["sold_login_required"] = True
        locked["access"] = "login_required"
        return Response(locked)


class NearbyActivityView(PublicView):
    """New listings around a point — the feed beside the neighbour-alert form."""

    def get(self, request):
        try:
            lat = float(request.query_params["lat"])
            lng = float(request.query_params["lng"])
        except (KeyError, TypeError, ValueError):
            return Response({"error": "lat and lng are required."}, status=status.HTTP_400_BAD_REQUEST)
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            return Response({"error": "lat/lng out of range."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            radius = min(max(float(request.query_params.get("radius_km", 1)), 0.2), 5.0)
        except (TypeError, ValueError):
            radius = 1.0
        limit = _int_param(request, "limit", 4, 1, 12)
        since = timezone.now() - timedelta(days=30)
        results = listings_near(lat, lng, radius, since=since, limit=limit)
        return Response({"results": [item.__dict__ for item in results], "radius_km": radius})


class NeighbourActivityView(PublicAuthenticatedOptionalView):
    """Mixed Just Listed / Price Drop / Open House / Sold cards for the
    homepage neighbour-alerts preview. Prefers visitor cities."""

    def get(self, request):
        from mls.services.visitor_place import cities_for_request

        import hashlib

        from mls.services.swr_cache import swr_get

        limit = _int_param(request, "limit", 4, 1, 12)
        cities = cities_for_request(request) or []
        # ~8 queries over the GTA's cities, the same for everyone in an area:
        # cached per city set, served stale while one refresh runs.
        digest = hashlib.md5("|".join(sorted(c.lower() for c in cities)).encode()).hexdigest()
        payload = swr_get(
            f"neighbour-activity:v2:{limit}:{digest}",
            lambda: feeds.neighbour_activity(limit=limit, cities=cities or None),
            fresh=NEIGHBOUR_ACTIVITY_FRESH_SECONDS,
            keep=NEIGHBOUR_ACTIVITY_KEEP_SECONDS,
        )
        from mls.services.sold_access import viewer_can_view_sold

        if not viewer_can_view_sold(request.user):
            # Sale prices and dates, and when a price changed, need an account.
            hide = {"Just Sold": ("list_price", "occurred_at"), "Price Drop": ("occurred_at",)}
            payload = {**payload, "results": [
                {**row, **{key: None for key in hide.get(row["event"], ())}, "sold_locked": row["event"] == "Just Sold"}
                for row in payload["results"]
            ]}
        return Response(payload)


NEIGHBOUR_ACTIVITY_FRESH_SECONDS = 5 * 60
NEIGHBOUR_ACTIVITY_KEEP_SECONDS = 60 * 60


# --------------------------------------------------------------------------
# Subscriptions
# --------------------------------------------------------------------------


class NewsletterSubscribeView(APIView):
    """Anonymous sign-up is allowed (it's a homepage form), so it's throttled
    and always answers the same way — whether the address was new or already
    subscribed is not revealed."""

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "home_subscribe"

    def post(self, request):
        serializer = NewsletterSubscribeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = request.user if request.user.is_authenticated else None
        subscriber, created = subscribe_newsletter(
            email=serializer.validated_data["email"],
            source=serializer.validated_data["source"],
            ip_address=_client_ip(request),
            user=user,
        )
        if created:
            unsubscribe = unsubscribe_url("newsletter", subscriber.token)
            _send_quietly(
                subject="You're subscribed to the HomeAtlas newsletter",
                body=(
                    "Thanks for subscribing. You'll get GTA market updates and new-listing highlights.\n\n"
                    "If you didn't sign up, or change your mind, unsubscribe here:\n"
                    f"{unsubscribe}\n"
                ),
                to=subscriber.email,
                html=render_email(
                    eyebrow="Newsletter",
                    heading="You're subscribed",
                    greeting="Hi there,",
                    preheader="GTA market updates and new-listing highlights, straight to your inbox.",
                    blocks=[
                        paragraph(
                            "Thanks for subscribing to the HomeAtlas newsletter. You'll get GTA market "
                            "updates and new-listing highlights."
                        ),
                        button("Explore homes", f"{site_url()}/listings"),
                    ],
                    footer_reason="Didn't sign up, or changed your mind?",
                    unsubscribe_url=unsubscribe,
                ),
            )
            from mls.services.lead_ghl import push_lead_to_ghl

            push_lead_to_ghl(
                email=subscriber.email,
                first_name=getattr(user, "first_name", "") if user else "",
                last_name=getattr(user, "last_name", "") if user else "",
                source="newsletter",
                tags=["newsletter"],
                note=f"Newsletter sign-up from {subscriber.source}.",
                user=user,
            )
        return Response({"subscribed": True}, status=status.HTTP_201_CREATED)


class NearbyAlertListCreateView(APIView):
    """Signed-in only: an alert emails whoever it names, so an anonymous form
    would let anyone enrol a stranger's inbox."""

    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "home_subscribe"

    def get_throttles(self):
        # Only creating is rate-limited; listing your own alerts is free.
        return super().get_throttles() if self.request.method == "POST" else []

    def get(self, request):
        rows = NearbyAlert.objects.filter(user=request.user, is_active=True)
        return Response({"results": NearbyAlertSerializer(rows, many=True).data})

    def post(self, request):
        serializer = NearbyAlertCreateSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            active = NearbyAlert.objects.select_for_update().filter(email=data["email"], is_active=True)
            if active.count() >= MAX_ALERTS_PER_EMAIL:
                return Response(
                    {"error": f"You can follow up to {MAX_ALERTS_PER_EMAIL} locations. Remove one first."},
                    status=status.HTTP_409_CONFLICT,
                )
            alert = NearbyAlert.objects.create(
                user=data["user"],
                email=data["email"],
                label=data["label"],
                latitude=data["latitude"],
                longitude=data["longitude"],
                radius_km=data["radius_km"],
                consent_at=timezone.now(),
                consent_text=NEARBY_CONSENT_TEXT,
            )
        from mls.services.lead_ghl import push_lead_to_ghl

        push_lead_to_ghl(
            email=alert.email,
            first_name=getattr(alert.user, "first_name", ""),
            last_name=getattr(alert.user, "last_name", ""),
            source="neighbour-alert",
            tags=["neighbour-alert"],
            note=(
                f"Location: {alert.label}\n"
                f"Radius: {alert.radius_km} km"
            ),
            user=alert.user,
        )
        return Response(
            {"id": alert.pk, "label": alert.label, "radius_km": float(alert.radius_km)},
            status=status.HTTP_201_CREATED,
        )


class NearbyAlertDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, pk: int):
        updated = NearbyAlert.objects.filter(pk=pk, user=request.user, is_active=True).update(is_active=False)
        if not updated:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)


class UnsubscribeView(PublicView):
    """One-click unsubscribe from an email link. Idempotent, and an unknown
    token gets the same 200 so tokens can't be probed."""

    def post(self, request):
        serializer = TokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        kind, token = serializer.validated_data["kind"], serializer.validated_data["token"]
        now = timezone.now()
        if kind == "newsletter":
            NewsletterSubscriber.objects.filter(token=token, unsubscribed_at__isnull=True).update(unsubscribed_at=now)
        else:
            NearbyAlert.objects.filter(token=token, is_active=True).update(is_active=False)
        return Response({"unsubscribed": True})


class FeedbackCreateView(APIView):
    """POST /api/home/feedback/ — the site's feedback form.

    Open to guests (email optional) and throttled. Stored for the admin; the
    team inbox gets a copy when REALTOR_INBOX_EMAIL is set. Feedback is not a
    sales lead, so it never goes to the CRM.
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "feedback"

    def post(self, request):
        from .models import Feedback
        from .serializers import FeedbackSerializer

        serializer = FeedbackSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if data.get("website"):
            # Bot filled the honeypot: answer as if saved, store nothing.
            return Response({"received": True}, status=status.HTTP_201_CREATED)

        user = request.user if request.user.is_authenticated else None
        email = data.get("email") or (user.email if user else "")
        feedback = Feedback.objects.create(
            message=data["message"],
            email=email,
            user=user,
            page_url=data.get("page_url") or "",
            user_agent=(request.META.get("HTTP_USER_AGENT") or "")[:300],
            ip_address=_client_ip(request),
        )
        inbox = (getattr(settings, "REALTOR_INBOX_EMAIL", "") or "").strip()
        if inbox:
            _send_quietly(
                subject="New website feedback",
                body=(
                    f"{feedback.message}\n\n"
                    f"Reply to: {feedback.email or 'not given'}\n"
                    f"Signed in: {user.email if user else 'no'}\n"
                    f"Page: {feedback.page_url or 'unknown'}\n"
                ),
                to=inbox,
                html=render_email(
                    eyebrow="Team notice",
                    heading="New website feedback",
                    preheader=feedback.message[:120],
                    blocks=[
                        quote(feedback.message, "Message"),
                        details([
                            ("Reply to", feedback.email or "not given"),
                            ("Signed in", user.email if user else "no"),
                            ("Page", feedback.page_url or "unknown", feedback.page_url or ""),
                        ]),
                    ],
                ),
            )
        return Response({"received": True}, status=status.HTTP_201_CREATED)


def _send_quietly(*, subject: str, body: str, to: str, html: str | None = None) -> None:
    """A failed welcome email must not fail the sign-up that triggered it."""
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [to], fail_silently=False, html_message=html)
    except Exception:  # noqa: BLE001
        logger.exception("Homepage email to %s failed", to)
