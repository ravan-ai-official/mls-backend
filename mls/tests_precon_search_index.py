"""Denormalized precon search columns, dynamic filters and non-MLS facets."""

from datetime import date
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from mls.models import Content, ContentMeta, ListingSubmission, PreComProperty, Taxonomy
from mls.services.precon_search_index import (
    encode_home_types,
    home_type_keys_for,
    parse_decimal,
    parse_int,
    parse_year,
    sync_precon_search_fields,
)
from mls.services.unified_listings import (
    filter_assignment_queryset,
    filter_precon_queryset,
    non_mls_facets,
)

FACETS_URL = "/api/mls/properties/facets/"
FILTER_URL = "/api/mls/properties/filter/"


class PreconParsingTests(SimpleTestCase):
    databases = []

    def test_parsers_are_fault_tolerant(self):
        self.assertEqual(parse_int("3 storeys"), 3)
        self.assertIsNone(parse_int("n/a"))
        self.assertEqual(parse_year("Spring 2027"), 2027)
        self.assertIsNone(parse_year("TBD"))
        self.assertEqual(parse_decimal("$1,450.50/mo"), Decimal("1450.50"))
        self.assertIsNone(parse_decimal(""))

    def test_home_type_mapping(self):
        self.assertEqual(home_type_keys_for("Detached Homes"), {"detached"})
        self.assertEqual(home_type_keys_for("Semi-Detached"), {"semi"})
        self.assertEqual(home_type_keys_for("Townhomes"), {"townhouse"})
        self.assertEqual(home_type_keys_for("Condo Apartments"), {"condo"})
        self.assertEqual(home_type_keys_for("Condo Townhouse"), {"townhouse", "condo_townhouse"})
        self.assertEqual(home_type_keys_for("Pre Construction"), set())
        self.assertEqual(encode_home_types({"condo", "detached"}), ",detached,condo,")
        self.assertEqual(encode_home_types(set()), "")


def _make_project(wp_id: int, title: str, meta: dict | None = None, **precon_fields):
    content = Content.objects.create(
        wp_id=wp_id,
        content_type=Content.PROPERTY,
        title=title,
        slug=title.lower().replace(" ", "-"),
        status=Content.PUBLISH,
        published_at=timezone.now(),
    )
    for key, value in (meta or {}).items():
        ContentMeta.objects.create(content=content, key=key, value=value)
    precon_fields.setdefault("sales_stage", PreComProperty.SALES_STAGE_NOW_SELLING)
    precon, _ = PreComProperty.objects.update_or_create(content=content, defaults=precon_fields)
    precon.refresh_from_db()
    return content, precon


