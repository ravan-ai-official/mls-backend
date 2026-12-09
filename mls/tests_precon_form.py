"""The client's per-home-type precon form: JSON validation, index derivation
from home types, ownership vocabulary and closing-year overlap."""

import json
from decimal import Decimal

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from mls.models import Content, ContentMeta, PreComProperty
from mls.serializers_studio import StudioPreconWriteSerializer
from mls.services.precon_form import (
    DEPOSIT_PLANS_KEY,
    HOME_COLLECTIONS_KEY,
    MAX_HOME_TYPES,
    FormMetaError,
    clean_deposit_plans,
    clean_documents,
    clean_form_meta,
    clean_home_collections,
)
from mls.services.precon_search_index import (
    derive_from_home_types,
    home_type_keys_for,
    normalize_ownership,
)
from mls.services.unified_listings import filter_precon_queryset, non_mls_facets
from mls.views_studio import save_precon

DETACHED = {
    "name": "36' Detached Homes",
    "home_type": "Detached",
    "starting_price": "1,499,990",
    "bedrooms_min": "4",
    "bedrooms_max": "5",
    "bathrooms_min": "3.5",
    "bathrooms_max": "4",
    "area_min": "2,450",
    "area_max": "3,100",
    "closing": "Spring 2028",
    "ownership": "Freehold",
    "incentives": ["Free upgrades", "  "],
    "key_features": ["9' ceilings"],
    "floor_plan": "36' Detached Homes Floor Plans",
}
TOWNS = {
    "name": "Freehold Townhomes",
    "starting_price": "$949,990",
    "bedrooms": "3",
    "bathrooms": "2.5",
    "area": "1,650",
    "closing": "Fall 2027",
    "ownership": "Common Element Condominium",
}


class HomeCollectionsValidationTests(SimpleTestCase):
    databases = []

    def test_cleans_and_drops_empty_values(self):
        rows = json.loads(clean_home_collections(json.dumps([DETACHED, {**TOWNS, "notes": ""}])))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["incentives"], ["Free upgrades"])
        self.assertEqual(rows[0]["floor_plan"], "36' Detached Homes Floor Plans")
        self.assertNotIn("notes", rows[1])
        self.assertNotIn("incentives", rows[1])

    def test_numbers_are_accepted_as_numbers_or_text(self):
        rows = json.loads(clean_home_collections(json.dumps([{"name": "A", "bedrooms_min": 3}])))
        self.assertEqual(rows[0]["bedrooms_min"], "3")

    def test_rejections(self):
        cases = [
            ("not json", "could not be read"),
            (json.dumps({"name": "A"}), "must be a list"),
            (json.dumps([{"name": ""}]), "add a name"),
            (json.dumps([{"name": "A"}, {"name": "a"}]), "listed twice"),
            (json.dumps([{"name": "A", "starting_price": "call us"}]), "enter a number"),
            (json.dumps([{"name": "A", "incentives": "one"}]), "must be a list"),
            (json.dumps([{"name": "A", "notes": "x" * 601}]), "600 characters"),
            (json.dumps([{"name": f"T{i}"} for i in range(MAX_HOME_TYPES + 1)]), "at most"),
        ]
        for raw, message in cases:
            with self.subTest(message=message), self.assertRaisesMessage(FormMetaError, message):
                clean_home_collections(raw)

    def test_empty_list_clears_the_key(self):
        self.assertEqual(clean_home_collections("[]"), "")


class DepositPlansValidationTests(SimpleTestCase):
    databases = []

    def test_plans_keep_timing_and_accept_legacy_percent(self):
        raw = json.dumps([
            {
                "title": "Detached",
                "installments": [
                    {"milestone": "On signing", "amount": "10,000"},
                    {"milestone": "Balance to 5%", "timing": "30 days", "percent": "5"},
                    {},
                ],
            },
            {"title": "", "installments": []},
        ])
        plans = json.loads(clean_deposit_plans(raw))
        self.assertEqual(len(plans), 1)
        self.assertEqual(
            plans[0]["installments"],
            [
                {"milestone": "On signing", "amount": "10,000"},
                {"milestone": "Balance to 5%", "timing": "30 days", "percentage": "5"},
            ],
        )

    def test_untitled_plan_gets_a_title(self):
        plans = json.loads(clean_deposit_plans(json.dumps([{"installments": [{"percentage": "5"}]}])))
        self.assertEqual(plans[0]["title"], "Deposit structure 1")

    def test_bad_amount_is_rejected(self):
        with self.assertRaises(FormMetaError) as caught:
            clean_deposit_plans(json.dumps([{"title": "A", "installments": [{"amount": "lots"}]}]))
        self.assertEqual(caught.exception.key, DEPOSIT_PLANS_KEY)


