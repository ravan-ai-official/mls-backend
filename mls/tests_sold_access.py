from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from mls.models import Property, PropertySnapshot
from mls.services.sold_access import (
    is_sold_property,
    is_vow_restricted_property,
    locked_sold_feed_stub,
    locked_sold_query_payload,
    redact_sold_history_payload,
    redact_sold_property_payload,
    request_is_sold_query,
    viewer_can_view_sold,
)


class SoldAccessHelperTests(SimpleTestCase):
    def test_viewer_can_view_sold(self):
        class Anon:
            is_authenticated = False

        class User:
            is_authenticated = True

        self.assertFalse(viewer_can_view_sold(Anon()))
        self.assertTrue(viewer_can_view_sold(User()))

    def test_request_is_sold_query(self):
        self.assertTrue(request_is_sold_query({"transaction_type": "sold"}))
        self.assertTrue(request_is_sold_query({"status_group": "sold"}))
        self.assertTrue(request_is_sold_query({"status": "Closed"}))
        self.assertTrue(request_is_sold_query({"sold_within_days": "30"}))
        self.assertTrue(request_is_sold_query({"sold_from": "2026-01-01"}))
        self.assertTrue(request_is_sold_query({"sold_to": "2026-06-30"}))
        self.assertFalse(request_is_sold_query({"transaction_type": "sale"}))
        self.assertFalse(request_is_sold_query({}))

    def test_is_sold_property(self):
        self.assertTrue(is_sold_property("Closed"))
        self.assertTrue(is_sold_property("Sold"))
        self.assertFalse(is_sold_property("Active"))

    def test_vow_restricted_includes_delisted(self):
        self.assertTrue(is_vow_restricted_property("Expired"))
        self.assertTrue(is_vow_restricted_property("Withdrawn"))
        self.assertTrue(is_vow_restricted_property("Terminated"))
        self.assertFalse(is_vow_restricted_property("Active"))

    def test_locked_query_payload(self):
        stub = locked_sold_query_payload()
        self.assertEqual(stub["count"], 0)
        self.assertEqual(stub["results"], [])
        self.assertTrue(stub["sold_locked"])

    def test_redact_clears_prices(self):
        out = redact_sold_property_payload(
            {
                "listing_key": "k1",
                "close_price": 900000,
                "list_price": 950000,
                "public_remarks": "secret",
                "media": [{"url": "a"}, {"url": "b"}],
                "rooms": [{"room_type": "Kitchen"}],
            }
        )
        self.assertTrue(out["sold_locked"])
        self.assertEqual(out["access"], "login_required")
        self.assertIsNone(out["close_price"])
        self.assertIsNone(out["list_price"])
        self.assertIsNone(out["public_remarks"])
        self.assertEqual(out["rooms"], [])
        self.assertEqual(len(out["media"]), 1)

    def test_redact_history(self):
        out = redact_sold_history_payload(
            {
                "snapshots": [{"list_price": 1, "standard_status": "Closed"}],
                "history": [{"price": 2, "event": "Sold"}],
            }
        )
        self.assertIsNone(out["snapshots"][0]["list_price"])
        self.assertIsNone(out["history"][0]["price"])
        self.assertTrue(out["sold_locked"])

    def test_locked_stub(self):
        stub = locked_sold_feed_stub(feed="sold_below_purchase")
        self.assertTrue(stub["sold_locked"])
        self.assertEqual(stub["results"], [])


