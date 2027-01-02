"""Sellers can hide a home's address, or the whole listing, from the internet."""
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase

from mls.management.commands.sync_ddf_properties import Command as DdfCommand
from mls.models import Property
from mls.services.display_rules import apply_board_flags, enforce_all, redact_feed_rows
from mls.services.listing_merge import enrich_from_ampre

ADDRESS = "3057 Finch Avenue W 36, Toronto, ON M9M 0A6"


def ddf_row(**over):
    return {
        "ListingKey": "30613340", "ListingId": "W14275048", "StandardStatus": "Active",
        "PropertySubType": "Single Family", "CommonInterest": "Condo/Strata", "ListPrice": 789000,
        "UnparsedAddress": "36 - 3057 FINCH AVENUE W", "StreetNumber": "3057", "StreetName": "Finch",
        "StreetSuffix": "Avenue", "UnitNumber": "36", "City": "Toronto (Humber Summit)",
        "PostalCode": "M9M0A6", "Latitude": 43.7460753, "Longitude": -79.564369,
        "PublicRemarks": "3-storey townhouse", "InternetAddressDisplayYN": True,
        "InternetEntireListingDisplayYN": True, "ModificationTimestamp": "2026-12-27T22:05:16Z", **over,
    }


def ampre_row(**over):
    return {
        "ListingKey": "W14275048", "ListingId": "W14275048", "StandardStatus": "Active",
        "PropertySubType": "Common Element Condo", "TransactionType": "For Sale", "ListPrice": 789000,
        "UnparsedAddress": ADDRESS, "StreetNumber": "3057", "StreetName": "Finch", "UnitNumber": "36",
        "PostalCode": "M9M 0A6", "InternetAddressDisplayYN": True, "InternetEntireListingDisplayYN": True, **over,
    }


