"""Assignment form rules, public page fields, gated documents and map pins."""

import shutil
import tempfile
from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from mls.models import ListingSubmission, ListingSubmissionMedia
from mls.serializers import ListingSubmissionSerializer
from mls.services import assignment_geocode
from mls.services.unified_listings import filter_assignment_queryset


def full_payload(**overrides):
    data = {
        "submitter_type": "owner",
        "purpose": "assignment",
        "property_type": "Detached home",
        "address_line_1": "1 Main St",
        "city": "Vaughan",
        "postal_code": "L4L 1A1",
        "bedrooms": "4",
        "bathrooms": "3",
        "storeys": 2,
        "lot_size": "40 x 110 ft",
        "parking": "2",
        "locker": "None",
        "garage": "2-car attached",
        "maintenance_fees": "0",
        "interior_area_sqft": 2400,
        "project_name": "Line 5",
        "builder_name": "Builder Co",
        "agreement_date": "2024-01-10",
        "occupancy_date": "2027-06-01",
        "original_purchase_price": "1200000",
        "deposit_paid": "120000",
        "assignment_fee": "25000",
        "signing_amount": "50000",
        "asking_price": "1350000",
        "available_from": "2027-06-01",
        "description": "Corner lot.",
        "contact_name": "Ana Lee",
        "contact_email": "ana@example.com",
        "contact_phone": "4165550100",
        "incentives": ["Free upgrades", " free upgrades ", "", "Capped levies"],
        "amenities": ["Park"],
        "key_features": ["9' ceilings"],
    }
    data.update(overrides)
    return data


