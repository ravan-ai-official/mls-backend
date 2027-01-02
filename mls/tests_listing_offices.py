from unittest import mock

from django.core.cache import cache
from django.test import TestCase

from mls.models import Property
from mls.services import listing_offices
from mls.services.listing_offices import fill_listing_brokerage, office_names


class ListingOfficesTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_local_match_by_key_or_mls_number(self):
        Property.objects.create(
            listing_key="DDF-1", listing_id="W1000001", list_office_name=" ACME REALTY "
        )
        with mock.patch.object(listing_offices, "_ampre") as ampre:
            names = office_names(["DDF-1", "W1000001"])
        self.assertEqual(names, {"DDF-1": "ACME REALTY", "W1000001": "ACME REALTY"})
        ampre.assert_not_called()

    def test_falls_back_to_ampre_caches_and_stores(self):
        Property.objects.create(listing_key="W2000002", listing_id="W2000002")
        with mock.patch.object(
            listing_offices, "_ampre", return_value={"W2000002": "SOLD OFFICE"}
        ) as ampre:
            rows = fill_listing_brokerage(
                [{"listing_key": "W2000002", "listing_brokerage": None}]
            )
            again = fill_listing_brokerage([{"listing_key": "W2000002"}])
        self.assertEqual(rows[0]["listing_brokerage"], "SOLD OFFICE")
        self.assertEqual(again[0]["listing_brokerage"], "SOLD OFFICE")
        # Second call is served by the stored local row, not AMPRE.
        ampre.assert_called_once()
        self.assertEqual(
            Property.objects.get(listing_key="W2000002").list_office_name, "SOLD OFFICE"
        )

    def test_misses_are_cached_and_existing_names_kept(self):
        with mock.patch.object(listing_offices, "_ampre", return_value={}) as ampre:
            rows = fill_listing_brokerage(
                [
                    {"listing_key": "X1", "listing_brokerage": "KEEP ME"},
                    {"listing_key": "X2"},
                ]
            )
            fill_listing_brokerage([{"listing_key": "X2"}])
        self.assertEqual(rows[0]["listing_brokerage"], "KEEP ME")
        self.assertIsNone(rows[1]["listing_brokerage"])
        ampre.assert_called_once_with(["X2"])

    def test_a_row_saved_without_its_office_gets_it_from_ddf(self):
        Property.objects.create(listing_key="101", listing_id="40800001", standard_status="Active")
        Property.objects.create(listing_key="102", listing_id="40800002", standard_status="Closed")
        asked = []

        def page(url, headers, params):
            asked.append(params["$filter"])
            row = (
                {"ListingKey": "101", "ListOfficeKey": "55026", "ListAgentKey": "9"}
                if url.endswith("/Property")
                else {"OfficeKey": "55026", "OfficeName": "TOWN REALTY"}
            )
            return mock.Mock(json=lambda: {"value": [row]})

        with mock.patch("mls.services.ddf.client.get_page_with_retries", side_effect=page):
            self.assertEqual(listing_offices.fill_ddf_office_names(headers={}), 1)
        home = Property.objects.get(listing_key="101")
        self.assertEqual((home.list_office_name, home.list_office_key, home.list_agent_key), ("TOWN REALTY", "55026", "9"))
        self.assertEqual(asked, ["ListingKey in ('101')", "OfficeKey eq '55026'"])
