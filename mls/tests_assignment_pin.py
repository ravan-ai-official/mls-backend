"""Staff can pin an assignment's map location by hand in Studio."""

from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from access.testing import grant_role
from mls.models import ListingSubmission
from mls.services import assignment_geocode


@override_settings(PRECON_AUTO_GEOCODE=True)
class ManualPinTests(TestCase):
    def setUp(self):
        User = get_user_model()
        owner = User.objects.create_user(email="owner@example.com", password="x", is_active=True)
        self.staff = grant_role(
            User.objects.create_user(email="staff@example.com", password="x", is_active=True, is_staff=True), "manager"
        )
        self.submission = ListingSubmission.objects.create(
            submitted_by=owner, submitter_type="owner", purpose="assignment",
            status=ListingSubmission.Status.APPROVED, address_line_1="123 Heritage Strret",
            city="Brampton", property_type="Detached home", contact_name="Ana",
            contact_email="ana@example.com", contact_phone="4165550100",
            submitted_at=timezone.now(), latitude=Decimal("43.700000"), longitude=Decimal("-79.700000"),
        )
        self.client = APIClient()
        self.client.force_authenticate(self.staff)
        self.url = f"/api/mls/studio/submissions/{self.submission.pk}/"
        # Any geocode lookup in these tests would land here.
        patcher = mock.patch.object(assignment_geocode, "_lookup", return_value=(43.1, -79.1))
        self.lookup = patcher.start()
        self.addCleanup(patcher.stop)

    def patch(self, body):
        return self.client.patch(self.url, body, format="json")

    def test_staff_pin_overrides_and_survives_address_edits(self):
        response = self.patch({"latitude": 43.7315, "longitude": -79.7624})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["coordinates_manual"])

        response = self.patch({"address_line_1": "123 Heritage Street"})
        self.assertEqual(response.status_code, 200, response.data)
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.latitude, Decimal("43.731500"))
        self.assertEqual(self.submission.longitude, Decimal("-79.762400"))
        self.lookup.assert_not_called()

    def test_clearing_both_hands_the_pin_back_to_the_address(self):
        self.patch({"latitude": 43.7315, "longitude": -79.7624})
        response = self.patch({"latitude": None, "longitude": None})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["coordinates_manual"])
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.latitude, Decimal("43.100000"))

    def test_pin_must_be_a_pair_inside_ontario(self):
        self.assertEqual(self.patch({"latitude": 43.7}).status_code, 400)
        response = self.patch({"latitude": 43.7, "longitude": 79.7})  # missing minus sign
        self.assertEqual(response.status_code, 400)
        self.assertIn("longitude", response.data)
        self.submission.refresh_from_db()
        self.assertFalse(self.submission.coordinates_manual)
