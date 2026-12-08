"""The optional file on a "sell your assignment" enquiry."""

import json
import shutil
import tempfile
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from mls.models import PropertyInquiry
from mls.services.inquiry_ghl import inquiry_detail_lines

PDF = b"%PDF-1.4\n%fake floor plan\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

_MEDIA = tempfile.mkdtemp(prefix="inquiry-attachments-")


@override_settings(
    ALLOWED_HOSTS=["testserver"],
    MEDIA_ROOT=_MEDIA,
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)
class InquiryAttachmentTests(TestCase):
    def setUp(self):
        # Never reach the real CRM or the realtor inbox from a test.
        for target in ("mls.views.sync_inquiry_to_ghl", "mls.views.send_inquiry_email_to_realtor"):
            patcher = mock.patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(_MEDIA, ignore_errors=True)

    def post(self, attachment=None, intent="sell_assignment"):
        data = {
            "first_name": "Pat",
            "email": "pat@example.com",
            "intent": intent,
            "message": "Assignment enquiry with the floor plan attached.",
            "metadata_json": json.dumps({"flow": "assignment", "property_context": {"interior_area_sqft": "850"}}),
        }
        if attachment is not None:
            data["attachment"] = attachment
        return self.client.post("/api/mls/inquiries/", data=data)

    def test_multipart_pdf_is_saved_under_a_random_folder(self):
        response = self.post(SimpleUploadedFile("Unit 1208 plan.pdf", PDF, content_type="application/pdf"))
        self.assertEqual(response.status_code, 201, response.content)
        self.assertNotIn("attachment", response.json())
        inquiry = PropertyInquiry.objects.get(pk=response.json()["id"])
        self.assertRegex(inquiry.attachment.name, r"^mls/inquiry-attachments/[0-9a-f]{32}/Unit_1208_plan\.pdf$")
        self.assertEqual(inquiry.metadata_json["property_context"]["interior_area_sqft"], "850")
        self.assertTrue(any(line.startswith("Attached file: ") for line in inquiry_detail_lines(inquiry)))

    def test_png_is_accepted(self):
        response = self.post(SimpleUploadedFile("plan.png", PNG, content_type="image/png"))
        self.assertEqual(response.status_code, 201, response.content)

    def test_without_a_file_still_works(self):
        response = self.post()
        self.assertEqual(response.status_code, 201, response.content)
        self.assertFalse(PropertyInquiry.objects.get(pk=response.json()["id"]).attachment)

    def test_wrong_extension_is_rejected(self):
        response = self.post(SimpleUploadedFile("plan.exe", PDF))
        self.assertEqual(response.status_code, 400)
        self.assertIn("attachment", response.json())

    def test_bytes_must_match_the_extension(self):
        response = self.post(SimpleUploadedFile("plan.pdf", b"<html>not a pdf</html>"))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(PropertyInquiry.objects.count(), 0)

    def test_too_large_is_rejected(self):
        big = PDF + b"0" * (10 * 1024 * 1024)
        response = self.post(SimpleUploadedFile("plan.pdf", big))
        self.assertEqual(response.status_code, 400)

    def test_only_assignment_enquiries_take_files(self):
        response = self.post(SimpleUploadedFile("plan.pdf", PDF), intent="buy")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(PropertyInquiry.objects.count(), 0)
