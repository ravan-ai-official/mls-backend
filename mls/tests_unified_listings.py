"""Unified filter: precon + assignment transaction types."""

from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from mls.models import Content, ListingSubmission, PreComProperty, Taxonomy
from mls.services.search_filters_schema import (
    get_search_filters_schema,
    visible_fields_for,
)
from mls.services.unified_listings import (
    filter_assignment_queryset,
    filter_precon_queryset,
    is_non_mls_transaction,
    normalize_assignment,
    normalize_precon,
    stamp_mls_rows,
)

FILTER_URL = "/api/mls/properties/filter/"
SCHEMA_URL = "/api/mls/properties/filter-schema/"
FACETS_URL = "/api/mls/properties/facets/"
MAP_URL = "/api/mls/properties/map-aggregates/"


class UnifiedListingsHelperTests(SimpleTestCase):
    databases = []

    def test_is_non_mls_transaction(self):
        self.assertTrue(is_non_mls_transaction({"transaction_type": "precon"}))
        self.assertTrue(is_non_mls_transaction({"transaction_type": "assignment"}))
        self.assertFalse(is_non_mls_transaction({"transaction_type": "sale"}))
        self.assertFalse(is_non_mls_transaction({}))

    def test_stamp_mls_rows(self):
        rows = stamp_mls_rows([{"listing_key": "X1"}])
        self.assertEqual(rows[0]["inventory_kind"], "mls")


