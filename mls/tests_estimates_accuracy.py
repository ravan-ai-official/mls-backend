"""The listing page's estimates: right kind of home, steady market move, real rents."""
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase

from mls.services.valuation import rent as rent_module
from mls.services.valuation.client_cma import clean_candidates, listing_type_class, tax_value, value_home
from mls.services.valuation.momentum import annual_price_change
from mls.services.valuation.rent import estimate_rent, yearly_costs

TODAY = date(2027, 1, 2)


def listing(**fields):
    base = dict(
        board_property_type=None, property_sub_type="Single Family", structure_type="House",
        property_attached_yn=None, architectural_style=None, home_type=None,
    )
    return SimpleNamespace(**{**base, **fields})


def sale(i, price, tax=4000, kind="townhouse", city="Toronto W05", **fields):
    return {
        "listing_key": f"W{i}", "source": "sold", "close_price": price, "type_class": kind,
        "event_date": (TODAY - timedelta(days=30 + i)).isoformat(), "unparsed_address": f"{i} Test St",
        "latitude": 43.75, "longitude": -79.56, "distance_km": 0.3, "bedrooms_total": 3,
        "bathrooms_total_integer": 3, "living_area": 1500, "parking_total": 1, "tax_annual_amount": tax,
        "city": city, "city_region": "", **fields,
    }


SUBJECT = {
    "latitude": 43.75, "longitude": -79.56, "city": "Toronto (Humber Summit)", "type_class": "townhouse",
    "bedrooms_total": 3, "bathrooms_total": 3, "living_area": 1500, "parking_total": 1, "tax_annual_amount": 4000,
}


class KindOfHomeTests(SimpleTestCase):
    def test_the_boards_type_decides(self):
        self.assertEqual(listing_type_class(listing(board_property_type="Common Element Condo")), "condo_town")
        self.assertEqual(listing_type_class(listing(board_property_type="Condo Townhouse", structure_type="Row / Townhouse")), "condo_town")

    def test_crea_decides_when_the_board_names_no_home(self):
        self.assertEqual(listing_type_class(listing()), "detached")
        self.assertEqual(listing_type_class(listing(board_property_type="Investment", structure_type="Duplex")), "multiplex")

    def test_our_own_type_is_the_last_resort(self):
        self.assertEqual(listing_type_class(listing(structure_type=None, home_type="townhouse")), "townhouse")
        self.assertEqual(listing_type_class(listing(structure_type=None, home_type="land")), "other")


class TaxTests(SimpleTestCase):
    def test_value_follows_local_price_to_tax(self):
        sales = [sale(i, 800_000) for i in range(6)]
        half_tax = value_home({**SUBJECT, "tax_annual_amount": 3000}, sales, None, today=TODAY)
        self.assertEqual(half_tax["tax_value"], 600_000)
        self.assertAlmostEqual(half_tax["comparable_value"], 720_000, delta=2)
        self.assertAlmostEqual(sum(half_tax["comparable_weights"].values()), 1.0)

    def test_other_cities_and_odd_bills_are_not_used(self):
        pool = [{**sale(i, 800_000, city="Vaughan"), "_current": 800_000, "_sold_on": TODAY} for i in range(6)]
        self.assertIsNone(tax_value(SUBJECT, pool, TODAY)["value"])
        pool = [{**sale(i, 800_000, tax=5), "_current": 800_000, "_sold_on": TODAY} for i in range(6)]
        self.assertIsNone(tax_value(SUBJECT, pool, TODAY)["value"])

    def test_methods_far_apart_mean_low_confidence(self):
        result = value_home({**SUBJECT, "tax_annual_amount": 2000}, [sale(i, 800_000) for i in range(6)], None, today=TODAY)
        self.assertEqual(result["confidence"], "low")
        self.assertTrue(result["conflicting"])


class SameSaleTests(SimpleTestCase):
    def test_one_sale_in_both_feeds_counts_once(self):
        row = sale(1, 845_000)
        twin = {**row, "listing_key": "30385862", "event_date": (TODAY - timedelta(days=15)).isoformat()}
        self.assertEqual(len(clean_candidates([row, twin], TODAY)), 1)

    def test_a_resale_is_another_sale(self):
        row = sale(1, 845_000)
        later = {**row, "listing_key": "W9", "event_date": (TODAY - timedelta(days=300)).isoformat()}
        other_price = {**row, "listing_key": "W8", "close_price": 900_000}
        self.assertEqual(len(clean_candidates([row, later, other_price], TODAY)), 3)


class CostTests(SimpleTestCase):
    def test_tax_and_fee_for_a_year(self):
        self.assertEqual(yearly_costs("6535.89", None, None, "detached"), {"property_tax": 6535.89, "condo_fee": 0.0})
        self.assertEqual(yearly_costs(3000, 500, "Monthly", "condo_apt"), {"property_tax": 3000.0, "condo_fee": 6000.0})

    def test_an_unknown_cost_is_not_zero(self):
        self.assertEqual(yearly_costs(None, None, None, "condo_apt"), {"property_tax": None, "condo_fee": None})
        self.assertIsNone(yearly_costs(3000, 500, "Unknown", "condo_apt")["condo_fee"])