class PreconSyncTests(TestCase):
    def test_sync_from_meta_and_taxonomies(self):
        content, precon = _make_project(
            910001,
            "Lakeview Towns",
            {
                "city": "Mississauga",
                "neighbourhood": "Port Credit",
                "occupancy_year": "Spring 2027",
                "ownership_type": "Freehold",
                "property_types": "Townhomes, Condo Apartments",
                "stories": "3",
                "basement": "Finished",
                "maintenance_fees": "$450/mo",
                "bedrooms_max": "4",
                "bathrooms_max": "3.5",
                "area_min": "900",
                "area_max": "1800",
                "incentives": "Free assignment|Capped levies",
            },
            price=Decimal("899000"),
            bedrooms=2,
            bathrooms=Decimal("2.0"),
            area=Decimal("900"),
        )
        self.assertEqual(precon.city, "Mississauga")
        self.assertEqual(precon.neighbourhood, "Port Credit")
        # Freehold ownership marks the town type as a freehold townhome too.
        self.assertEqual(precon.home_types, ",townhouse,condo,freehold_townhouse,")
        self.assertEqual(precon.occupancy_year, 2027)
        self.assertEqual(precon.ownership_type, "Freehold")
        self.assertEqual(precon.stories, 3)
        self.assertEqual(precon.basement, "Finished")
        self.assertEqual(precon.maintenance_fee, Decimal("450"))
        self.assertEqual(precon.bedrooms_max, 4)
        self.assertEqual(precon.bathrooms_max, Decimal("3.5"))
        self.assertEqual(precon.area_max, Decimal("1800"))
        self.assertIn("capped levies", precon.search_text)

        tax = Taxonomy.objects.create(
            wp_id=990101, taxonomy=Taxonomy.PROPERTY_TYPE, name="Detached", slug="detached"
        )
        content.taxonomies.add(tax)
        precon.refresh_from_db()
        self.assertEqual(precon.home_types, ",detached,townhouse,condo,freehold_townhouse,")

    def test_signals_keep_columns_in_sync(self):
        content, precon = _make_project(910002, "Sync Place", {"city": "Toronto"})
        self.assertEqual(precon.city, "Toronto")

        ContentMeta.objects.filter(content=content, key="city").first().delete()
        precon.refresh_from_db()
        self.assertEqual(precon.city, "")

        ContentMeta.objects.update_or_create(
            content=content, key="occupancy_year", defaults={"value": "2029"}
        )
        precon.refresh_from_db()
        self.assertEqual(precon.occupancy_year, 2029)

        # Structured field edits update the max-range fallbacks.
        precon.bedrooms = 3
        precon.save()
        precon.refresh_from_db()
        self.assertEqual(precon.bedrooms_max, 3)

    def test_max_never_below_min(self):
        _, precon = _make_project(
            910003, "Odd Ranges", {"bedrooms_max": "1"}, bedrooms=3, area=Decimal("800")
        )
        self.assertEqual(precon.bedrooms_max, 3)

    def test_backfill_command_and_bad_values(self):
        content, precon = _make_project(910004, "Backfill Me", {"stories": "lots"})
        PreComProperty.objects.filter(pk=precon.pk).update(city="stale", occupancy_year=1999)
        ContentMeta.objects.filter(content=content, key="stories").update(value="2")
        out = StringIO()
        call_command("backfill_precon_search_fields", stdout=out)
        precon.refresh_from_db()
        self.assertEqual(precon.stories, 2)
        self.assertEqual(precon.city, "")
        self.assertIsNone(precon.occupancy_year)
        self.assertIn("Synced", out.getvalue())
        self.assertTrue(sync_precon_search_fields(precon.pk))
        self.assertFalse(sync_precon_search_fields(999999))


