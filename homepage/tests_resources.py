from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from access import services
from access.testing import grant_role

from .models import Resource


class ResourceApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        User = get_user_model()
        self.staff = User.objects.create_user(
            email="staff-resources@example.com", password="x-Strong-pass-1", is_active=True, is_staff=True
        )
        self.staff = grant_role(self.staff, "manager")

    def test_public_list_shows_only_active_and_detail_by_slug(self):
        Resource.objects.create(title="Buyer PDF", slug="buyer-pdf", kind="file", file_url="https://cdn.example.com/a.pdf")
        Resource.objects.create(title="Hidden", slug="hidden", kind="link", link_url="/sell", is_active=False)
        body = self.client.get("/api/home/resources/").json()
        slugs = [row["slug"] for row in body["results"]]
        self.assertIn("buyer-pdf", slugs)
        self.assertNotIn("hidden", slugs)
        self.assertEqual(self.client.get("/api/home/resources/buyer-pdf/").status_code, 200)
        self.assertEqual(self.client.get("/api/home/resources/hidden/").status_code, 404)

    def test_studio_create_builds_unique_slug_and_checks_kind(self):
        self.client.force_authenticate(self.staff)
        first = self.client.post(
            "/api/home/studio/resources/",
            {"title": "Closing Costs Guide", "kind": "link", "link_url": "https://example.com/guide"},
            format="json",
        )
        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(first.json()["slug"], "closing-costs-guide")
        second = self.client.post(
            "/api/home/studio/resources/",
            {"title": "Closing Costs Guide", "kind": "link", "link_url": "/market-trends"},
            format="json",
        )
        self.assertEqual(second.json()["slug"], "closing-costs-guide-2")
        missing_file = self.client.post("/api/home/studio/resources/", {"title": "No file", "kind": "file"}, format="json")
        self.assertEqual(missing_file.status_code, 400)
        bad_link = self.client.post(
            "/api/home/studio/resources/",
            {"title": "Bad", "kind": "link", "link_url": "javascript:alert(1)"},
            format="json",
        )
        self.assertEqual(bad_link.status_code, 400)

    def test_patch_keeps_slug_when_title_changes(self):
        row = Resource.objects.create(title="Old", slug="old", kind="link", link_url="/sell")
        self.client.force_authenticate(self.staff)
        response = self.client.patch(f"/api/home/studio/resources/{row.pk}/", {"title": "New title"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["slug"], "old")

    def test_studio_requires_staff(self):
        self.assertIn(self.client.get("/api/home/studio/resources/").status_code, (401, 403))

    @patch("homepage.resources.precon_asset_storage_configured", return_value=True)
    @patch("homepage.resources.upload_precon_asset", return_value="https://cdn.example.com/site/resources/guide.pdf")
    def test_upload_accepts_pdf_and_rejects_other_types(self, _upload, _configured):
        self.client.force_authenticate(self.staff)
        pdf = SimpleUploadedFile("Guide.pdf", b"%PDF-1.4 test", content_type="application/pdf")
        ok = self.client.post("/api/home/studio/resources/upload/", {"file": pdf}, format="multipart")
        self.assertEqual(ok.status_code, 201, ok.content)
        self.assertEqual(ok.json()["name"], "Guide.pdf")
        exe = SimpleUploadedFile("run.exe", b"MZ", content_type="application/octet-stream")
        bad = self.client.post("/api/home/studio/resources/upload/", {"file": exe}, format="multipart")
        self.assertEqual(bad.status_code, 400)

    @patch("homepage.resources.precon_asset_storage_configured", return_value=True)
    @patch("homepage.resources.upload_precon_asset", return_value="https://cdn.example.com/site/resources/big.pdf")
    def test_browser_uploads_with_a_staff_ticket(self, _upload, _configured):
        # Anonymous clients cannot get a ticket.
        self.assertIn(self.client.post("/api/home/studio/resources/upload-ticket/").status_code, (401, 403))
        self.client.force_authenticate(self.staff)
        ticket = self.client.post("/api/home/studio/resources/upload-ticket/").json()["ticket"]
        browser = APIClient()  # no sign-in, as Studio's direct upload
        url = "/api/home/studio/resources/upload/"
        pdf = SimpleUploadedFile("Big.pdf", b"%PDF-1.4 test", content_type="application/pdf")
        ok = browser.post(f"{url}?ticket={ticket}", {"file": pdf}, format="multipart")
        self.assertEqual(ok.status_code, 201, ok.content)
        pdf = SimpleUploadedFile("Big.pdf", b"%PDF-1.4 test", content_type="application/pdf")
        self.assertIn(browser.post(f"{url}?ticket=forged", {"file": pdf}, format="multipart").status_code, (401, 403))
        pdf = SimpleUploadedFile("Big.pdf", b"%PDF-1.4 test", content_type="application/pdf")
        self.assertIn(browser.post(url, {"file": pdf}, format="multipart").status_code, (401, 403))

    def test_ticket_stops_working_when_staff_access_is_removed(self):
        from homepage.resources import make_upload_ticket, user_for_upload_ticket

        ticket = make_upload_ticket(self.staff)
        self.assertEqual(user_for_upload_ticket(ticket), self.staff)
        # Studio access comes from the StaffProfile: removing it ends the ticket.
        services.remove_staff(self.staff)
        self.assertIsNone(user_for_upload_ticket(ticket))

    def test_ticket_stops_working_without_media_add_or_when_suspended(self):
        from django.utils import timezone

        from homepage.resources import make_upload_ticket, user_for_upload_ticket

        ticket = make_upload_ticket(self.staff)
        grant_role(self.staff, "analyst")  # no media.add
        self.assertIsNone(user_for_upload_ticket(ticket))
        grant_role(self.staff, "marketing")  # media.add again
        self.assertEqual(user_for_upload_ticket(ticket), self.staff)
        self.staff.suspended_at = timezone.now()
        self.staff.save(update_fields=["suspended_at"])
        self.assertIsNone(user_for_upload_ticket(ticket))


class ResearchSectionTests(TestCase):
    def test_section_param_separates_research_cards(self):
        Resource.objects.create(section="research", title="Rates", slug="rates-r", kind="link", link_url="/market-trends")
        Resource.objects.create(title="Guide", slug="guide-x", kind="link", link_url="/sell")
        client = APIClient()
        research = [row["slug"] for row in client.get("/api/home/resources/?section=research").json()["results"]]
        guides = [row["slug"] for row in client.get("/api/home/resources/").json()["results"]]
        self.assertIn("rates-r", research)
        self.assertNotIn("guide-x", research)
        self.assertIn("guide-x", guides)
        self.assertNotIn("rates-r", guides)
        # The migration moved the three homepage research cards in.
        self.assertTrue(Resource.objects.filter(section="research", slug="price-trends").exists())
