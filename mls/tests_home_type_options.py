from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from mls.models import Property


class HomeTypeMultiSelectTests(TestCase):
    def _make(self, key: str, **extra):
        defaults = {
            "listing_key": key,
            "listing_id": key.upper(),
            "city": "Toronto",
            "state_or_province": "ON",
            "standard_status": "Active",
            "list_price": Decimal("800000"),
            "modification_timestamp": timezone.now(),
            "original_entry_timestamp": timezone.now(),
        }
        defaults.update(extra)
        return Property.objects.create(**defaults)

    def setUp(self):
        self._make(
            "detached-sale",
            structure_type="House",
            property_attached_yn=False,
            parking_total=2,
            above_grade_finished_area=3600,
        )
        self._make(
            "condo-sale",
            structure_type="Apartment",
            parking_total=1,
            above_grade_finished_area=900,
        )
        self._make(
            "town-sale",
            structure_type="Row / Townhouse",
            parking_total=1,
            above_grade_finished_area=1600,
        )

    def test_filter_supports_repeatable_home_type(self):
        res = self.client.get(
            "/api/mls/properties/filter/",
            {
                "transaction_type": "sale",
                "allow_fallback": "false",
                "limit": 30,
                "home_type": ["detached", "condo"],
            },
        )
        self.assertEqual(res.status_code, 200, res.content)
        keys = {row["listing_key"] for row in res.json()["results"]}
        self.assertIn("detached-sale", keys)
        self.assertIn("condo-sale", keys)
        self.assertNotIn("town-sale", keys)