class DocumentsValidationTests(SimpleTestCase):
    """Section 09: labelled files, a URL or an upload, optionally per home type."""

    def test_cleans_documents(self):
        raw = json.dumps([
            {"group": "finishes", "label": "  Site plan ", "url": "https://x.test/site.pdf", "home_type": ""},
            {"label": "No file yet", "url": ""},
            {"url": "https://x.test/files/Brochure.pdf?v=2"},
        ])
        self.assertEqual(json.loads(clean_documents(raw)), [
            {"group": "finishes", "label": "Site plan", "url": "https://x.test/site.pdf"},
            {"group": "plans", "label": "Brochure.pdf", "url": "https://x.test/files/Brochure.pdf?v=2"},
        ])

    def test_rejections(self):
        for bad in ([{"url": "javascript:alert(1)"}], [{"url": "https://x.test/a.pdf", "group": "other"}], {"a": 1}):
            with self.subTest(bad=bad), self.assertRaises(FormMetaError):
                clean_documents(json.dumps(bad))
        self.assertEqual(clean_documents("[]"), "")


class FormMetaTests(SimpleTestCase):
    databases = []

    def test_other_keys_pass_through_and_empty_json_clears(self):
        meta = clean_form_meta({"city": "Vaughan", HOME_COLLECTIONS_KEY: "[]", DEPOSIT_PLANS_KEY: ""})
        self.assertEqual(meta["city"], "Vaughan")
        self.assertIsNone(meta[HOME_COLLECTIONS_KEY])
        self.assertEqual(meta[DEPOSIT_PLANS_KEY], "")

    def test_serializer_reports_error_on_the_meta_key(self):
        serializer = StudioPreconWriteSerializer(
            data={"title": "Project", "meta": {HOME_COLLECTIONS_KEY: json.dumps([{"name": ""}])}}
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn(HOME_COLLECTIONS_KEY, serializer.errors)


class VocabularyTests(SimpleTestCase):
    databases = []

    def test_ownership_normalisation(self):
        self.assertEqual(normalize_ownership("Freehold"), "Freehold")
        self.assertEqual(normalize_ownership("Condo / Strata"), "Condominium")
        self.assertEqual(normalize_ownership("Common Element Condominium"), "POTL")
        self.assertEqual(normalize_ownership("POTL"), "POTL")
        self.assertEqual(normalize_ownership("Leasehold"), "Leasehold")
        self.assertEqual(normalize_ownership("TBD"), "")

    def test_townhome_keys(self):
        self.assertEqual(home_type_keys_for("Freehold Townhomes"), {"townhouse", "freehold_townhouse"})
        self.assertEqual(home_type_keys_for("Stacked Towns"), {"townhouse", "stacked_townhouse"})
        self.assertEqual(home_type_keys_for("Townhomes", "Condominium"), {"townhouse", "condo_townhouse"})
        self.assertEqual(home_type_keys_for("Townhomes", "Freehold"), {"townhouse", "freehold_townhouse"})
        self.assertEqual(home_type_keys_for("Condo Apartments"), {"condo"})

    def test_seven_sales_stages(self):
        keys = [key for key, _ in PreComProperty.SALES_STAGE_CHOICES]
        self.assertEqual(
            keys,
            ["coming_soon", "registering_now", "vip_release", "now_selling",
             "under_construction", "move_in_ready", "sold_out"],
        )
        self.assertEqual(dict(PreComProperty.SALES_STAGE_CHOICES)["vip_release"], "VIP Launch")


class DeriveFromHomeTypesTests(SimpleTestCase):
    databases = []

    def test_project_values_span_the_types(self):
        out = derive_from_home_types([DETACHED, TOWNS])
        self.assertEqual(out["price"], Decimal("949990"))
        self.assertEqual((out["bedrooms"], out["bedrooms_max"]), (3, 5))
        self.assertEqual((out["bathrooms"], out["bathrooms_max"]), (Decimal("2.5"), Decimal("4.0")))
        self.assertEqual((out["area"], out["area_max"]), (Decimal("1650.00"), Decimal("3100.00")))
        self.assertEqual((out["occupancy_year"], out["occupancy_year_max"]), (2027, 2028))
        self.assertEqual(out["ownership"], "Freehold, POTL")

    def test_no_values_returns_only_labels(self):
        derived = derive_from_home_types([{"name": "Coming soon"}])
        self.assertEqual(derived["labels"], [("Coming soon", "")])
        self.assertEqual(
            set(derived), {"labels", "basements", "texts", "has_parking", "has_locker"}
        )
        self.assertFalse(derived["has_parking"] or derived["has_locker"])


def _project(wp_id, title, meta, **fields):
    content = Content.objects.create(
        wp_id=wp_id,
        content_type=Content.PROPERTY,
        title=title,
        slug=title.lower().replace(" ", "-"),
        status=Content.PUBLISH,
        published_at=timezone.now(),
    )
    for key, value in meta.items():
        ContentMeta.objects.create(content=content, key=key, value=value)
    fields.setdefault("sales_stage", PreComProperty.SALES_STAGE_NOW_SELLING)
    precon, _ = PreComProperty.objects.update_or_create(content=content, defaults=fields)
    precon.refresh_from_db()
    return precon


class IndexFromHomeTypesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.mixed = _project(
            920001,
            "Mixed Community",
            {"city": "Vaughan", HOME_COLLECTIONS_KEY: json.dumps([DETACHED, TOWNS])},
            price=Decimal("2000000"),
        )
        cls.condo = _project(
            920002,
            "Tower One",
            {"city": "Toronto", "property_types": "Condo Apartments", "occupancy_year": "2026",
             "ownership_type": "Condo"},
            price=Decimal("650000"),
            sales_stage=PreComProperty.SALES_STAGE_MOVE_IN_READY,
        )

    def ids(self, params):
        return set(filter_precon_queryset(params).values_list("pk", flat=True))

    def test_columns_come_from_home_types(self):
        self.assertEqual(self.mixed.price, Decimal("949990"))
        self.assertEqual(self.mixed.occupancy_year, 2027)
        self.assertEqual(self.mixed.occupancy_year_max, 2028)
        self.assertEqual(self.mixed.bedrooms, 3)
        self.assertIn(",detached,", self.mixed.home_types)
        self.assertIn(",freehold_townhouse,", self.mixed.home_types)
        self.assertIn("POTL", self.mixed.ownership_type)

    def test_closing_range_from_the_form_fields(self):
        ranged = _project(920003, "Closing Range", {"closing_min": "2027", "closing_max": "2029"})
        self.assertEqual((ranged.occupancy_year, ranged.occupancy_year_max), (2027, 2029))
        one_field = _project(920004, "One Field", {"occupancy_year": "2027–2028"})
        self.assertEqual((one_field.occupancy_year, one_field.occupancy_year_max), (2027, 2028))

    def test_closing_year_matches_by_overlap(self):
        # Closings 2027–2028 overlap a 2028+ search and a ≤2027 search.
        self.assertEqual(self.ids({"occupancy_year_min": "2028"}), {self.mixed.pk})
        self.assertEqual(self.ids({"occupancy_year_max": "2027"}), {self.mixed.pk, self.condo.pk})
        self.assertEqual(self.ids({"occupancy_year_min": "2029"}), set())

    def test_new_filters(self):
        self.assertEqual(self.ids({"home_type": "freehold_townhouse"}), {self.mixed.pk})
        self.assertEqual(self.ids({"home_type": "townhouse"}), {self.mixed.pk})
        self.assertEqual(self.ids({"common_interest": "POTL"}), {self.mixed.pk})
        self.assertEqual(self.ids({"common_interest": "Condominium"}), {self.condo.pk})
        self.assertEqual(self.ids({"sales_stage": "move_in_ready"}), {self.condo.pk})
        self.assertEqual(self.ids({"price_max": "1000000"}), {self.mixed.pk, self.condo.pk})

    def test_facets_use_the_form_vocabulary(self):
        body = non_mls_facets(inventory_kind="precon")
        self.assertEqual(body["property_types"]["freehold_townhouse"], 1)
        self.assertEqual(body["property_types"]["stacked_townhouse"], 0)
        owned = {row["value"]: row["count"] for row in body["ownership_types"]}
        self.assertEqual(owned.get("POTL"), 1)
        self.assertEqual(owned.get("Condominium"), 1)


class PreconMapPinTests(TestCase):
    """Projects saved without a pin get one from the address (map search needs it)."""

    @override_settings(PRECON_AUTO_GEOCODE=True)
    def test_missing_pin_is_filled_from_the_address(self):
        from unittest import mock

        from mls.services.precon_geocode import ensure_precon_coordinates

        project = save_precon(None, {"title": "Terra", "address": "Mapleview Dr, Barrie, ON"})
        with mock.patch("mls.services.precon_geocode.geocode_address", return_value=(44.35, -79.66)) as lookup:
            self.assertTrue(ensure_precon_coordinates(project))
            self.assertFalse(ensure_precon_coordinates(project))  # already placed: no second lookup
        self.assertEqual(lookup.call_count, 1)
        project.refresh_from_db()
        self.assertEqual((float(project.latitude), float(project.longitude)), (44.35, -79.66))

    @override_settings(PRECON_AUTO_GEOCODE=True)
    def test_wrong_or_failed_lookups_leave_no_pin(self):
        from unittest import mock

        from mls.services.precon_geocode import ensure_precon_coordinates

        project = save_precon(None, {"title": "Somewhere", "address": "1 Main St"})
        for result in [(51.5, -0.12), (None, None)]:
            with mock.patch("mls.services.precon_geocode.geocode_address", return_value=result):
                self.assertFalse(ensure_precon_coordinates(project))
        with mock.patch("mls.services.precon_geocode.geocode_address", side_effect=RuntimeError("down")):
            self.assertFalse(ensure_precon_coordinates(project))
        project.refresh_from_db()
        self.assertIsNone(project.latitude)
