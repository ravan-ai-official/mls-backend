"""Home valuation: what the visitor sends, and which sales it is compared with."""

import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework_simplejwt.tokens import RefreshToken

from mls.models import Property, PropertySnapshot
from mls.services.address_search import search_addresses
from mls.services.valuation import client_cma as cma
from mls.services.valuation.momentum import _snapshot_price_momentum, compute_trend

URL = "/api/mls/valuation/estimate/"


def months(units, n=12):
    return {"months": [{"month": f"2026-{i:02d}", "median_sold_price": 800000 + i * 1000, "units_sold": units} for i in range(1, n + 1)]}


class TrendAreaTests(SimpleTestCase):
    def run_trend(self, answers, **kwargs):
        with patch("mls.views_market.get_sold_trends", side_effect=answers) as fetch:
            return compute_trend("M5B", **kwargs), fetch

    def test_the_neighbourhood_label_is_not_sent_as_the_city(self):
        for label in ("Toronto (Church-Yonge Corridor)", "Toronto C01", "Toronto"):
            trend, fetch = self.run_trend([months(40)], city=label, community="Church-Yonge Corridor")
            self.assertEqual(fetch.call_args[0][0], ["Toronto"])
            self.assertEqual(trend["source"], "sold_close_price")

    def test_a_thin_or_unknown_community_falls_back_to_the_city(self):
        for first in ({"months": []}, months(3), months(40, n=3)):
            trend, fetch = self.run_trend([first, months(90)], city="Ottawa", community="7201 - City View")
            self.assertEqual([c.kwargs["community"] for c in fetch.call_args_list], ["7201 - City View", None])
            self.assertEqual(trend["series"][0]["units_sold"], 90)


class SnapshotMomentumTests(TestCase):
    def test_uses_each_listings_latest_price_in_one_query_per_window(self):
        now = timezone.now()
        for key, days, price in (("a", 40, 100), ("b", 40, 100), ("a", 10, 105), ("a", 5, 110), ("b", 5, 110)):
            snap = PropertySnapshot.objects.create(listing_key=key, list_price=price, standard_status="Active")
            PropertySnapshot.objects.filter(pk=snap.pk).update(created_at=now - timedelta(days=days))
        with self.assertNumQueries(2):
            pct = _snapshot_price_momentum(
                ["a", "b"], now - timedelta(days=30), now, now - timedelta(days=60), now - timedelta(days=30)
            )
        self.assertAlmostEqual(pct, 10.0)


class HomeTypeAndSizeTests(SimpleTestCase):
    def test_what_is_not_a_home(self):
        for sub_type, structure in (
            ("Vacant Land", ""), ("Business", ""), ("Retail", "Residential Commercial Mix"), ("Office", "Offices"),
            ("Store W Apt/Office", None), ("Single Family", "Mobile Home"), ("Investment", None),
        ):
            self.assertEqual(cma.home_type_class(sub_type, structure), "other", sub_type)

    def test_a_two_storey_home_is_not_a_store(self):
        self.assertEqual(cma.home_type_class("Single Family", "Row / Townhouse", True, "2-Storey"), "townhouse")
        self.assertEqual(cma.home_type_class("Single Family", "House", False, "2-Storey"), "detached")

    def test_multi_family(self):
        self.assertEqual(cma.home_type_class("Multi-family", "Multi-Family"), "multiplex")
        self.assertEqual(cma.home_type_class("Multi-family", "Triplex"), "multiplex")


