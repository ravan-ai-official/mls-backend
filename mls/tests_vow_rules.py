"""TRREB / PropTx VOW rules on what searches, listings and estimates return."""
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from homepage.services.rent_estimates import RentalComp, estimate_rent
from mls.models import Property, PropertySnapshot

FILTER = "/api/mls/properties/filter/"


class VowRuleTests(TestCase):
    def setUp(self):
        cache.clear()
        now = timezone.now()
        rows = [
            Property(
                listing_key=f"C{i}", standard_status="Closed", txn_type="sale", list_price=800000 + i,
                close_price=790000, close_date=date(2026, 11, 2), city="Toronto", unparsed_address=f"{i} Queen St",
                latitude=Decimal("43.65"), longitude=Decimal("-79.38"), modification_timestamp=now - timedelta(minutes=i),
            )
            for i in range(130)
        ]
        rows += [
            Property(
                listing_key=f"A{i}", standard_status="Active", txn_type="sale", list_price=900000, city="Toronto",
                previous_list_price=950000, original_list_price=990000, price_change_timestamp=now,
                unparsed_address=f"{i} King St", latitude=Decimal("43.65"), longitude=Decimal("-79.38"),
                listing_url="www.realtor.ca/real-estate/1", modification_timestamp=now - timedelta(hours=i),
            )
            for i in range(5)
        ]
        Property.objects.bulk_create(rows)
        self.anon = APIClient()
        self.member = APIClient()
        self.member.force_authenticate(get_user_model().objects.create_user(email="m@example.com", password="x"))

    def _keys(self, query):
        """Every listing key a person can page through, and the last payload."""
        keys, offset = [], 0
        while True:
            data = self.member.get(f"{FILTER}?{query}&limit=40&offset={offset}").data
            keys += [row["listing_key"] for row in data["results"]]
            if data["next"] is None:
                return keys, data
            offset = data["next"]

    def test_a_search_lists_at_most_100_sold_homes(self):
        polygon = '[{"lat":43,"lng":-80},{"lat":44,"lng":-80},{"lat":44,"lng":-79},{"lat":43,"lng":-79}]'
        for query in ("transaction_type=sold", "status_group=sold", f"status_group=sold&polygon={polygon}"):
            keys, data = self._keys(query)
            self.assertEqual((len(keys), len(set(keys)), data["count"]), (100, 100, 100), query)
            self.assertEqual((data["results_capped"], data["total_matches"]), (True, 130), query)
            last = self.member.get(f"{FILTER}?{query}&limit=40&offset=120").data["results"]
            self.assertLessEqual({row["listing_key"] for row in last}, set(keys), query)

    def test_homes_for_sale_are_not_capped_by_sold_ones(self):
        for query in ("transaction_type=all", "status_group=active,sold"):
            keys, data = self._keys(query)
            self.assertEqual(sum(key[0] == "A" for key in keys), 5, query)
            self.assertEqual((len(set(keys)), data["count"]), (105, 105), query)
        keys, data = self._keys("status_group=active")
        self.assertEqual((len(keys), data["results_capped"]), (5, False))

    def test_price_history_needs_an_account(self):
        for url in (f"{FILTER}?status_group=active", "/api/mls/properties/A1/"):
            rows = []
            for client in (self.anon, self.member):
                data = client.get(url).data
                rows.append(data["results"][0] if "results" in data else data)
            self.assertIsNone(rows[0]["previous_list_price"], url)
            self.assertIsNone(rows[0]["price_change_timestamp"], url)
            self.assertIsNotNone(rows[0]["list_price"], url)
            self.assertIsNotNone(rows[1]["previous_list_price"], url)
        self.assertIsNone(self.anon.get("/api/mls/properties/A1/").data["original_list_price"])

    def test_signed_out_history_shows_only_todays_price(self):
        for price, days in ((950000, 20), (900000, 2)):
            snapshot = PropertySnapshot.objects.create(listing_key="A1", list_price=price, standard_status="Active")
            PropertySnapshot.objects.filter(pk=snapshot.pk).update(created_at=timezone.now() - timedelta(days=days))
        url = "/api/mls/properties/A1/snapshots/"
        prices = [row["price"] for row in self.anon.get(url).data["history"] if row["price"]]
        self.assertEqual(prices, [900000.0])
        self.assertNotIn("950000", self.anon.get(url).content.decode())
        self.assertIn("950000", self.member.get(url).content.decode())

    def test_cards_keep_the_realtor_ca_link(self):
        row = self.anon.get(f"{FILTER}?status_group=active&compact=1").data["results"][0]
        self.assertEqual(row["listing_url"], "www.realtor.ca/real-estate/1")

    def test_activity_cards_hide_sale_prices_from_signed_out_visitors(self):
        rows = self.anon.get("/api/home/neighbour-activity/?limit=8").data["results"]
        sold = [row for row in rows if row["event"] == "Just Sold"]
        self.assertTrue(sold)
        self.assertEqual({(row["list_price"], row["occurred_at"]) for row in sold}, {(None, None)})
        self.assertTrue(any(r["list_price"] for r in self.member.get("/api/home/neighbour-activity/?limit=8").data["results"] if r["event"] == "Just Sold"))

    def test_listing_page_estimates_need_an_account(self):
        body = {"listing_key": "A1", "source": "listing"}
        with patch("mls.views_valuation.value_home") as model:
            data = self.anon.post("/api/mls/valuation/estimate/", body, format="json").data
        model.assert_not_called()
        self.assertEqual((data["sold_locked"], data["rent"], data["estimate"]["market"]), (True, None, 0))

    def test_rent_compares_the_same_kind_of_home(self):
        def comps(kind, area, *rents):
            return [RentalComp("Toronto", 3, r, kind, area) for r in rents]

        pool = [*comps("detached", "M5V", 5000, 5200, 5400), *comps("condo", "M5V", 3000, 3100, 3200), *comps("condo", "M1B", 2000, 2000, 2000, 2000)]
        self.assertEqual(estimate_rent(pool, "Toronto", 3, "condo", "M5V"), (3100, 3))
        self.assertEqual(estimate_rent(pool, "Toronto", 3, "condo", "M9Z"), (2000, 7))
        self.assertIsNone(estimate_rent(pool, "Toronto", 3, "townhouse", "M5V"))