class PreconFilterTests(TestCase):
    def setUp(self):
        cache.clear()
        _, self.condo = _make_project(
            920001,
            "Tower Condos",
            {
                "city": "Toronto",
                "neighbourhood": "Downtown",
                "occupancy_year": "2028",
                "ownership_type": "Condo / Strata",
                "property_types": "Condo Apartments",
                "maintenance_fees": "$520/mo",
                "bedrooms_max": "3",
                "area_min": "500",
                "area_max": "1200",
                "amenities": "Gym|Rooftop pool",
            },
            price=Decimal("650000"),
            bedrooms=1,
            bathrooms=Decimal("1.0"),
            area=Decimal("500"),
            developer_name="Skyline Dev",
            address="1 Bay St, Toronto",
            garages=1,
        )
        _, self.detached = _make_project(
            920002,
            "Estate Homes",
            {
                "city": "Vaughan",
                "neighbourhood": "Kleinburg",
                "occupancy_year": "2026",
                "ownership_type": "Freehold",
                "property_types": "Detached",
                "stories": "2",
                "basement": "Unfinished",
            },
            price=Decimal("1800000"),
            bedrooms=4,
            bathrooms=Decimal("3.5"),
            area=Decimal("2800"),
            lot_size=Decimal("45"),
            developer_name="Estate Co",
            address="9 Maple Rd, Vaughan",
        )

    def ids(self, params):
        return set(filter_precon_queryset(params).values_list("pk", flat=True))

    def test_city_neighbourhood_and_developer(self):
        self.assertEqual(self.ids({"city": "Toronto"}), {self.condo.pk})
        self.assertEqual(self.ids({"city": "toronto"}), {self.condo.pk})
        self.assertEqual(self.ids({"neighbourhood": "kleinburg"}), {self.detached.pk})
        self.assertEqual(self.ids({"developer_name": "estate"}), {self.detached.pk})

    def test_keywords_are_text_not_city(self):
        # "Rooftop" appears only in amenities (search_text), not in any city.
        self.assertEqual(self.ids({"keywords": "rooftop"}), {self.condo.pk})
        # Short or blank keywords are ignored rather than matching everything oddly.
        self.assertEqual(self.ids({"keywords": ",x,"}), {self.condo.pk, self.detached.pk})
        # LIKE wildcards are literal.
        self.assertEqual(self.ids({"keywords": "%%"}), set())
        self.assertEqual(self.ids({"search": "Skyline"}), {self.condo.pk})

    def test_range_aware_beds_baths_area(self):
        # Condo ranges 1-3 beds, so it satisfies a 3+ beds search.
        self.assertEqual(self.ids({"bedrooms": "3"}), {self.condo.pk, self.detached.pk})
        self.assertEqual(self.ids({"bedrooms": "4"}), {self.detached.pk})
        self.assertEqual(self.ids({"bathrooms": "2"}), {self.detached.pk})
        # Area 500-1200 overlaps 1000+ ; detached 2800 also.
        self.assertEqual(
            self.ids({"building_area_min": "1000"}), {self.condo.pk, self.detached.pk}
        )
        self.assertEqual(self.ids({"building_area_min": "2000"}), {self.detached.pk})
        self.assertEqual(self.ids({"building_area_max": "600"}), {self.condo.pk})

    def test_new_precon_filters(self):
        self.assertEqual(self.ids({"occupancy_year_min": "2028"}), {self.condo.pk})
        self.assertEqual(self.ids({"occupancy_year_max": "2026"}), {self.detached.pk})
        self.assertEqual(self.ids({"stories_min": "2"}), {self.detached.pk})
        self.assertEqual(self.ids({"basement": "unfinished"}), {self.detached.pk})
        self.assertEqual(self.ids({"basement": "finished"}), set())
        self.assertEqual(self.ids({"basement": "yes"}), {self.detached.pk})
        self.assertEqual(self.ids({"association_fee_max": "600"}), {self.condo.pk})
        self.assertEqual(self.ids({"maintenance_fee_min": "600"}), set())
        self.assertEqual(self.ids({"lot_size_min": "40"}), {self.detached.pk})
        self.assertEqual(self.ids({"garages_min": "1"}), {self.condo.pk})
        # Ownership spelling is normalized both ways.
        self.assertEqual(self.ids({"common_interest": "Condo/Strata"}), {self.condo.pk})
        self.assertEqual(self.ids({"common_interest": "Freehold"}), {self.detached.pk})

    def test_home_type_uses_derived_column(self):
        self.assertEqual(self.ids({"home_type": "condo"}), {self.condo.pk})
        self.assertEqual(self.ids({"home_type": ["detached", "condo"]}), {self.condo.pk, self.detached.pk})
        self.assertEqual(self.ids({"home_type": "semi"}), set())

    def test_sold_out_hidden_by_default(self):
        PreComProperty.objects.filter(pk=self.condo.pk).update(
            sales_stage=PreComProperty.SALES_STAGE_SOLD_OUT
        )
        self.assertEqual(self.ids({}), {self.detached.pk})

    def test_facets_endpoint_precon(self):
        response = APIClient().get(FACETS_URL, {"transaction_type": "precon"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["inventory_kind"], "precon")
        self.assertEqual(body["total"], 2)
        self.assertEqual(body["property_types"]["condo"], 1)
        self.assertEqual(body["property_types"]["detached"], 1)
        self.assertEqual(body["property_types"]["semi"], 0)
        self.assertEqual({c["value"] for c in body["cities"]}, {"Toronto", "Vaughan"})
        self.assertEqual({d["value"] for d in body["developers"]}, {"Skyline Dev", "Estate Co"})
        self.assertEqual([o["value"] for o in body["occupancy_years"]], [2026, 2028])
        self.assertEqual(body["ranges"]["price"], {"min": 650000, "max": 1800000})
        self.assertEqual(body["ranges"]["bedrooms"], {"min": 1, "max": 4})
        available = set(body["available_fields"])
        for field in ("city", "neighbourhood", "occupancy_year_min", "stories_min", "basement"):
            self.assertIn(field, available)
        # The condo project has a garage, so "Parking included" is offered.
        self.assertIn("has_parking", available)
        self.assertNotIn("has_locker", available)
        # Legacy keys stay for older clients.
        self.assertEqual(body["open_house"], 0)
        self.assertIn("status_group", body)

    def test_facets_empty_inventory(self):
        PreComProperty.objects.all().delete()
        body = non_mls_facets(inventory_kind="precon")
        self.assertEqual(body["total"], 0)
        self.assertEqual(body["available_fields"], ["keywords"])
        self.assertEqual(body["cities"], [])

    def test_filter_endpoint_no_false_fallback(self):
        response = APIClient().get(
            FILTER_URL,
            {"transaction_type": "precon", "city": "Calgary", "allow_fallback": "false"},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["count"], 0)
        self.assertEqual(body["results"], [])
        self.assertFalse(body["fallback_applied"])


class AssignmentFilterAndFacetTests(TestCase):
    def setUp(self):
        cache.clear()
        user = get_user_model().objects.create_user(email="a@example.com", password="pass12345")

        def make(**overrides):
            fields = dict(
                submitted_by=user,
                submitter_type=ListingSubmission.SubmitterType.OWNER,
                purpose=ListingSubmission.Purpose.ASSIGNMENT,
                status=ListingSubmission.Status.APPROVED,
                publication_consent=True,
                address_line_1="1 Test St",
                city="Toronto",
                province="ON",
                postal_code="M5V 1A1",
                property_type="Condo apartment",
                ownership_title="Condo / Strata",
                bedrooms=2,
                bathrooms=Decimal("2.0"),
                interior_area_sqft=800,
                asking_price=Decimal("700000"),
                project_name="Tower",
                builder_name="Tridel",
                occupancy_date=date(2027, 6, 1),
                original_purchase_price=Decimal("650000"),
                ownership_confirmed=True,
                consent_to_advertise=True,
                contact_name="Pat",
                contact_email="pat@example.com",
                contact_phone="4165550100",
                parking="1 underground",
                locker="Yes",
                reviewed_at=timezone.now(),
                submitted_at=timezone.now(),
            )
            fields.update(overrides)
            return ListingSubmission.objects.create(**fields)

        self.condo = make()
        self.house = make(
            address_line_1="2 Test St",
            city="Vaughan",
            postal_code="L4H 1A1",
            property_type="Detached home",
            ownership_title="Freehold",
            builder_name="Mattamy",
            occupancy_date=date(2029, 1, 1),
            storeys=2,
            parking="",
            locker="None",
            asking_price=Decimal("1500000"),
        )

    def ids(self, params):
        return set(filter_assignment_queryset(params).values_list("pk", flat=True))

    def test_new_assignment_filters(self):
        self.assertEqual(self.ids({"occupancy_year_min": "2028"}), {self.house.pk})
        self.assertEqual(self.ids({"occupancy_year_max": "2027"}), {self.condo.pk})
        self.assertEqual(self.ids({"builder_name": "tri"}), {self.condo.pk})
        self.assertEqual(self.ids({"has_parking": "1"}), {self.condo.pk})
        self.assertEqual(self.ids({"has_locker": "true"}), {self.condo.pk})
        # Form spelling "Condo / Strata" and MLS spelling "Condo/Strata" are equal.
        self.assertEqual(self.ids({"common_interest": "Condo/Strata"}), {self.condo.pk})
        self.assertEqual(self.ids({"common_interest": "Condo / Strata"}), {self.condo.pk})
        self.assertEqual(self.ids({"common_interest": "Freehold,Leasehold"}), {self.house.pk})

    def test_condo_townhouse_is_a_townhouse_not_a_condo_apartment(self):
        # Same as pre-con: "Condo" means a condo apartment.
        self.condo.property_type = "Condo townhouse"
        self.condo.save(update_fields=["property_type"])
        self.assertIn(self.condo.pk, self.ids({"home_type": "townhouse"}))
        self.assertIn(self.condo.pk, self.ids({"home_type": "condo_townhouse"}))
        self.assertNotIn(self.condo.pk, self.ids({"home_type": "condo"}))

    def test_facets_assignment_no_private_fields(self):
        body = APIClient().get(FACETS_URL, {"transaction_type": "assignment"}).json()
        self.assertEqual(body["inventory_kind"], "assignment")
        self.assertEqual(body["total"], 2)
        self.assertEqual(body["property_types"]["condo"], 1)
        self.assertEqual(body["property_types"]["detached"], 1)
        self.assertEqual({b["value"] for b in body["builders"]}, {"Tridel", "Mattamy"})
        self.assertEqual({o["value"] for o in body["ownership_types"]}, {"Condo / Strata", "Freehold"})
        self.assertEqual([o["value"] for o in body["occupancy_years"]], [2027, 2029])
        self.assertEqual(body["ranges"]["price"], {"min": 700000, "max": 1500000})
        available = set(body["available_fields"])
        for field in ("city", "builder_name", "has_parking", "has_locker", "stories_min"):
            self.assertIn(field, available)
        self.assertNotIn("precon_property", available)
        flat = str(body)
        for private in ("original_purchase_price", "deposit_paid", "assignment_fee", "contact_email"):
            self.assertNotIn(private, flat)
