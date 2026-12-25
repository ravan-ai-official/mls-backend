"""The pre-con bulk category upload rewrites listings, so it needs listings.edit."""

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from access.testing import grant_role, make_staff

URL = "/api/mls/properties/upload-pre-conn/"


def _csv():
    return SimpleUploadedFile("ids.csv", b"listing_id\nX123\n", content_type="text/csv")


class UploadPreConnAccessTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        User = get_user_model()
        self.member = User.objects.create_user(email="member@example.com", password="secret12345", is_active=True)
        self.staff = grant_role(
            User.objects.create_user(email="staff@example.com", password="secret12345", is_active=True, is_staff=True),
            "listing_data",
        )

    def test_anonymous_is_refused(self):
        r = self.client.post(URL, {"file": _csv()}, format="multipart")
        self.assertIn(r.status_code, (401, 403))

    def test_signed_in_member_is_refused(self):
        self.client.force_authenticate(self.member)
        r = self.client.post(URL, {"file": _csv()}, format="multipart")
        self.assertEqual(r.status_code, 403)

    def test_view_only_roles_are_refused(self):
        for role in ("analyst", "marketing"):
            self.client.force_authenticate(make_staff(f"{role}@example.com", role))
            r = self.client.post(URL, {"file": _csv()}, format="multipart")
            self.assertEqual(r.status_code, 403, role)

    def test_staff_gets_past_the_permission_check(self):
        self.client.force_authenticate(self.staff)
        r = self.client.post(URL, {"file": _csv()}, format="multipart")
        self.assertNotIn(r.status_code, (401, 403))