class SoldAccessAPITests(TestCase):
    def setUp(self):
        cache.clear()
        no_ampre = patch("mls.services.ampre_client.fetch_property_page", return_value=[])
        no_ampre.start()
        self.addCleanup(no_ampre.stop)
        self.client = APIClient()
        self.sold = Property.objects.create(
            listing_key="sold-gate-1",
            listing_id="XSELL1",
            city="Toronto",
            state_or_province="ON",
            standard_status="Closed",
            list_price=Decimal("1000000"),
            close_price=Decimal("975000"),
            close_date=date(2026, 1, 15),
            public_remarks="Sold remarks",
            modification_timestamp=timezone.now(),
            category_type=Property.DDF,
        )
        PropertySnapshot.objects.create(
            listing_key="sold-gate-1",
            list_price=Decimal("1000000"),
            standard_status="Closed",
        )

    def test_anonymous_detail_redacts_sold(self):
        response = self.client.get("/api/mls/properties/sold-gate-1/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.get("sold_locked"))
        self.assertIsNone(body.get("close_price"))
        self.assertIsNone(body.get("list_price"))
        self.assertIsNone(body.get("public_remarks"))

    def test_authenticated_detail_shows_sold_price(self):
        user = get_user_model().objects.create_user(
            email="soldviewer@example.com", password="pass12345"
        )
        self.client.force_authenticate(user=user)
        response = self.client.get("/api/mls/properties/sold-gate-1/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body.get("sold_locked"))
        self.assertEqual(float(body["close_price"]), 975000.0)

    def test_anonymous_sold_filter_locks_results(self):
        # Sold listings still come back, as locked cards with no prices.
        response = self.client.get(
            "/api/mls/properties/filter/",
            {"transaction_type": "sold", "limit": 10, "allow_fallback": "false"},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.get("sold_locked"))
        self.assertTrue(body.get("sold_login_required"))
        self.assertEqual(body.get("access"), "login_required")
        self.assertGreaterEqual(body.get("count"), 1)
        for row in body.get("results"):
            self.assertTrue(row.get("sold_locked"))
            self.assertIsNone(row.get("close_price"))
            self.assertIsNone(row.get("list_price"))

    def test_anonymous_snapshots_redact_prices(self):
        response = self.client.get("/api/mls/properties/sold-gate-1/snapshots/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.get("sold_locked"))
        for snap in body.get("snapshots") or []:
            self.assertIsNone(snap.get("list_price"))

    def test_anonymous_sold_trends_locked(self):
        response = self.client.get("/api/mls/market/sold-trends/", {"scope": "gta"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.get("sold_locked"))
        self.assertEqual(body.get("series"), [])

    @patch("homepage.views.feeds.sold_below_purchase")
    def test_anonymous_homepage_sold_below_locked(self, mock_feed):
        mock_feed.return_value = {"results": [{
            "listing_key": "k", "address": "1 A St", "city": "Toronto", "close_price": 1.0,
            "close_date": "2026-01-01", "previous_close_price": 2.0, "previous_close_date": "2024-01-01",
            "loss_amount": 1.0, "image_url": "https://example.com/a.jpg",
        }], "cities": []}
        response = self.client.get("/api/home/sold-below-purchase/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.get("sold_locked"))
        [row] = body.get("results")
        self.assertTrue(row["sold_locked"])
        self.assertIsNone(row["close_price"])
        self.assertIsNone(row["loss_amount"])

    @patch("homepage.views.feeds.sold_below_purchase")
    def test_authenticated_homepage_sold_below_view_all_limit(self, mock_feed):
        mock_feed.return_value = {"results": [], "count": 0, "empty": True, "source": "none", "cities": []}
        user = get_user_model().objects.create_user(
            email="soldviewer2@example.com", password="pass12345"
        )
        self.client.force_authenticate(user=user)
        response = self.client.get("/api/home/sold-below-purchase/", {"limit": 99})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(mock_feed.called)
        _, kwargs = mock_feed.call_args
        self.assertEqual(kwargs["limit"], 48)

    @patch("mls.views_market.get_recent_sales", return_value=[])
    def test_anonymous_recent_sales_requires_auth(self, _recent):
        # Signed-out viewers get the list as locked rows, never sale figures.
        response = self.client.get(
            "/api/mls/market/recent-sales/",
            {"city": "Toronto", "days": 30},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.get("sold_locked"))
        self.assertIsNone(body.get("summary"))

    def test_anonymous_comparables_redact_sold_bucket(self):
        active = Property.objects.create(
            listing_key="sold-gate-active",
            listing_id="XACT1",
            city="Toronto",
            state_or_province="ON",
            standard_status="Active",
            list_price=Decimal("1100000"),
            modification_timestamp=timezone.now(),
            category_type=Property.DDF,
        )
        with patch("mls.views.build_comparables_payload") as build:
            build.return_value = {"sale": [active], "sold": [self.sold], "rent": []}
            response = self.client.get(f"/api/mls/properties/{active.listing_key}/comparables/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.get("sold_locked"))
        sold_rows = body.get("sold") or []
        self.assertTrue(sold_rows)
        self.assertIsNone(sold_rows[0].get("close_price"))

    def test_anonymous_market_snapshot_locks_sold_kpis(self):
        with patch("homepage.views.feeds.market_snapshot") as snap:
            snap.return_value = {
                "median_sold_price": 1000000,
                "avg_days_on_market": 12,
                "active_listings": 50,
            }
            response = self.client.get("/api/home/market-snapshot/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.get("sold_locked"))
        self.assertIsNone(body.get("median_sold_price"))
        self.assertIsNone(body.get("avg_days_on_market"))
        self.assertEqual(body.get("active_listings"), 50)


class SoldDateRangeFilterTests(TestCase):
    """sold_from / sold_to narrow sold listings by close date, inclusive."""

    def setUp(self):
        from datetime import date

        from mls.models import Property

        for key, closed in (("S1", date(2026, 1, 15)), ("S2", date(2026, 3, 1)), ("S3", date(2026, 6, 30))):
            Property.objects.create(
                listing_key=key,
                listing_id=key,
                standard_status="Closed",
                close_date=closed,
                close_price=900000,
                list_price=899000,
            )

    def _keys(self, **params):
        from mls.models import Property
        from mls.services.query_helpers import _apply_common_filters

        qs = _apply_common_filters(
            Property.objects.all(),
            {"transaction_type": "sold", **params},
            allow_delisted=True,
        )
        return sorted(qs.values_list("listing_key", flat=True))

    def test_from_and_to_are_inclusive(self):
        self.assertEqual(self._keys(sold_from="2026-03-01", sold_to="2026-06-30"), ["S2", "S3"])

    def test_open_ended_ranges(self):
        self.assertEqual(self._keys(sold_from="2026-02-01"), ["S2", "S3"])
        self.assertEqual(self._keys(sold_to="2026-02-01"), ["S1"])

    def test_malformed_dates_are_ignored(self):
        self.assertEqual(self._keys(sold_from="01/02/2026"), ["S1", "S2", "S3"])
