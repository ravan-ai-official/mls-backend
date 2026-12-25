"""Staff pin API for the homepage High return rail."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from access.testing import grant_role, make_staff

from .models import Property

URL = "/api/mls/studio/high-return/"


class StudioHighReturnTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.staff = grant_role(
            User.objects.create_user(email="hr-staff@example.com", password="x", is_active=True),
            "manager",
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.staff)
        self.listing = Property.objects.create(
            listing_key="HR-1",
            city="Toronto",
            state_or_province="ON",
            list_price=700000,
            standard_status="Active",
            unparsed_address="10 Yield Ave",
        )

    def test_patch_pins_and_get_lists(self):
        response = self.client.patch(
            URL,
            {
                "listing_key": "HR-1",
                "is_high_return": True,
                "high_return_order": 1,
                "high_return_until": None,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["is_high_return"])
        self.assertEqual(response.json()["high_return_order"], 1)

        listed = self.client.get(URL)
        self.assertEqual(listed.status_code, 200)
        pins = listed.json()["pins"]
        self.assertEqual(len(pins), 1)
        self.assertEqual(pins[0]["listing_key"], "HR-1")

    def test_search_matches_board_mls_number(self):
        Property.objects.filter(listing_key="HR-1").update(listing_id="W9876543")
        for url in (URL, "/api/mls/studio/featured/"):
            results = self.client.get(url, {"q": "w9876543"}).json()["results"]
            self.assertEqual([row["listing_key"] for row in results], ["HR-1"], url)
            self.assertEqual(results[0]["mls_number"], "W9876543", url)

    def test_requires_staff(self):
        anon = APIClient()
        self.assertEqual(anon.get(URL).status_code, 401)

    def test_analyst_reads_pins_but_cannot_change_them(self):
        client = APIClient()
        client.force_authenticate(make_staff("analyst@example.com", "analyst"))
        body = {"listing_key": "HR-1", "is_high_return": True}
        featured = {"listing_key": "HR-1", "is_featured": True}
        self.assertEqual(client.get(URL).status_code, 200)
        self.assertEqual(client.patch(URL, body, format="json").status_code, 403)
        self.assertEqual(client.get("/api/mls/studio/featured/").status_code, 200)
        self.assertEqual(client.patch("/api/mls/studio/featured/", featured, format="json").status_code, 403)
        self.assertFalse(Property.objects.get(listing_key="HR-1").is_high_return)

    def test_customers_and_marketing_are_refused(self):
        customer = get_user_model().objects.create_user(email="c@example.com", password="x", is_active=True)
        for user in (customer, make_staff("mkt@example.com", "marketing")):
            client = APIClient()
            client.force_authenticate(user)
            self.assertEqual(client.get(URL).status_code, 403)
            self.assertEqual(client.get("/api/mls/studio/featured/").status_code, 403)


class HighReturnPinReachesFeedTests(TestCase):
    """A pin always leads the homepage rail, scored or not."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()

    def test_unscoreable_pin_still_shows_first(self):
        from unittest import mock

        from homepage.services import feeds

        # A pinned rental: no purchase price to earn a yield on.
        Property.objects.create(
            listing_key="RENT-1", city="Brampton (Central Park)", state_or_province="ON",
            list_price=2499, total_actual_rent=2499, standard_status="Active",
            unparsed_address="1 Rent Rd", is_high_return=True, high_return_order=1,
        )
        with mock.patch.object(feeds, "_photos", return_value={}):
            body = feeds.investor_picks(limit=3)
        self.assertEqual(body["pinned_count"], 1)
        first = body["results"][0]
        self.assertEqual(first["listing_key"], "RENT-1")
        self.assertEqual(first["source"], "pinned")
        self.assertIsNone(first["gross_yield_pct"])

    def test_pin_change_refreshes_a_cached_feed(self):
        from unittest import mock

        from homepage.services import feeds
        from mls.views_high_return_studio import clear_investor_cache

        Property.objects.create(
            listing_key="SALE-1", city="Toronto", state_or_province="ON", list_price=650000,
            standard_status="Active", unparsed_address="2 Sale St",
        )
        with mock.patch.object(feeds, "_photos", return_value={}):
            self.assertEqual(feeds.investor_picks(limit=3, city="Toronto")["pinned_count"], 0)
            Property.objects.filter(listing_key="SALE-1").update(is_high_return=True, high_return_order=1)
            clear_investor_cache()
            self.assertEqual(feeds.investor_picks(limit=3, city="Toronto")["pinned_count"], 1)
