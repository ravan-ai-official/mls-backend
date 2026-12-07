"""Validation for the admin site console. No database."""

from django.test import SimpleTestCase

from homepage.site_content import SiteValidationError, default_documents, validate_document


class SiteContentValidationTests(SimpleTestCase):
    def test_defaults_are_valid(self):
        documents = default_documents()
        for key, document in documents.items():
            self.assertEqual(validate_document(key, document), document)

    def test_hero_heading_that_would_overflow_is_rejected(self):
        document = default_documents()["homepage"]
        document["sections"][0]["content"]["lines"][0] = "This heading is far too long"
        with self.assertRaises(SiteValidationError) as caught:
            validate_document("homepage", document)
        self.assertIn("sections.hero.lines.0", caught.exception.fields)

    def test_hero_cannot_be_hidden(self):
        document = default_documents()["homepage"]
        document["sections"][0]["visible"] = False
        with self.assertRaises(SiteValidationError):
            validate_document("homepage", document)

    def test_scrim_below_forty_is_rejected(self):
        document = default_documents()["homepage"]
        document["sections"][0]["content"]["scrim"] = 20
        with self.assertRaises(SiteValidationError) as caught:
            validate_document("homepage", document)
        self.assertIn("sections.hero.scrim", caught.exception.fields)

    def test_brokerage_logo_is_kept_cleared_or_defaulted(self):
        document = default_documents()["chrome"]
        document["contact"]["brokerageLogoUrl"] = "https://cdn.example.com/logo.png"
        document["contact"]["brokerageLogoAlt"] = "Brokerage logo"
        saved = validate_document("chrome", document)
        self.assertEqual(saved["contact"]["brokerageLogoUrl"], "https://cdn.example.com/logo.png")
        self.assertEqual(saved["contact"]["brokerageLogoAlt"], "Brokerage logo")

        document["contact"]["brokerageLogoUrl"] = ""
        self.assertEqual(validate_document("chrome", document)["contact"]["brokerageLogoUrl"], "")

        # Documents published before the field existed keep the default logo.
        del document["contact"]["brokerageLogoUrl"]
        del document["contact"]["brokerageLogoAlt"]
        saved = validate_document("chrome", document)
        self.assertTrue(saved["contact"]["brokerageLogoUrl"])
        self.assertTrue(saved["contact"]["brokerageLogoAlt"])

    def test_brokerage_logo_needs_a_safe_link_and_alt_text(self):
        document = default_documents()["chrome"]
        document["contact"]["brokerageLogoUrl"] = "javascript:alert(1)"
        with self.assertRaises(SiteValidationError) as caught:
            validate_document("chrome", document)
        self.assertIn("contact.brokerageLogoUrl", caught.exception.fields)

        document["contact"]["brokerageLogoUrl"] = "/images/company/remax-excellence-logo.png"
        document["contact"]["brokerageLogoAlt"] = ""
        with self.assertRaises(SiteValidationError) as caught:
            validate_document("chrome", document)
        self.assertIn("contact.brokerageLogoAlt", caught.exception.fields)

    def test_testimonials_are_cleaned_and_default_to_none(self):
        document = default_documents()["chrome"]
        self.assertEqual(validate_document("chrome", document)["testimonials"]["items"], [])

        document["testimonials"]["items"] = [
            {"quote": "  Sold in   a week. ", "name": "A. Client", "detail": "Sold in Mississauga", "rating": 5, "photoUrl": ""},
        ]
        item = validate_document("chrome", document)["testimonials"]["items"][0]
        self.assertEqual(item["quote"], "Sold in a week.")
        self.assertEqual(item["rating"], 5)
        self.assertEqual(item["source"], "")

        # Documents published before the block existed still save.
        del document["testimonials"]
        self.assertEqual(validate_document("chrome", document)["testimonials"]["items"], [])

    def test_testimonials_need_a_quote_name_valid_rating_and_safe_photo(self):
        document = default_documents()["chrome"]
        document["testimonials"]["items"] = [
            {"quote": "", "name": "", "rating": 7, "photoUrl": "javascript:alert(1)"},
        ]
        with self.assertRaises(SiteValidationError) as caught:
            validate_document("chrome", document)
        for field in ("quote", "name", "rating", "photoUrl"):
            self.assertIn(f"testimonials.items.0.{field}", caught.exception.fields)

    def test_footer_rejects_a_fifth_column(self):
        document = default_documents()["chrome"]
        document["footer"]["columns"].append(document["footer"]["columns"][0])
        with self.assertRaises(SiteValidationError):
            validate_document("chrome", document)

    def test_javascript_links_are_rejected(self):
        document = default_documents()["chrome"]
        document["nav"]["links"][0]["href"] = "javascript:alert(1)"
        with self.assertRaises(SiteValidationError):
            validate_document("chrome", document)