class DisplayRuleTests(TestCase):
    def setUp(self):
        cache.clear()
        for target in (
            "mls.services.ampre_client.fetch_property_page",
            "mls.services.listing_refresh.fetch_property_page",
        ):
            feed = patch(target, return_value=[])
            feed.start()
            self.addCleanup(feed.stop)

    def _sync(self, **over):
        DdfCommand().process_batch([ddf_row(**over)])
        return Property.objects.get(listing_id="W14275048")

    def _enrich(self, prop, **over):
        with patch("mls.services.listing_merge.fetch_ampre_rows", return_value={"W14275048": ampre_row(**over)}):
            enrich_from_ampre([prop])
        prop.refresh_from_db()
        return prop

    def assertAddressHidden(self, prop):
        self.assertEqual(
            (prop.unparsed_address, prop.street_number, prop.street_name, prop.unit_number, prop.postal_code),
            ("", "", "", "", ""),
        )
        self.assertEqual((prop.latitude, prop.longitude), (None, None))

    def test_an_address_crea_hides_is_never_saved_publicly(self):
        prop = self._sync(InternetAddressDisplayYN=False)
        self.assertAddressHidden(prop)
        self.assertIn("3057 Finch", prop.private_location["unparsed_address"])
        self.assertEqual(prop.home_type, "townhouse")
        # Enrichment and the next sync must not bring it back.
        self.assertAddressHidden(self._enrich(prop))
        self.assertAddressHidden(self._sync(InternetAddressDisplayYN=False, ListPrice=779000))

    def test_the_stricter_feed_wins(self):
        self.assertAddressHidden(self._enrich(self._sync(), InternetAddressDisplayYN=False))
        self.assertAddressHidden(self._sync(ListPrice=779000))  # CREA still says yes

    def test_the_address_returns_when_the_seller_allows_it(self):
        self._sync(InternetAddressDisplayYN=False)
        prop = self._sync(ModificationTimestamp="2026-12-28T10:00:00Z")
        self.assertIn("3057 Finch", prop.unparsed_address)
        self.assertEqual(prop.latitude, Decimal("43.746075"))
        self.assertIsNone(prop.private_location)

    def test_the_apis_show_no_address(self):
        self._sync(InternetAddressDisplayYN=False)
        for url in (
            "/api/mls/properties/30613340/",
            "/api/mls/properties/W14275048/",
            "/api/mls/properties/filter/?status_group=active",
            "/api/mls/properties/30613340/snapshots/",
        ):
            response = self.client.get(url)
            body = response.content.decode()
            self.assertEqual(response.status_code, 200, url)
            self.assertNotIn("Finch", body, url)
            self.assertNotIn("0A6", body, url)
            self.assertNotIn("43.7460", body, url)
            self.assertNotIn("private_location", body, url)

    def test_a_withheld_listing_is_nowhere_and_comes_back(self):
        self._sync()
        self.assertEqual(self.client.get("/api/mls/properties/30613340/").status_code, 200)
        apply_board_flags({"W14275048": (False, True)})
        self.assertEqual(Property.objects.get().standard_status, "Withheld")
        self.assertEqual(self._sync(ListPrice=779000).standard_status, "Withheld")
        cache.clear()
        for key in ("30613340", "W14275048"):
            self.assertEqual(self.client.get(f"/api/mls/properties/{key}/").status_code, 404)
        self.assertEqual(self.client.get("/api/mls/properties/30613340/snapshots/").status_code, 404)
        self.assertNotIn("30613340", self.client.get("/api/mls/properties/filter/").content.decode())
        apply_board_flags({"W14275048": (False, False)})
        prop = Property.objects.get()
        self.assertEqual(prop.standard_status, "Active")
        self.assertIn("3057 Finch", prop.unparsed_address)

    def test_rows_crea_never_sent_are_not_hidden_by_default_flags(self):
        Property.objects.create(listing_key="X1", listing_id="X1", unparsed_address="1 Elm St", standard_status="Active")
        self.assertEqual(enforce_all(), 0)
        self.assertEqual(Property.objects.get().unparsed_address, "1 Elm St")

    def test_the_safety_net_hides_an_address_written_past_the_rules(self):
        prop = self._sync(InternetAddressDisplayYN=False)
        Property.objects.filter(pk=prop.pk).update(unparsed_address=ADDRESS)
        self.assertEqual(enforce_all(), 1)
        self.assertAddressHidden(Property.objects.get())

    def test_rows_hidden_the_old_way_lose_the_pin_and_keep_the_real_address(self):
        """Until 2027 we left half the postal code and a pin within 1 km."""
        prop = self._sync(InternetAddressDisplayYN=False)
        private = prop.private_location
        Property.objects.filter(pk=prop.pk).update(
            postal_code="M9M", latitude=Decimal("43.75"), longitude=Decimal("-79.56")
        )
        self.assertEqual(enforce_all(), 1)
        prop = Property.objects.get()
        self.assertAddressHidden(prop)
        self.assertEqual(prop.private_location, private)
        self.assertEqual(enforce_all(), 0)
        prop = self._sync(ModificationTimestamp="2026-12-28T10:00:00Z")
        self.assertEqual(prop.latitude, Decimal("43.746075"))

    def test_a_hidden_home_is_not_put_back_on_the_map(self):
        from mls.services.valuation.geocode import ensure_property_coordinates

        prop = self._sync(InternetAddressDisplayYN=False)
        with patch("mls.services.valuation.geocode.geocode_address") as geocode:
            self.assertEqual(ensure_property_coordinates(prop), (None, None))
        geocode.assert_not_called()

    def test_live_feed_rows(self):
        shown, hidden, withheld = (
            ampre_row(), ampre_row(InternetAddressDisplayYN=False), ampre_row(InternetEntireListingDisplayYN=False)
        )
        out = redact_feed_rows([shown, hidden, withheld])
        self.assertEqual([r["UnparsedAddress"] for r in out], [ADDRESS, ""])
        self.assertEqual(out[1]["PostalCode"], "")

    def test_the_board_type_is_kept_beside_ours(self):
        prop = self._enrich(self._sync())
        self.assertEqual((prop.board_property_type, prop.home_type), ("Common Element Condo", "townhouse"))
