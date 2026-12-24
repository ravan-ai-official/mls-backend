"""Saved search CRUD + alerts for precon / assignment inventory."""

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from mls.models import Content, ListingSubmission, PreComProperty, SavedSearch
from mls.services import saved_search_alerts as alerts

SAVED_URL = "/api/mls/saved-searches/"


@override_settings(MAX_SAVED_SEARCHES_PER_USER=5)
class SavedSearchUnifiedAPITests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = get_user_model().objects.create_user(
            email="saver@example.com", password="pass12345", is_active=True
        )
        self.client.force_authenticate(user=self.user)

        self.content = Content.objects.create(
            wp_id=990001,
            content_type=Content.PROPERTY,
            title="Alert Tower",
            slug="alert-tower",
            status=Content.PUBLISH,
            published_at=timezone.now() - timedelta(hours=2),
        )
        self.project, _ = PreComProperty.objects.update_or_create(
            content=self.content,
            defaults={
                "price": Decimal("800000"),
                "bedrooms": 2,
                "address": "Toronto",
                "sales_stage": PreComProperty.SALES_STAGE_NOW_SELLING,
            },
        )

        owner = get_user_model().objects.create_user(
            email="owner-assign@example.com", password="pass12345", is_active=True
        )
        self.assignment = ListingSubmission.objects.create(
            submitted_by=owner,
            submitter_type=ListingSubmission.SubmitterType.OWNER,
            purpose=ListingSubmission.Purpose.ASSIGNMENT,
            status=ListingSubmission.Status.APPROVED,
            publication_consent=True,
            address_line_1="88 King",
            city="Toronto",
            property_type="Condo",
            bedrooms=2,
            bathrooms=Decimal("1.0"),
            asking_price=Decimal("700000"),
            project_name="King Assignment",
            builder_name="King Co",
            occupancy_date=date(2027, 6, 1),
            original_purchase_price=Decimal("650000"),
            ownership_confirmed=True,
            consent_to_advertise=True,
            contact_name="Pat",
            contact_email="pat@example.com",
            contact_phone="4165550199",
            reviewed_at=timezone.now() - timedelta(hours=1),
            submitted_at=timezone.now() - timedelta(days=1),
        )

    def test_create_precon_saved_search(self):
        response = self.client.post(
            SAVED_URL,
            {
                "name": "Precon Toronto",
                "filters_json": {
                    "transaction_type": "precon",
                    "price_min": "500000",
                },
                "alert_cadence": SavedSearch.ALERT_DAILY,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual(body["inventory_kind"], "precon")
        self.assertEqual(body["filters_json"]["transaction_type"], "precon")
        self.assertEqual(body["alert_cadence"], SavedSearch.ALERT_DAILY)

    def test_create_assignment_saved_search(self):
        response = self.client.post(
            SAVED_URL,
            {
                "name": "Assignments GTA",
                "filters_json": {"transaction_type": "assignment", "city": "Toronto"},
                "alert_cadence": SavedSearch.ALERT_OFF,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["inventory_kind"], "assignment")

    def test_create_all_transactions_saved_search(self):
        response = self.client.post(
            SAVED_URL,
            {
                "name": "Everything in Toronto",
                "filters_json": {"transaction_type": "all", "city": "Toronto"},
                "alert_cadence": SavedSearch.ALERT_OFF,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["filters_json"]["transaction_type"], "all")
        self.assertEqual(response.json()["inventory_kind"], "mls")

    def test_rejects_unknown_transaction_type(self):
        response = self.client.post(
            SAVED_URL,
            {
                "name": "Bad",
                "filters_json": {"transaction_type": "lease"},
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_find_new_precon_matches(self):
        search = SavedSearch.objects.create(
            user=self.user,
            name="Precon alert",
            filters_json={"transaction_type": "precon"},
            alert_cadence=SavedSearch.ALERT_DAILY,
        )
        since = timezone.now() - timedelta(hours=6)
        matches = alerts.find_new_matches(search, since)
        ids = [row.get("id") for row in matches]
        self.assertIn(self.project.id, ids)
        self.assertTrue(all(row.get("inventory_kind") == "precon" for row in matches))

        # Outside the window → no match (project published before this since).
        too_recent = timezone.now() - timedelta(minutes=30)
        self.assertEqual(alerts.find_new_matches(search, too_recent), [])

    def test_find_new_assignment_matches(self):
        search = SavedSearch.objects.create(
            user=self.user,
            name="Assign alert",
            filters_json={"transaction_type": "assignment", "city": "Toronto"},
            alert_cadence=SavedSearch.ALERT_DAILY,
        )
        since = timezone.now() - timedelta(hours=6)
        matches = alerts.find_new_matches(search, since)
        ids = [row.get("id") for row in matches]
        self.assertIn(self.assignment.id, ids)