class AssignmentFormRulesTests(TestCase):
    def test_full_detached_assignment_is_accepted_and_lists_are_cleaned(self):
        serializer = ListingSubmissionSerializer(data=full_payload())
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["incentives"], ["Free upgrades", "Capped levies"])

    def test_core_fields_are_required(self):
        serializer = ListingSubmissionSerializer(data=full_payload(signing_amount=None))
        self.assertFalse(serializer.is_valid())
        self.assertIn("signing_amount", serializer.errors)

    def test_optional_fields_can_be_left_out(self):
        # Unit, parking, garage, assignment fee and maintenance fee are optional;
        # lot size is no longer asked.
        serializer = ListingSubmissionSerializer(
            data=full_payload(
                address_line_2="", parking="", garage="", assignment_fee=None,
                maintenance_fees=None, lot_size="", locker="", floors="", storeys=None,
            )
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_condo_needs_floor_and_locker_not_storeys(self):
        serializer = ListingSubmissionSerializer(
            data=full_payload(property_type="Condo apartment", storeys=None, lot_size="", locker="")
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("floors", serializer.errors)
        self.assertIn("locker", serializer.errors)
        self.assertNotIn("storeys", serializer.errors)
        self.assertNotIn("address_line_2", serializer.errors)
        ok = ListingSubmissionSerializer(
            data=full_payload(property_type="Condo apartment", storeys=None, lot_size="", floors="12", locker="None", garage="")
        )
        self.assertTrue(ok.is_valid(), ok.errors)

    def test_bad_list_shape_is_rejected(self):
        serializer = ListingSubmissionSerializer(data=full_payload(amenities="Park"))
        self.assertFalse(serializer.is_valid())
        self.assertIn("amenities", serializer.errors)


def approved(**overrides):
    user = get_user_model().objects.create_user(
        email=f"seller{ListingSubmission.objects.count()}@example.com", password="safe-password-123"
    )
    values = dict(
        submitted_by=user, submitter_type="owner", purpose="assignment", status="approved",
        publication_consent=True, address_line_1="1 Main St", city="Vaughan", property_type="Condo townhouse",
        asking_price=Decimal("900000"), contact_name="Ana", contact_email="ana@example.com",
        contact_phone="4165550100", occupancy_date=date(2027, 6, 1), incentives=["Free upgrades"],
    )
    values.update(overrides)
    return ListingSubmission.objects.create(**values)


_MEDIA = tempfile.mkdtemp(prefix="assignment-docs-")


# Uploaded test files go to a temp folder, never the repo's media/.
@override_settings(
    MEDIA_ROOT=_MEDIA,
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)
class AssignmentPublicPageTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(_MEDIA, ignore_errors=True)

    def test_public_detail_has_lists_documents_and_ownership(self):
        sub = approved(ownership_title="Freehold")
        ListingSubmissionMedia.objects.create(
            submission=sub, media_type="site_plan", file=ContentFile(b"%PDF", name="site.pdf")
        )
        ListingSubmissionMedia.objects.create(
            submission=sub, media_type="supporting_document", file=ContentFile(b"%PDF", name="private.pdf")
        )
        body = self.client.get(f"/api/mls/listing-submissions/public/{sub.pk}/").json()
        self.assertEqual(body["incentives"], ["Free upgrades"])
        self.assertEqual(body["documents"], {"floor_plan": 0, "features_finishes": 0, "site_plan": 1})
        self.assertEqual(body["ownership_title"], "Freehold")

    def test_documents_need_a_verified_phone(self):
        sub = approved()
        ListingSubmissionMedia.objects.create(
            submission=sub, media_type="floor_plan", file=ContentFile(b"%PDF", name="plan.pdf")
        )
        url = f"/api/mls/listing-submissions/public/{sub.pk}/document/"
        buyer = get_user_model().objects.create_user(email="buyer@example.com", password="safe-password-123")
        client = APIClient()
        self.assertEqual(client.post(url, {"type": "floor_plan"}, format="json").status_code, 401)
        client.force_authenticate(buyer)
        self.assertEqual(client.post(url, {"type": "floor_plan"}, format="json").status_code, 403)
        buyer.phone_verified = True
        buyer.save(update_fields=["phone_verified"])
        response = client.post(url, {"type": "floor_plan"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["files"]), 1)
        self.assertEqual(client.post(url, {"type": "supporting_document"}, format="json").status_code, 400)
        self.assertEqual(client.post(url, {"type": "site_plan"}, format="json").status_code, 404)


class AssignmentSearchTests(TestCase):
    def test_form_home_types_and_map_bounds(self):
        town = approved(property_type="Condo townhouse", latitude=Decimal("43.8"), longitude=Decimal("-79.5"))
        flat = approved(property_type="Condo apartment")
        keys = lambda params: set(filter_assignment_queryset(params).values_list("pk", flat=True))  # noqa: E731
        self.assertEqual(keys({"home_type": "condo_townhouse"}), {town.pk})
        self.assertEqual(keys({"home_type": "condo"}), {flat.pk})
        self.assertEqual(keys({"home_type": "townhouse"}), {town.pk})
        bounds = {"lat_min": "43.7", "lat_max": "43.9", "lng_min": "-79.6", "lng_max": "-79.4"}
        self.assertEqual(keys(bounds), {town.pk})

    def test_several_cities_at_once(self):
        brampton = approved(city="brampton")
        vaughan = approved(city="Woodbridge")
        approved(city="Kingston")
        keys = lambda params: set(filter_assignment_queryset(params).values_list("pk", flat=True))  # noqa: E731
        self.assertEqual(keys({"city": "Brampton,Vaughan,King"}), {brampton.pk, vaughan.pk})
        self.assertEqual(keys({"city": "Brampton"}), {brampton.pk})


class AssignmentPinTests(TestCase):
    @override_settings(PRECON_AUTO_GEOCODE=True)
    def test_pin_is_placed_and_moves_with_the_address(self):
        sub = approved()
        with mock.patch.object(assignment_geocode, "geocode_address", return_value=(43.8, -79.5)) as lookup:
            self.assertTrue(assignment_geocode.ensure_assignment_coordinates(sub))
            self.assertFalse(assignment_geocode.ensure_assignment_coordinates(sub))
            self.assertEqual(lookup.call_count, 1)
            lookup.return_value = (43.9, -79.4)
            assignment_geocode.refresh_assignment_coordinates(sub, ["address_line_1"])
        sub.refresh_from_db()
        self.assertEqual(sub.latitude, Decimal("43.900000"))

    @override_settings(PRECON_AUTO_GEOCODE=True)
    def test_intersection_tries_each_street(self):
        sub = approved(address_line_1="Douro St & Manuel St", city="Stratford")
        replies = {"Douro St & Manuel St": (None, None), "Douro St": (43.37, -80.98)}
        with mock.patch.object(
            assignment_geocode, "geocode_address", side_effect=lambda q, **_: replies.get(q, (None, None))
        ) as lookup:
            self.assertTrue(assignment_geocode.ensure_assignment_coordinates(sub))
        self.assertEqual([c.args[0] for c in lookup.call_args_list], ["Douro St & Manuel St", "Douro St"])
        self.assertEqual(sub.latitude, Decimal("43.370000"))

    @override_settings(PRECON_AUTO_GEOCODE=True)
    def test_unknown_address_uses_the_project_pin(self):
        sub = approved()
        with mock.patch.object(assignment_geocode, "geocode_address", return_value=(None, None)), mock.patch.object(
            assignment_geocode, "_project_pin", return_value=(43.37, -80.98)
        ):
            self.assertTrue(assignment_geocode.ensure_assignment_coordinates(sub))
        sub.refresh_from_db()
        self.assertEqual(sub.longitude, Decimal("-80.980000"))

    @override_settings(PRECON_AUTO_GEOCODE=True, RUN_SIDE_WORK_INLINE=True)
    def test_viewing_an_unpinned_assignment_looks_it_up_once(self):
        from django.core.cache import cache

        cache.clear()
        sub = approved()
        with mock.patch.object(assignment_geocode, "geocode_address", return_value=(43.8, -79.5)) as lookup:
            self.client.get(f"/api/mls/listing-submissions/public/{sub.pk}/")
            self.client.get(f"/api/mls/listing-submissions/public/{sub.pk}/")
        self.assertEqual(lookup.call_count, 1)
        sub.refresh_from_db()
        self.assertIsNotNone(sub.latitude)

    @override_settings(PRECON_AUTO_GEOCODE=True)
    def test_a_lookup_outside_ontario_is_ignored(self):
        sub = approved()
        with mock.patch.object(assignment_geocode, "geocode_address", return_value=(51.5, -0.1)):
            self.assertFalse(assignment_geocode.ensure_assignment_coordinates(sub))


_SUBMIT_MEDIA = tempfile.mkdtemp(prefix="assignment-submit-")


@override_settings(
    MEDIA_ROOT=_SUBMIT_MEDIA,
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)
@mock.patch("mls.services.lead_ghl.push_lead_to_ghl")
class AssignmentSubmitPhotoTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(_SUBMIT_MEDIA, ignore_errors=True)

    def draft(self):
        sub = approved(status="draft", ownership_confirmed=True, consent_to_advertise=True)
        sub.submitted_by.phone_verified = True
        sub.submitted_by.save(update_fields=["phone_verified"])
        client = APIClient()
        client.force_authenticate(sub.submitted_by)
        return sub, client

    def submit(self, client, sub):
        return client.post(f"/api/mls/listing-submissions/{sub.pk}/submit/")

    def test_assignment_without_a_photo_is_refused(self, _ghl):
        sub, client = self.draft()
        ListingSubmissionMedia.objects.create(
            submission=sub, media_type="floor_plan", file=ContentFile(b"%PDF", name="plan.pdf")
        )
        response = self.submit(client, sub)
        self.assertEqual(response.status_code, 400)
        self.assertIn("photos", response.data)
        sub.refresh_from_db()
        self.assertEqual(sub.status, "draft")

    def test_assignment_with_a_photo_is_submitted(self, _ghl):
        sub, client = self.draft()
        ListingSubmissionMedia.objects.create(
            submission=sub, media_type="photo", file=ContentFile(b"jpg", name="front.jpg")
        )
        response = self.submit(client, sub)
        self.assertEqual(response.status_code, 200, response.data)
        sub.refresh_from_db()
        self.assertEqual(sub.status, "submitted")