class MarketMoveTests(SimpleTestCase):
    def test_sales_move_with_the_yearly_change_not_the_monthly_medians(self):
        noisy = [{"month": f"2026-{m:02d}", "median_sold_price": p, "units_sold": 9} for m, p in ((8, 500_000), (9, 900_000), (10, 400_000), (11, 950_000), (12, 990_000))]
        sales = [sale(i, 800_000) for i in range(6)]
        flat = value_home(SUBJECT, sales, {"series": noisy, "annual_change": None}, today=TODAY)
        self.assertAlmostEqual(flat["final_value"], 800_000, delta=2)
        falling = value_home(SUBJECT, sales, {"series": noisy, "annual_change": -0.06}, today=TODAY)
        self.assertEqual(falling["market"]["movement_pct"], -6.0)
        self.assertTrue(790_000 < falling["final_value"] < 800_000)

    def test_compares_the_same_months_a_year_apart(self):
        cache.clear()
        answers = [[{"ClosePrice": 950_000}] * 120, [{"ClosePrice": 1_000_000}] * 120]
        with patch("mls.services.ampre_client.fetch_property_page", side_effect=answers) as fetch, patch(
            "mls.services.valuation.momentum.timezone.localdate", return_value=TODAY
        ):
            self.assertEqual(annual_price_change("Toronto (Annex)", "detached"), -0.05)
        self.assertIn("CloseDate ge 2026-10-01 and CloseDate lt 2027-01-01", fetch.call_args_list[0][0][0])
        self.assertIn("CloseDate ge 2025-10-01 and CloseDate lt 2026-01-01", fetch.call_args_list[1][0][0])

    def test_too_few_sales_say_nothing(self):
        cache.clear()
        with patch("mls.services.ampre_client.fetch_property_page", return_value=[{"ClosePrice": 1}] * 5):
            self.assertIsNone(annual_price_change("Bancroft", "semi"))


class RentTests(TestCase):
    def setUp(self):
        cache.clear()

    def lease(self, i, rent, beds=3, kind="Condo Apartment", portion="Entire Property"):
        return {
            "ListingKey": f"C{i}", "ClosePrice": rent, "CloseDate": (TODAY - timedelta(days=20)).isoformat(),
            "BedroomsTotal": beds, "BathroomsTotalInteger": 2, "LivingAreaRange": "900-999",
            "PropertySubType": kind, "PostalCode": "M5V 1A1", "PortionPropertyLease": [portion],
        }

    def run_rent(self, rows, **subject):
        base = {"latitude": 43.64, "longitude": -79.39, "postal_code": "M5V 2B2", "type_class": "condo_apt", "bedrooms_total": 3, "bathrooms_total": 2, "living_area": 950}
        with patch.object(rent_module, "fetch_property_page", return_value=rows):
            return estimate_rent({**base, **subject}, today=TODAY)

    def test_uses_similar_whole_homes_only(self):
        rows = [self.lease(i, 3600 + i * 10) for i in range(7)]
        rows += [self.lease(20 + i, 1500, portion="Basement") for i in range(5)]
        rows += [self.lease(30 + i, 1400, beds=0) for i in range(5)]
        rows += [self.lease(40 + i, 6000, kind="Detached") for i in range(5)]
        result = self.run_rent(rows)
        self.assertEqual(result["count"], 7)
        self.assertTrue(3600 <= result["monthly"] <= 3660)
        self.assertTrue(result["low"] < result["monthly"] < result["high"] < 4000)

    def test_a_den_is_not_a_second_bedroom(self):
        dens = [{**self.lease(i, 2400, beds=2), "BedroomsAboveGrade": 1} for i in range(6)]
        twos = [{**self.lease(10 + i, 3000, beds=2), "BedroomsAboveGrade": 2} for i in range(6)]
        self.assertEqual(self.run_rent(dens + twos, bedrooms_total=2, bedrooms_above=1)["monthly"], 2400)
        self.assertEqual(self.run_rent(dens + twos, bedrooms_total=2, bedrooms_above=2)["monthly"], 3000)

    def test_says_how_long_similar_homes_took_to_lease(self):
        rows = [{**self.lease(i, 3600), "DaysOnMarket": days} for i, days in enumerate([5, 20, 30, 40, 90])]
        self.assertEqual(self.run_rent(rows)["days_to_lease"], 30)
        cache.clear()
        self.assertIsNone(self.run_rent([self.lease(i, 3600) for i in range(6)])["days_to_lease"])

    def test_says_nothing_without_enough_leases(self):
        self.assertIsNone(self.run_rent([self.lease(i, 3600) for i in range(4)]))
        self.assertIsNone(self.run_rent([self.lease(i, 3600) for i in range(9)], type_class="other"))
        self.assertIsNone(self.run_rent([self.lease(i, 3600) for i in range(5)], exclude_keys=["C0"]))