class EstimateInputTests(TestCase):
    def setUp(self):
        cache.clear()
        for target, value in (
            ("compute_trend", {"series": []}), ("select_active_comps", []), ("annual_price_change", None), ("estimate_rent", None),
        ):
            patcher = patch(f"mls.views_valuation.{target}", return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("mls.views_valuation.gather_sold_candidates", return_value=[])
        self.gather = patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, body):
        return self.client.post(URL, data=json.dumps(body), content_type="application/json")

    def test_only_the_valuation_form_is_a_lead(self):
        user = get_user_model().objects.create_user(email="buyer@example.com", password="x", is_active=True)
        self.client.defaults["HTTP_AUTHORIZATION"] = f"Bearer {RefreshToken.for_user(user).access_token}"
        home = {"latitude": 43.7, "longitude": -79.4, "city": "Toronto", "address": "1 Main St"}
        with (
            patch("mls.services.lead_ghl.push_lead_to_ghl") as push,
            patch("mls.services.background._inline", return_value=True),
            patch("mls.services.sold_access.viewer_can_view_sold", return_value=True),
        ):
            # Opening a property page works out its estimate: nobody asked us anything.
            self.assertEqual(self.post({**home, "source": "listing"}).status_code, 200)
            push.assert_not_called()
            self.assertEqual(self.post(home).status_code, 200)
            push.assert_called_once()

    def test_odd_values_never_break_the_estimate(self):
        base = {"latitude": 43.7, "longitude": -79.4, "city": "Toronto"}
        for extra in (
            {"living_area": "NaN"}, {"living_area": -500}, {"living_area": 0}, {"bedrooms_total": "x"},
            {"bedrooms_total": -2}, {"listing_key": 12345}, {"parking_total": 1e30},
        ):
            self.assertEqual(self.post({**base, **extra}).status_code, 200, extra)
            subject = self.gather.call_args[0][0]
            self.assertIsNone(subject["living_area"])
            self.assertIsNone(subject["bedrooms_total"])
        for body in ([1], None, "x"):
            self.assertEqual(self.post(body).status_code, 400, body)

    def test_impossible_coordinates_are_looked_up_again(self):
        with patch("mls.services.valuation.geocode.geocode_address", return_value=(43.7, -79.4)) as geocode:
            self.post({"latitude": 999, "longitude": -79.4, "address": "1 Main St", "city": "Toronto"})
        geocode.assert_called_once()

    def place(self, key, postal, street, lat, lng):
        Property.objects.create(
            listing_key=key, postal_code=postal, street_name=street, latitude=lat, longitude=lng, city="Toronto",
            unparsed_address=f"{key} {street}",
        )

    def test_a_home_on_no_map_is_placed_by_our_own_listings(self):
        Property.objects.create(
            listing_key="C1", unparsed_address="85 Elsa Vine Way 168", postal_code="M2J 4H8", street_name="Elsa Vine",
            city="Toronto C15", property_sub_type="Condo Townhouse",
        )
        self.place("far", "M5V 1A1", "Elsa Vine", 43.64, -79.39)
        with patch("mls.services.valuation.geocode.geocode_address", return_value=(None, None)) as geocode:
            self.assertEqual(self.post({"listing_key": "C1"}).json()["estimate"]["market"], 0)
            self.gather.assert_not_called()  # nothing of ours in that postal area
            for key, postal, street, lat, how in (
                ("a", "M2J 1A1", "Other", 43.70, "area"),
                ("b", "M2J 1B1", "Elsa Vine", 43.72, "street"),
                ("c", "M2J 4H8", "Other", 43.74, "postal_code"),
            ):
                self.place(key, postal, street, lat, -79.36)
                geocode.reset_mock()
                data = self.post({"listing_key": "C1"}).json()
                self.assertEqual(data["location"], how)
                self.assertEqual(data["search_point"], None if how == "area" else {"latitude": lat, "longitude": -79.36})
                self.assertEqual(self.gather.call_args[0][0]["latitude"], lat)
                self.assertEqual(geocode.called, how == "area")
        # A guess is for finding sales; it never becomes the home's own place.
        self.assertIsNone(Property.objects.get(listing_key="C1").latitude)

    def test_a_rough_place_means_low_confidence(self):
        result = cma.widen_to_low_confidence(
            {"uncertainty_margin": 0.12, "final_value": 800_000, "confidence": "high", "low": 1, "high": 2}
        )
        self.assertEqual((result["confidence"], result["low"], result["high"]), ("low", 600_000, 1_000_000))

    def test_land_is_not_priced_as_a_home(self):
        Property.objects.create(
            listing_key="L1", unparsed_address="Lot 1", city="Ottawa", latitude=45.4, longitude=-75.7,
            property_sub_type="Vacant Land",
        )
        data = self.post({"listing_key": "L1", "living_area": 700}).json()
        self.assertEqual(data["estimate"]["market"], 0)
        self.assertIn("homes only", data["detail"])
        self.gather.assert_not_called()


class AddressNumberTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        for key, address, city in (
            ("king-e", "10 King Street East, Toronto, ON", "Toronto C08"),
            ("king-w", "10 King Street West, Toronto, ON", "Toronto C01"),
            ("kingston", "81-10 Kingston Road, Toronto, ON", "Toronto E02"),
            ("wrong", "510 King Street West, Toronto, ON", "Toronto C01"),
        ):
            Property.objects.create(listing_key=key, unparsed_address=address, city=city)

    def test_only_the_house_number_typed_best_match_first(self):
        self.assertEqual([p.listing_key for p in search_addresses("10 king st w")], ["king-w", "king-e", "kingston"])
        self.assertEqual([p.listing_key for p in search_addresses("10 king")][-1], "kingston")
        self.assertEqual([p.listing_key for p in search_addresses("510 king")], ["wrong"])

    def test_the_label_names_the_city_once(self):
        labels = [r["label"] for r in self.client.get("/api/mls/valuation/autocomplete/", {"q": "510 king"}).json()["results"]]
        self.assertEqual(labels, ["510 King Street West, Toronto, ON"])