class SearchFiltersSchemaPreconTests(SimpleTestCase):
    databases = []

    def test_schema_includes_precon_and_assignment(self):
        schema = get_search_filters_schema()
        self.assertEqual(schema["version"], 4)
        values = [opt["value"] for opt in schema["primary_bar"][1]["options"]]
        self.assertIn("precon", values)
        self.assertIn("assignment", values)
        self.assertEqual(
            [opt["value"] for opt in schema["property_types"]],
            ["detached", "semi", "townhouse", "condo"],
        )
        for txn in ("sale", "rent", "sold", "precon", "assignment"):
            entry = schema["sheet_visibility_by_transaction"][txn]
            self.assertIn("common_filters", entry)
            self.assertIn("property_type_filters", entry)
            self.assertEqual(
                entry["supported_property_types"],
                ["detached", "semi", "townhouse", "condo"],
            )
        precon = schema["sheet_visibility_by_transaction"]["precon"]
        self.assertEqual(precon["inventory_kind"], "precon")
        self.assertIn("sales_stage", precon["show"])
        self.assertIn("sold_within_days", precon["hide"])

    def test_dynamic_filter_intersection(self):
        # 0 property types -> transaction common filters only.
        sale_common = set(visible_fields_for("sale", []))
        self.assertIn("building_area_min", sale_common)
        self.assertNotIn("basement", sale_common)
        self.assertNotIn("lot_size_min", sale_common)
        self.assertNotIn("association_fee_min", sale_common)

        # Single property type -> common + property-specific.
        sale_detached = set(visible_fields_for("sale", ["detached"]))
        self.assertIn("basement", sale_detached)
        self.assertIn("lot_size_min", sale_detached)
        self.assertIn("garages", sale_detached)
        self.assertNotIn("association_fee_min", sale_detached)

        sale_condo = set(visible_fields_for("sale", ["condo"]))
        self.assertIn("association_fee_min", sale_condo)
        self.assertIn("garages", sale_condo)
        self.assertNotIn("basement", sale_condo)
        self.assertNotIn("lot_size_min", sale_condo)

        # Multiple property types -> strict intersection.
        sale_det_condo = set(visible_fields_for("sale", ["detached", "condo"]))
        self.assertIn("garages", sale_det_condo)
        self.assertNotIn("basement", sale_det_condo)
        self.assertNotIn("lot_size_min", sale_det_condo)
        self.assertNotIn("association_fee_min", sale_det_condo)

        # Rent hides tax and lot_size even for detached.
        rent_detached = set(visible_fields_for("rent", ["detached"]))
        self.assertIn("basement", rent_detached)
        self.assertNotIn("tax_min", rent_detached)
        self.assertNotIn("lot_size_min", rent_detached)

        # Precon intersection: detached + condo keeps garages, drops lot_size.
        precon_det = set(visible_fields_for("precon", ["detached"]))
        self.assertIn("lot_size_min", precon_det)
        self.assertIn("garages", precon_det)
        precon_det_condo = set(visible_fields_for("precon", ["detached", "condo"]))
        self.assertIn("garages", precon_det_condo)
        self.assertNotIn("lot_size_min", precon_det_condo)

        # Assignment intersection: detached + condo drops both stories and maintenance.
        assign_det_condo = set(visible_fields_for("assignment", ["detached", "condo"]))
        self.assertIn("building_area_min", assign_det_condo)
        self.assertNotIn("stories_min", assign_det_condo)
        self.assertNotIn("association_fee_min", assign_det_condo)
        assign_town_condo = set(visible_fields_for("assignment", ["townhouse", "condo"]))
        self.assertIn("association_fee_min", assign_town_condo)
        self.assertNotIn("stories_min", assign_town_condo)

    def test_schema_v4_precon_assignment_contract(self):
        schema = get_search_filters_schema()
        for txn in ("sale", "rent", "sold", "precon", "assignment"):
            self.assertTrue(
                schema["sheet_visibility_by_transaction"][txn]["property_type_applicable"]
            )
        precon_common = set(visible_fields_for("precon", []))
        for field in (
            "city",
            "neighbourhood",
            "occupancy_year_min",
            "occupancy_year_max",
            "common_interest",
            "developer_name",
            "sales_stage",
        ):
            self.assertIn(field, precon_common)
        self.assertNotIn("stories_min", precon_common)
        precon_det = set(visible_fields_for("precon", ["detached"]))
        self.assertTrue({"stories_min", "basement", "lot_size_min"} <= precon_det)
        precon_condo = set(visible_fields_for("precon", ["condo"]))
        self.assertIn("association_fee_min", precon_condo)
        self.assertNotIn("basement", precon_condo)

        assign_common = set(visible_fields_for("assignment", []))
        for field in ("builder_name", "occupancy_year_min", "has_parking", "has_locker"):
            self.assertIn(field, assign_common)
        self.assertNotIn("developer_name", assign_common)
        # Private form fields are never filterable.
        flat = str(schema["sheet_visibility_by_transaction"]["assignment"])
        for private in ("original_purchase_price", "deposit_paid", "assignment_fee"):
            self.assertNotIn(private, flat)

        option_sets = schema["option_sets"]
        self.assertIn(
            "Condo / Strata",
            [o["value"] for o in option_sets["assignment_ownership_titles"]],
        )
        self.assertIn(
            "Condo townhouse",
            [o["value"] for o in option_sets["assignment_property_types"]],
        )

    def test_visible_fields_intersect_with_available_fields(self):
        available = {"city", "keywords", "stories_min"}
        self.assertEqual(
            visible_fields_for("assignment", ["detached"], available),
            ["city", "keywords", "stories_min"],
        )
        self.assertEqual(visible_fields_for("precon", [], []), [])


