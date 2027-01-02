"""Keyword pages keep the same filters the public listings sheet offers."""

import copy

from django.test import SimpleTestCase

from homepage.site_content import SiteValidationError, default_documents, validate_document


class CuratedFilterKeyTests(SimpleTestCase):
    def doc_with(self, **query):
        doc = copy.deepcopy(default_documents()["curated"])
        doc["pages"] = [
            {
                "slug": "test-page",
                "group": "Deals",
                "label": "Test page",
                "h1": "Test page",
                "description": "A keyword page for tests.",
                "query": query,
            }
        ]
        return doc

    def test_sold_dates_and_mls_chips_are_kept(self):
        cleaned = validate_document(
            "curated",
            self.doc_with(
                transaction="sold",
                soldFrom="2026-01-01",
                soldTo="2026-06-30",
                unitFloors=["1-5", "ph"],
                units=["2"],
                lotAcres=["1-5"],
            ),
        )
        query = cleaned["pages"][0]["query"]
        self.assertEqual(query["soldFrom"], "2026-01-01")
        self.assertEqual(query["soldTo"], "2026-06-30")
        self.assertEqual(query["unitFloors"], ["1-5", "ph"])
        self.assertEqual(query["units"], ["2"])
        self.assertEqual(query["lotAcres"], ["1-5"])

    def test_bad_values_are_refused(self):
        for bad in (
            {"soldFrom": "01/01/2026"},
            {"soldFrom": "2026-06-30", "soldTo": "2026-01-01"},
            {"unitFloors": ["99"]},
            {"lotAcres": "huge"},
        ):
            with self.subTest(bad=bad), self.assertRaises(SiteValidationError):
                validate_document("curated", self.doc_with(**bad))

    def test_every_sheet_home_type_and_search_text_are_kept(self):
        cleaned = validate_document(
            "curated",
            self.doc_with(homeTypes=["multiplex", "land", "commercial", "stacked_townhouse"], search="Lakeshore"),
        )
        query = cleaned["pages"][0]["query"]
        self.assertEqual(query["homeTypes"], ["multiplex", "land", "commercial", "stacked_townhouse"])
        self.assertEqual(query["search"], "Lakeshore")
        with self.assertRaises(SiteValidationError):
            validate_document("curated", self.doc_with(homeTypes=["castle"]))

    def test_property_types_from_the_database_are_kept(self):
        picked = ["other.Modular Home", "townhouse.Att/Row/Townhouse", "detached"]
        cleaned = validate_document("curated", self.doc_with(homeTypes=picked))
        self.assertEqual(cleaned["pages"][0]["query"]["homeTypes"], picked)

    def test_region_and_several_cities_are_kept(self):
        cleaned = validate_document(
            "curated",
            self.doc_with(area="peel", city="Mississauga,Brampton,Caledon"),
        )
        query = cleaned["pages"][0]["query"]
        self.assertEqual(query["area"], "peel")
        self.assertEqual(query["city"], "Mississauga,Brampton,Caledon")
        with self.assertRaises(SiteValidationError):
            validate_document("curated", self.doc_with(area="Peel Region!"))

    def test_storeys_and_sort_from_the_listings_panel_are_kept(self):
        cleaned = validate_document("curated", self.doc_with(storeys=["2", "split"], sort="price-asc"))
        query = cleaned["pages"][0]["query"]
        self.assertEqual(query["storeys"], ["2", "split"])
        self.assertEqual(query["sort"], "price-asc")
        default = validate_document("curated", self.doc_with(sort="newest"))["pages"][0]["query"]
        self.assertNotIn("sort", default)
        for bad in ({"storeys": ["7"]}, {"sort": "random"}):
            with self.subTest(bad=bad), self.assertRaises(SiteValidationError):
                validate_document("curated", self.doc_with(**bad))
