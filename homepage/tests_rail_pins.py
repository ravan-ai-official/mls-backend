"""Staff pins for the computed homepage rails (Sold below, Profitable, New assignments)."""

from datetime import date
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from access.testing import grant_role
from homepage.models import HomepageRailPin, ProfitableInvestment, SoldBelowPurchase
from homepage.services import feeds
from mls.models import ListingSubmission


def url(rail: str) -> str:
    return f"/api/mls/studio/rail-pins/{rail}/"


def _no_photos(rows, **_kwargs):
    return [{**row, "image_url": row.get("image_url") or "https://img.example/x.jpg"} for row in rows]


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "rail-pin-tests"}}
)
@mock.patch("homepage.services.feeds._profitable_from_ampre", return_value=[])
@mock.patch("homepage.services.feeds._sold_below_from_ampre", return_value=[])
@mock.patch("homepage.services.feeds._attach_sold_below_photos", side_effect=_no_photos)
class StudioRailPinTests(TestCase):
    def setUp(self):
        cache.clear()  # ranked rails are cached between calls
        self.staff = get_user_model().objects.create_user(
            email="rail-staff@example.com", password="x", is_active=True, is_staff=True
        )
        self.staff = grant_role(self.staff, "manager")
        self.client = APIClient()
        self.client.force_authenticate(user=self.staff)
        self.below = SoldBelowPurchase.objects.create(
            listing_key="SB-1",
            address="1 Loss Lane",
            city="Toronto",
            close_price=800000,
            close_date=date(2026, 9, 1),
            previous_close_price=900000,
            previous_close_date=date(2024, 9, 1),
        )
        self.other = SoldBelowPurchase.objects.create(
            listing_key="SB-2",
            address="2 Newer St",
            city="Toronto",
            close_price=700000,
            close_date=date(2026, 11, 1),
            previous_close_price=750000,
            previous_close_date=date(2025, 1, 1),
        )
        self.gain = ProfitableInvestment.objects.create(
            listing_key="PI-1",
            address="3 Gain Rd",
            city="Ottawa",
            close_price=1000000,
            close_date=date(2026, 10, 1),
            previous_close_price=850000,
            previous_close_date=date(2025, 2, 1),
        )

    def test_requires_staff(self, _photos, *_live):
        self.assertEqual(APIClient().get(url("sold-below")).status_code, 401)

    def test_unknown_rail(self, _photos, *_live):
        self.assertEqual(self.client.get(url("nope")).status_code, 404)

    def test_pin_lists_and_leads_feed(self, _photos, *_live):
        response = self.client.patch(url("sold-below"), {"key": "SB-1", "pinned": True, "order": 1}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["pinned"])

        listed = self.client.get(url("sold-below")).json()
        self.assertEqual([row["key"] for row in listed["pins"]], ["SB-1"])
        self.assertEqual(listed["pins"][0]["order"], 1)

        # The older pinned sale leads, even though the ranking is newest-first.
        payload = feeds.sold_below_purchase(limit=2)
        self.assertEqual(payload["results"][0]["listing_key"], "SB-1")
        self.assertEqual(payload["results"][0]["source"], "pinned")
        self.assertEqual(payload["pinned_count"], 1)
        self.assertEqual(len({row["listing_key"] for row in payload["results"]}), len(payload["results"]))

    def test_pin_survives_feed_rebuild(self, _photos, *_live):
        self.client.patch(url("sold-below"), {"key": "SB-1", "pinned": True, "order": None}, format="json")
        SoldBelowPurchase.objects.all().delete()  # nightly job replaces rows wholesale
        payload = feeds.sold_below_purchase(limit=3)
        self.assertEqual(payload["results"][0]["listing_key"], "SB-1")

    def test_pins_ignore_city_preference(self, _photos, *_live):
        self.client.patch(url("profitable"), {"key": "PI-1", "pinned": True}, format="json")
        payload = feeds.profitable_investments(limit=3, cities=["Toronto"])
        self.assertEqual(payload["results"][0]["listing_key"], "PI-1")

    def test_unpin(self, _photos, *_live):
        self.client.patch(url("profitable"), {"key": "PI-1", "pinned": True}, format="json")
        response = self.client.patch(url("profitable"), {"key": "PI-1", "pinned": False}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(HomepageRailPin.objects.exists())

    def test_rejects_bad_input(self, _photos, *_live):
        bad_order = self.client.patch(url("sold-below"), {"key": "SB-1", "pinned": True, "order": 0}, format="json")
        self.assertEqual(bad_order.status_code, 400)
        missing = self.client.patch(url("sold-below"), {"key": "NOPE", "pinned": True}, format="json")
        self.assertEqual(missing.status_code, 404)
        no_flag = self.client.patch(url("sold-below"), {"key": "SB-1"}, format="json")
        self.assertEqual(no_flag.status_code, 400)

    def test_new_assignments_pin(self, _photos, *_live):
        sub = ListingSubmission.objects.create(
            submitted_by=self.staff,
            submitter_type=ListingSubmission.SubmitterType.choices[0][0],
            purpose=ListingSubmission.Purpose.ASSIGNMENT,
            status=ListingSubmission.Status.APPROVED,
            publication_consent=True,
            address_line_1="9 Assign Ct",
            city="Vaughan",
            property_type="Townhouse",
            contact_name="A",
            contact_email="a@example.com",
            contact_phone="1",
        )
        response = self.client.patch(url("new-assignments"), {"key": str(sub.pk), "pinned": True, "order": 2}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        sub.refresh_from_db()
        self.assertTrue(sub.is_featured)
        self.assertEqual(sub.featured_order, 2)
        listed = self.client.get(url("new-assignments")).json()
        self.assertEqual(listed["pins"][0]["key"], str(sub.pk))
