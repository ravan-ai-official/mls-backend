"""Precon filters read the Studio form's home type cards (garage, storeys, lot...)."""
import json
from decimal import Decimal

from django.test import SimpleTestCase, TestCase

from mls.models import PreComProperty
from mls.services.precon_search_index import counts, frontages, monthly_fee, offers
from mls.services.unified_listings import filter_precon_queryset, non_mls_facets
from mls.tests_precon_search_index import _make_project


class ParsingTests(SimpleTestCase):
    databases = []

    def test_counts_from_the_client_vocabulary(self):
        self.assertEqual(counts("1-2 Car"), [1, 2])
        self.assertEqual(counts("Double Car"), [2])
        self.assertEqual(counts("2 (18'2\" x 20'0\")"), [2])
        self.assertEqual(counts("Contact us"), [])

    def test_frontage_in_feet(self):
        self.assertEqual(frontages("36'"), [36])
        self.assertEqual(frontages("38 Ft."), [38])
        self.assertEqual(frontages("36' - 45'"), [36, 45])
        self.assertEqual(frontages("36 x 109 ft"), [36])
        self.assertEqual(frontages("2-Storey Townhomes"), [])
        self.assertEqual(frontages("Contact us"), [])

    def test_fee_and_offers(self):
        self.assertEqual(monthly_fee("$450/month"), Decimal("450"))
        self.assertIsNone(monthly_fee("$0.65/sq ft"))
        self.assertTrue(offers("Included"))
        self.assertTrue(offers("2"))
        self.assertFalse(offers("Not included"))
        self.assertFalse(offers("Not applicable"))
        self.assertFalse(offers("Contact us"))


def types(*rows):
    return {"home_collections_json": json.dumps(list(rows))}


class FormFilterTests(TestCase):
    def setUp(self):
        _, self.houses = _make_project(
            930001,
            "Meadow Homes",
            types(
                {"name": "36' Detached", "home_type": "Detached", "garage": "1-2 Car", "lot_size": "36'",
                 "stories": "2", "basement": "Unfinished", "parking": "Contact us"},
                {"name": "45' Detached", "home_type": "Detached", "garage": "Double Car", "lot_size": "45 Ft.",
                 "stories": "3", "basement": "Finished"},
            ),
        )
        _, self.condos = _make_project(
            930002,
            "Tower Condos",
            types(
                {"name": "Suites", "home_type": "Condo Apartment", "parking": "Not included",
                 "locker": "Included", "maintenance_fee": "$0.62/sq ft"},
                {"name": "Penthouses", "home_type": "Condo Apartment", "parking": "1",
                 "locker": "Available", "maintenance_fee": "$650/month"},
            ),
        )

    def ids(self, **params):
        return set(filter_precon_queryset(params).values_list("id", flat=True))

    def test_columns_cover_every_home_type(self):
        houses = PreComProperty.objects.get(pk=self.houses.pk)
        self.assertEqual((houses.garages_max, houses.stories, houses.stories_max), (2, 2, 3))
        self.assertEqual((houses.lot_frontage_min, houses.lot_frontage_max), (Decimal("36"), Decimal("45")))
        self.assertEqual(houses.basement, "Unfinished, Finished")
        self.assertTrue(houses.has_parking)  # garages mean parking
        self.assertFalse(houses.has_locker)
        condos = PreComProperty.objects.get(pk=self.condos.pk)
        self.assertEqual((condos.maintenance_fee, condos.maintenance_fee_max), (Decimal("650"), Decimal("650")))
        self.assertTrue(condos.has_parking)
        self.assertTrue(condos.has_locker)

    def test_filters_match_any_home_type(self):
        self.assertEqual(self.ids(garages_min="2"), {self.houses.pk})
        self.assertEqual(self.ids(lot_size_min="40"), {self.houses.pk})
        self.assertEqual(self.ids(lot_size_max="36"), {self.houses.pk})
        self.assertEqual(self.ids(lot_size_max="30"), set())
        self.assertEqual(self.ids(stories_min="3"), {self.houses.pk})
        self.assertEqual(self.ids(stories_max="2"), {self.houses.pk})
        self.assertEqual(self.ids(basement="finished"), {self.houses.pk})
        self.assertEqual(self.ids(has_locker="1"), {self.condos.pk})
        self.assertEqual(self.ids(has_parking="1"), {self.houses.pk, self.condos.pk})
        self.assertEqual(self.ids(association_fee_max="700"), {self.condos.pk})

    def test_facets_offer_the_new_filters(self):
        facets = non_mls_facets(inventory_kind="precon")
        for field in ("garages", "lot_size_min", "stories_min", "basement", "has_parking", "has_locker"):
            self.assertIn(field, facets["available_fields"])
        self.assertEqual(facets["ranges"]["lot_size"], {"min": Decimal("36"), "max": Decimal("45")})
