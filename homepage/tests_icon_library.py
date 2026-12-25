"""Studio icon fields accept any icon from the library, not just built-ins."""

import copy

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from access.testing import grant_role
from homepage.icons import is_library_icon
from homepage.models import BuyerIncentive
from homepage.site_content import SiteValidationError, default_documents, validate_document


class LibraryIconValueTests(SimpleTestCase):
    def test_shape(self):
        self.assertTrue(is_library_icon("lucide:house"))
        self.assertTrue(is_library_icon("lucide:arrow-down-0-1"))
        for bad in ("house", "lucide:", "lucide:House", "lucide:a--b", "lucide:<svg>", "lucide:" + "a" * 61, None, 3):
            self.assertFalse(is_library_icon(bad), bad)


class SiteContentIconTests(SimpleTestCase):
    def homepage(self):
        return copy.deepcopy(default_documents()["homepage"])

    def section(self, doc, section_id):
        return next(s for s in doc["sections"] if s["id"] == section_id)

    def test_sections_keep_library_icons(self):
        doc = self.homepage()
        for section_id in ("quickActions", "propertyTypes", "whyHomeAtlas"):
            self.section(doc, section_id)["content"]["items"][0]["icon"] = "lucide:school"
        cleaned = validate_document("homepage", doc)
        for section_id in ("quickActions", "propertyTypes", "whyHomeAtlas"):
            self.assertEqual(self.section(cleaned, section_id)["content"]["items"][0]["icon"], "lucide:school")

    def test_unknown_icon_is_still_refused(self):
        doc = self.homepage()
        self.section(doc, "quickActions")["content"]["items"][0]["icon"] = "rocket"
        with self.assertRaises(SiteValidationError):
            validate_document("homepage", doc)


class IncentiveIconTests(TestCase):
    def setUp(self):
        staff = get_user_model().objects.create_user(
            email="staff@example.com", password="pw-123456789", is_active=True, is_staff=True
        )
        staff = grant_role(staff, "manager")
        self.client = APIClient()
        self.client.force_authenticate(staff)

    def create(self, icon):
        return self.client.post(
            "/api/home/studio/incentives/",
            {"title": "Land transfer rebate", "icon": icon, "amount_text": "Up to $4,000", "description": "Rebate."},
            format="json",
        )

    def test_library_and_built_in_icons_save(self):
        self.assertEqual(self.create("lucide:piggy-bank").status_code, 201)
        self.assertEqual(self.create("savings").status_code, 201)
        self.assertEqual(
            set(BuyerIncentive.objects.values_list("icon", flat=True)) >= {"lucide:piggy-bank", "savings"},
            True,
        )

    def test_other_values_are_refused(self):
        response = self.create("rocket")
        self.assertEqual(response.status_code, 400)
        self.assertIn("icon", response.json())
