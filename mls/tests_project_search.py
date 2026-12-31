"""Pre-construction / assignment text search and AI intent (own pages)."""
from django.test import TestCase

from mls.services.ai_search import local_filters, validate_filters
from mls.services.unified_listings import listing_id_from_search, text_parts_q


class ProjectSearchTests(TestCase):
    def test_listing_id_from_search(self):
        self.assertEqual(listing_id_from_search("14", "precon"), 14)
        self.assertEqual(listing_id_from_search("#14", "precon"), 14)
        self.assertEqual(listing_id_from_search("precon-14", "precon"), 14)
        self.assertEqual(listing_id_from_search("Assignment-13", "assignment"), 13)
        self.assertIsNone(listing_id_from_search("assignment-13", "precon"))
        self.assertEqual(listing_id_from_search("HA142", "precon"), 42)
        self.assertEqual(listing_id_from_search(" haa145 ", "assignment"), 45)
        self.assertIsNone(listing_id_from_search("HA142", "assignment"))
        self.assertIsNone(listing_id_from_search("HAA145", "precon"))
        self.assertIsNone(listing_id_from_search("HA100", "precon"))
        self.assertIsNone(listing_id_from_search("123 main street", "assignment"))

    def test_pasted_card_address_splits_on_commas(self):
        q = text_parts_q("123 main street, Uxbridge", ("address_line_1", "city"))
        self.assertEqual(len(q.children), 2)  # each part must match some field

    def test_ai_local_filters_read_project_intent(self):
        self.assertEqual(validate_filters(local_filters("pre-construction condos in Toronto"))["transaction"], "precon")
        self.assertEqual(validate_filters(local_filters("new construction homes"))["transaction"], "precon")
        self.assertEqual(validate_filters(local_filters("assignment sales under 900k"))["transaction"], "assignment")
        self.assertEqual(validate_filters(local_filters("condo for rent"))["transaction"], "rent")