class UnifiedListingsAPITests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.content = Content.objects.create(
            wp_id=880001,
            content_type=Content.PROPERTY,
            title="Sky Tower Residences",
            slug="sky-tower-residences",
            status=Content.PUBLISH,
            published_at=timezone.now(),
        )
        # Signal may auto-create PreComProperty; update or create explicitly.
        self.project, _ = PreComProperty.objects.update_or_create(
            content=self.content,
            defaults={
                "price": Decimal("750000"),
                "bedrooms": 2,
                "bathrooms": Decimal("2.0"),
                "area": Decimal("900"),
                "address": "100 King St W, Toronto",
                "developer_name": "Sky Builders",
                "sales_stage": PreComProperty.SALES_STAGE_NOW_SELLING,
                "latitude": Decimal("43.6500000"),
                "longitude": Decimal("-79.3800000"),
            },
        )
        sold_out_content = Content.objects.create(
            wp_id=880002,
            content_type=Content.PROPERTY,
            title="Sold Out Place",
            slug="sold-out-place",
            status=Content.PUBLISH,
            published_at=timezone.now(),
        )
        PreComProperty.objects.update_or_create(
            content=sold_out_content,
            defaults={
                "price": Decimal("500000"),
                "bedrooms": 1,
                "sales_stage": PreComProperty.SALES_STAGE_SOLD_OUT,
                "address": "Toronto",
            },
        )

        user = get_user_model().objects.create_user(
            email="assigner@example.com", password="pass12345"
        )
        self.assignment = ListingSubmission.objects.create(
            submitted_by=user,
            submitter_type=ListingSubmission.SubmitterType.OWNER,
            purpose=ListingSubmission.Purpose.ASSIGNMENT,
            status=ListingSubmission.Status.APPROVED,
            publication_consent=True,
            address_line_1="200 Queen St",
            city="Toronto",
            province="ON",
            postal_code="M5V2A1",
            property_type="Condo",
            bedrooms=2,
            bathrooms=Decimal("1.0"),
            asking_price=Decimal("650000"),
            project_name="Queen Condo",
            builder_name="Queen Build Co",
            occupancy_date=date(2027, 6, 1),
            original_purchase_price=Decimal("600000"),
            ownership_confirmed=True,
            consent_to_advertise=True,
            contact_name="Pat",
            contact_email="pat@example.com",
            contact_phone="4165550100",
            reviewed_at=timezone.now(),
            submitted_at=timezone.now(),
        )
        # Draft must never appear.
        ListingSubmission.objects.create(
            submitted_by=user,
            submitter_type=ListingSubmission.SubmitterType.OWNER,
            purpose=ListingSubmission.Purpose.ASSIGNMENT,
            status=ListingSubmission.Status.DRAFT,
            publication_consent=True,
            address_line_1="1 Hidden Ave",
            city="Toronto",
            property_type="Condo",
            asking_price=Decimal("100"),
            project_name="Hidden Draft",
            builder_name="X",
            occupancy_date=date(2027, 1, 1),
            original_purchase_price=Decimal("100"),
            ownership_confirmed=True,
            contact_name="Pat",
            contact_email="pat@example.com",
            contact_phone="4165550100",
        )

    def test_filter_precon(self):
        response = self.client.get(
            FILTER_URL,
            {"transaction_type": "precon", "limit": 20, "allow_fallback": "false"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body.get("inventory_kind"), "precon")
        keys = [row.get("listing_key") for row in body["results"]]
        self.assertIn(f"precon-{self.project.id}", keys)
        self.assertTrue(all(row.get("inventory_kind") == "precon" for row in body["results"]))
        # Default excludes sold_out.
        titles = [row.get("title") for row in body["results"]]
        self.assertNotIn("Sold Out Place", titles)

    def test_filter_precon_price(self):
        response = self.client.get(
            FILTER_URL,
            {
                "transaction_type": "precon",
                "price_min": "700000",
                "limit": 20,
                "allow_fallback": "false",
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertGreaterEqual(body["count"], 1)
        for row in body["results"]:
            self.assertGreaterEqual(float(row["list_price"]), 700000)

    def test_filter_assignment(self):
        response = self.client.get(
            FILTER_URL,
            {"transaction_type": "assignment", "limit": 20, "allow_fallback": "false"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body.get("inventory_kind"), "assignment")
        self.assertGreaterEqual(body["count"], 1)
        ids = [row.get("id") for row in body["results"]]
        self.assertIn(self.assignment.id, ids)
        self.assertTrue(all(row.get("inventory_kind") == "assignment" for row in body["results"]))
        names = [row.get("project_name") for row in body["results"]]
        self.assertNotIn("Hidden Draft", names)

    def test_normalize_helpers(self):
        card = normalize_precon(self.project)
        self.assertEqual(card["inventory_kind"], "precon")
        self.assertEqual(card["slug"], "sky-tower-residences")
        assign_card = normalize_assignment(self.assignment)
        self.assertEqual(assign_card["inventory_kind"], "assignment")
        self.assertEqual(assign_card["project_name"], "Queen Condo")

    def test_queryset_helpers(self):
        precon_qs = filter_precon_queryset({"transaction_type": "precon", "beds_min": "2"})
        self.assertTrue(precon_qs.filter(pk=self.project.pk).exists())
        assign_qs = filter_assignment_queryset({"city": "Toronto"})
        self.assertTrue(assign_qs.filter(pk=self.assignment.pk).exists())

    def test_facets_non_mls_safe(self):
        response = self.client.get(FACETS_URL, {"transaction_type": "precon"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body.get("inventory_kind"), "precon")
        self.assertEqual(body.get("open_house"), 0)

    def test_map_assignment_empty(self):
        response = self.client.get(
            MAP_URL,
            {
                "transaction_type": "assignment",
                "latitude_min": 43.0,
                "latitude_max": 44.0,
                "longitude_min": -80.0,
                "longitude_max": -79.0,
                "zoom": 12,
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body.get("inventory_kind"), "assignment")
        self.assertEqual(body.get("results"), [])

    def test_map_precon_pins(self):
        response = self.client.get(
            MAP_URL,
            {
                "transaction_type": "precon",
                "latitude_min": 43.0,
                "latitude_max": 44.0,
                "longitude_min": -80.0,
                "longitude_max": -79.0,
                "zoom": 12,
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body.get("inventory_kind"), "precon")
        self.assertTrue(any(p.get("id") == self.project.id for p in body.get("results") or []))

    def test_schema_endpoint(self):
        response = self.client.get(SCHEMA_URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json().get("version"), 4)

    def test_filter_precon_home_type_garages_and_lot_size(self):
        tax_condo = Taxonomy.objects.create(
            wp_id=99001, taxonomy=Taxonomy.PROPERTY_TYPE, name="Condo", slug="condo"
        )
        tax_detached = Taxonomy.objects.create(
            wp_id=99002, taxonomy=Taxonomy.PROPERTY_TYPE, name="Detached", slug="detached"
        )
        tax_semi = Taxonomy.objects.create(
            wp_id=99003, taxonomy=Taxonomy.PROPERTY_TYPE, name="Semi-Detached", slug="semi-detached"
        )
        self.content.taxonomies.add(tax_condo)
        self.project.garages = 1
        self.project.save(update_fields=["garages"])

        det_content = Content.objects.create(
            wp_id=880010,
            content_type=Content.PROPERTY,
            title="Oak Detached Estates",
            slug="oak-detached-estates",
            status=Content.PUBLISH,
            published_at=timezone.now(),
        )
        det_content.taxonomies.add(tax_detached)
        det_proj, _ = PreComProperty.objects.update_or_create(
            content=det_content,
            defaults={
                "price": Decimal("1200000"),
                "bedrooms": 4,
                "garages": 2,
                "lot_size": Decimal("50"),
                "sales_stage": PreComProperty.SALES_STAGE_NOW_SELLING,
                "address": "Toronto",
            },
        )

        semi_content = Content.objects.create(
            wp_id=880011,
            content_type=Content.PROPERTY,
            title="Maple Semi Homes",
            slug="maple-semi-homes",
            status=Content.PUBLISH,
            published_at=timezone.now(),
        )
        semi_content.taxonomies.add(tax_semi)
        semi_proj, _ = PreComProperty.objects.update_or_create(
            content=semi_content,
            defaults={
                "price": Decimal("950000"),
                "bedrooms": 3,
                "garages": 1,
                "lot_size": Decimal("30"),
                "sales_stage": PreComProperty.SALES_STAGE_NOW_SELLING,
                "address": "Toronto",
            },
        )

        # Detached must NOT match Semi-Detached.
        det_qs = filter_precon_queryset({"home_type": "detached"})
        det_ids = set(det_qs.values_list("pk", flat=True))
        self.assertIn(det_proj.pk, det_ids)
        self.assertNotIn(semi_proj.pk, det_ids)
        self.assertNotIn(self.project.pk, det_ids)

        # Multi-select home_type (detached + condo) via API.
        response = self.client.get(
            FILTER_URL,
            {
                "transaction_type": "precon",
                "home_type": ["detached", "condo"],
                "garages_min": "1",
                "allow_fallback": "false",
            },
        )
        self.assertEqual(response.status_code, 200)
        ids = {row["id"] for row in response.json()["results"]}
        self.assertIn(det_proj.id, ids)
        self.assertIn(self.project.id, ids)
        self.assertNotIn(semi_proj.id, ids)

        # lot_size_min filters detached estates cleanly.
        lot_qs = filter_precon_queryset({"home_type": "detached", "lot_size_min": "40"})
        self.assertEqual(list(lot_qs.values_list("pk", flat=True)), [det_proj.pk])

    def test_filter_assignment_home_type_and_extra_fields(self):
        self.assignment.interior_area_sqft = 850
        self.assignment.maintenance_fees = Decimal("520.00")
        self.assignment.ownership_title = "Condo/Strata"
        self.assignment.save(
            update_fields=["interior_area_sqft", "maintenance_fees", "ownership_title"]
        )

        user = self.assignment.submitted_by
        det_assign = ListingSubmission.objects.create(
            submitted_by=user,
            submitter_type=ListingSubmission.SubmitterType.OWNER,
            purpose=ListingSubmission.Purpose.ASSIGNMENT,
            status=ListingSubmission.Status.APPROVED,
            publication_consent=True,
            address_line_1="55 Oak Rd",
            city="Toronto",
            province="ON",
            postal_code="L6H 1A2",
            property_type="Detached",
            ownership_title="Freehold",
            bedrooms=4,
            bathrooms=Decimal("3.0"),
            storeys=2,
            interior_area_sqft=2400,
            asking_price=Decimal("1350000"),
            project_name="Oak Estates",
            builder_name="Oak Co",
            occupancy_date=date(2027, 9, 1),
            original_purchase_price=Decimal("1250000"),
            ownership_confirmed=True,
            consent_to_advertise=True,
            contact_name="Pat",
            contact_email="pat@example.com",
            contact_phone="4165550100",
            reviewed_at=timezone.now(),
            submitted_at=timezone.now(),
        )
        semi_assign = ListingSubmission.objects.create(
            submitted_by=user,
            submitter_type=ListingSubmission.SubmitterType.OWNER,
            purpose=ListingSubmission.Purpose.ASSIGNMENT,
            status=ListingSubmission.Status.APPROVED,
            publication_consent=True,
            address_line_1="57 Oak Rd",
            city="Toronto",
            province="ON",
            postal_code="L6H 1A3",
            property_type="Semi-Detached",
            ownership_title="Freehold",
            bedrooms=3,
            bathrooms=Decimal("2.5"),
            storeys=2,
            interior_area_sqft=1800,
            asking_price=Decimal("1050000"),
            project_name="Oak Semis",
            builder_name="Oak Co",
            occupancy_date=date(2027, 9, 1),
            original_purchase_price=Decimal("980000"),
            ownership_confirmed=True,
            consent_to_advertise=True,
            contact_name="Pat",
            contact_email="pat@example.com",
            contact_phone="4165550100",
            reviewed_at=timezone.now(),
            submitted_at=timezone.now(),
        )

        # Detached must not match Semi-Detached.
        det_qs = filter_assignment_queryset({"home_type": "detached"})
        self.assertEqual(list(det_qs.values_list("pk", flat=True)), [det_assign.pk])

        # Multi-select home_type (detached + condo) + sqft_min via API.
        response = self.client.get(
            FILTER_URL,
            {
                "transaction_type": "assignment",
                "home_type": ["detached", "condo"],
                "sqft_min": "800",
                "allow_fallback": "false",
            },
        )
        self.assertEqual(response.status_code, 200)
        ids = {row["id"] for row in response.json()["results"]}
        self.assertIn(det_assign.id, ids)
        self.assertIn(self.assignment.id, ids)
        self.assertNotIn(semi_assign.id, ids)

        # Condo maintenance_fee_max + postal_code + common_interest.
        condo_qs = filter_assignment_queryset(
            {
                "home_type": "condo",
                "maintenance_fee_max": "600",
                "common_interest": "Condo",
                "postal_code": "M5V",
            }
        )
        self.assertEqual(list(condo_qs.values_list("pk", flat=True)), [self.assignment.pk])

        # Stories filter on detached.
        stories_qs = filter_assignment_queryset({"home_type": "detached", "stories_min": "2"})
        self.assertEqual(list(stories_qs.values_list("pk", flat=True)), [det_assign.pk])
