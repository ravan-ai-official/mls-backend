"""Basement filter: several kinds at once; apartment and walk-out are separate."""

from django.http import QueryDict
from django.test import SimpleTestCase, TestCase

from mls.models import Property
from mls.services.listing_search import basement_q, search_queryset
from mls.services.query_helpers import apply_structure_filters, split_basement_kinds
from mls.services.unified_listings import _basement_q as precon_basement_q

SAMPLES = {
    "B-APT": "Apartment, Separate Entrance",
    "B-WALK": "Finished, Walk-Out",
    "B-WALK2": "Full, Walk out",
    "B-FIN": "Finished",
    "B-UNF": "Unfinished, Full",
    "B-NONE": "None",
}


class BasementKindsTests(SimpleTestCase):
    def test_split_accepts_csv_lists_and_drops_unknowns(self):
        self.assertEqual(split_basement_kinds("finished, walkout,finished,bogus"), ["finished", "walkout"])
        self.assertEqual(split_basement_kinds(["apartment", "walkout,none"]), ["apartment", "walkout", "none"])
        self.assertEqual(split_basement_kinds(None), [])

    def test_nothing_valid_means_no_filter(self):
        self.assertIsNone(basement_q(""))
        self.assertIsNone(basement_q(["bogus"]))

    def test_precon_handles_walkout_and_apartment(self):
        self.assertIn("walk-out", str(precon_basement_q("walkout")))
        self.assertIn("apartment", str(precon_basement_q("apartment")))
        self.assertNotIn("walk", str(precon_basement_q("apartment")))


class BasementMatchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        for key, basement in SAMPLES.items():
            Property.objects.create(listing_key=key, basement=basement)

    def keys(self, value):
        return set(Property.objects.filter(basement_q(value)).values_list("listing_key", flat=True))

    def test_apartment_is_not_walkout(self):
        self.assertEqual(self.keys("apartment"), {"B-APT"})
        self.assertEqual(self.keys("walkout"), {"B-WALK", "B-WALK2"})

    def test_several_kinds_are_ored(self):
        self.assertEqual(self.keys("apartment,walkout"), {"B-APT", "B-WALK", "B-WALK2"})
        self.assertEqual(self.keys(["unfinished", "none"]), {"B-UNF", "B-NONE"})

    def test_finished_excludes_unfinished(self):
        self.assertEqual(self.keys("finished"), {"B-WALK", "B-FIN"})

    def test_legacy_filter_path_takes_repeated_and_csv_values(self):
        qs = apply_structure_filters(Property.objects.all(), QueryDict("basement=apartment&basement=none"))
        self.assertEqual(set(qs.values_list("listing_key", flat=True)), {"B-APT", "B-NONE"})
        qs = apply_structure_filters(Property.objects.all(), QueryDict("basement=walkout"))
        self.assertEqual(set(qs.values_list("listing_key", flat=True)), {"B-WALK", "B-WALK2"})

    def test_search_sql_ors_the_picked_kinds(self):
        qs, _ = search_queryset(QueryDict("basement=apartment,walkout"), allow_delisted=False)
        where = str(qs.query).partition(" WHERE ")[2]
        self.assertIn("apartment", where.lower())
        self.assertIn("walk-out", where.lower())
