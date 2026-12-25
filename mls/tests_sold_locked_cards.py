"""Signed-out viewers see sold listings as locked cards, never an empty section.

The rows come back with the photo, address, beds and baths, but every price,
date, history and description is removed (``sold_locked``). Price filters are
ignored for them on sold inventory, since a price range would reveal the sale.
"""

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.http import QueryDict
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from mls.models import Property
from mls.services.listing_search import as_params, listing_facets

FILTER_URL = "/api/mls/properties/filter/"


def _repeat_sale_row(**extra):
    row = {
        "listing_key": "rs-1",
        "address": "9 Bay St",
        "city": "Toronto",
        "property_sub_type": "Detached",
        "bedrooms": 3,
        "bathrooms": 2,
        "close_price": 900000.0,
        "close_date": "2026-11-01",
        "previous_close_price": 1000000.0,
        "previous_close_date": "2024-05-01",
        "image_url": "https://example.com/a.jpg",
    }
    row.update(extra)
    return row


class SoldLockedCardsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        now = timezone.now()
        Property.objects.create(
            listing_key="A1", standard_status="Active", txn_type="sale", list_price=Decimal("900000"),
            unparsed_address="1 Queen St", city="Toronto", modification_timestamp=now,
        )
        Property.objects.create(
            listing_key="C1", standard_status="Closed", txn_type="sale", list_price=Decimal("800000"),
            close_price=Decimal("790000"), close_date=date(2026, 11, 2), public_remarks="Sold remarks",
            unparsed_address="3 Queen St", city="Toronto", modification_timestamp=now - timedelta(minutes=1),
        )

    def _get(self, query, client=None):
        response = (client or self.client).get(f"{FILTER_URL}?{query}")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_anonymous_sold_search_returns_locked_cards(self):
        body = self._get("transaction_type=sold&limit=10&offset=0")
        self.assertEqual(body["count"], 1)
        [row] = body["results"]
        self.assertEqual(row["listing_key"], "C1")
        self.assertTrue(row["sold_locked"])
        self.assertIsNone(row["close_price"])
        self.assertIsNone(row["list_price"])
        self.assertIsNone(row["public_remarks"])
        self.assertTrue(body["sold_locked"])

    def test_anonymous_price_filter_is_ignored_on_sold(self):
        # C1 sold for 790k; a 2M floor would hide it if the filter applied,
        # telling the viewer its price was under 2M.
        body = self._get("transaction_type=sold&price_min=2000000&limit=10&offset=0")
        self.assertEqual([row["listing_key"] for row in body["results"]], ["C1"])

    def test_signed_in_viewer_gets_full_rows_and_price_filter(self):
        client = APIClient()
        client.force_authenticate(get_user_model().objects.create_user(email="v@example.com", password="pass12345"))
        body = self._get("transaction_type=sold&limit=10&offset=0", client)
        [row] = body["results"]
        self.assertFalse(row.get("sold_locked", False))
        self.assertIsNotNone(row["close_price"])
        body = self._get("transaction_type=sold&price_min=2000000&limit=10&offset=0", client)
        self.assertEqual(body["results"], [])

    def test_anonymous_all_includes_sold_as_locked_cards(self):
        body = self._get("transaction_type=all&limit=20&offset=0")
        rows = {row["listing_key"]: row for row in body["results"]}
        self.assertIn("A1", rows)
        self.assertTrue(rows["C1"]["sold_locked"])
        self.assertIsNone(rows["C1"]["close_price"])
        self.assertFalse(rows["A1"].get("sold_locked", False))

    def test_anonymous_all_with_a_price_filter_leaves_sold_out(self):
        body = self._get("transaction_type=all&price_min=100000&limit=20&offset=0")
        keys = [row["listing_key"] for row in body["results"]]
        self.assertIn("A1", keys)
        self.assertNotIn("C1", keys)

    def test_anonymous_facets_count_sold_without_a_price_range(self):
        facets = listing_facets(as_params(QueryDict("transaction_type=sold")), allow_delisted=False, can_view_sold=False)
        self.assertEqual(facets["tabs"]["sold"], 1)
        self.assertEqual(facets["total"], 1)
        self.assertIsNone(facets["fields"]["price"]["min"])
        self.assertIsNone(facets["fields"]["price"]["max"])
        signed_in = listing_facets(as_params(QueryDict("transaction_type=sold")), allow_delisted=False, can_view_sold=True)
        self.assertIsNotNone(signed_in["fields"]["price"]["max"])

    @patch("homepage.views.feeds.sold_below_purchase")
    def test_anonymous_sold_below_rail_returns_locked_cards(self, feed):
        feed.return_value = {"results": [_repeat_sale_row(loss_amount=100000.0)], "cities": []}
        body = self.client.get("/api/home/sold-below-purchase/").json()
        self.assertTrue(body["sold_locked"])
        [row] = body["results"]
        self.assertEqual(row["address"], "9 Bay St")
        self.assertEqual(row["image_url"], "https://example.com/a.jpg")
        for key in ("close_price", "close_date", "previous_close_price", "previous_close_date", "loss_amount"):
            self.assertIsNone(row[key], key)
        self.assertTrue(row["sold_locked"])
        # The cached feed itself is untouched.
        self.assertEqual(feed.return_value["results"][0]["close_price"], 900000.0)

    @patch("homepage.views.feeds.profitable_investments")
    def test_anonymous_profitable_rail_returns_locked_cards(self, feed):
        feed.return_value = {"results": [_repeat_sale_row(gain_amount=50000.0)], "cities": []}
        body = self.client.get("/api/home/profitable-investments/").json()
        [row] = body["results"]
        self.assertIsNone(row["gain_amount"])
        self.assertIsNone(row["close_price"])
        self.assertTrue(row["sold_locked"])

    @patch("mls.views_market.get_recent_sales")
    def test_anonymous_recent_sales_returns_locked_rows(self, recent):
        recent.return_value = [{
            "listing_key": "RS1", "address": "5 King St, Toronto", "city": "Toronto",
            "property_sub_type": "Detached", "bedrooms": 3, "bathrooms": 2, "garage_spaces": 1,
            "lot_frontage": 30.0, "close_price": 1200000, "list_price": 1150000,
            "close_date": "2026-12-01", "days_on_market": 9, "over_under_asking_pct": 4.3,
        }]
        response = self.client.get("/api/mls/market/recent-sales/", {"city": "Toronto", "days": 30})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["sold_locked"])
        self.assertIsNone(body["summary"])
        self.assertEqual(body["count"], 1)
        [row] = body["results"]
        self.assertEqual(row["address"], "5 King St, Toronto")
        for key in ("close_price", "list_price", "close_date", "days_on_market", "over_under_asking_pct"):
            self.assertIsNone(row[key], key)
