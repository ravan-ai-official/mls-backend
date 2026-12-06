"""Property filter: has_livestream / livestream open houses."""

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from mls.models import OpenHouse, Property

FILTER_URL = "/api/mls/properties/filter/"


class LivestreamOpenHouseFilterTests(TestCase):
    def setUp(self):
        today = timezone.localdate()
        self.today = today

        self.sale_live = self._listing("sale-live", list_price=Decimal("800000"))
        OpenHouse.objects.create(
            property=self.sale_live,
            open_house_key="sale-live-oh",
            date=today + timedelta(days=1),
            livestream_url="https://live.example/sale",
        )

        self.sale_oh_only = self._listing("sale-oh", list_price=Decimal("750000"))
        OpenHouse.objects.create(
            property=self.sale_oh_only,
            open_house_key="sale-oh-only",
            date=today + timedelta(days=2),
            livestream_url="",
        )

        self.sale_past_live = self._listing("sale-past", list_price=Decimal("700000"))
        OpenHouse.objects.create(
            property=self.sale_past_live,
            open_house_key="sale-past-live",
            date=today - timedelta(days=3),
            livestream_url="https://live.example/past",
        )

        self.sale_blank_live = self._listing("sale-blank", list_price=Decimal("720000"))
        OpenHouse.objects.create(
            property=self.sale_blank_live,
            open_house_key="sale-blank-live",
            date=today + timedelta(days=1),
            livestream_url="   ",
        )

        self.rent_live = self._listing(
            "rent-live",
            list_price=None,
            lease_amount=Decimal("2800"),
        )
        OpenHouse.objects.create(
            property=self.rent_live,
            open_house_key="rent-live-oh",
            date=today + timedelta(days=1),
            livestream_url="https://live.example/rent",
        )

        self.sale_none = self._listing("sale-none", list_price=Decimal("650000"))

    def _listing(self, key, **extra):
        defaults = {
            "listing_key": key,
            "listing_id": key.upper(),
            "city": "Toronto",
            "state_or_province": "ON",
            "standard_status": "Active",
            "category_type": Property.DDF,
            "list_price": Decimal("500000"),
            "modification_timestamp": timezone.now(),
            "original_entry_timestamp": timezone.now(),
        }
        defaults.update(extra)
        return Property.objects.create(**defaults)

    def _keys(self, **params):
        response = self.client.get(FILTER_URL, {"limit": 50, "allow_fallback": "false", **params})
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        return body["count"], [row["listing_key"] for row in body["results"]]

    def test_has_livestream_sale_only_upcoming_with_url(self):
        count, keys = self._keys(transaction_type="sale", has_livestream="1")
        self.assertEqual(count, 1)
        self.assertEqual(keys, ["sale-live"])

    def test_has_livestream_accepts_true(self):
        count, keys = self._keys(transaction_type="sale", has_livestream="true")
        self.assertEqual(count, 1)
        self.assertEqual(keys, ["sale-live"])

    def test_livestream_alias(self):
        count, keys = self._keys(transaction_type="sale", livestream="1")
        self.assertEqual(count, 1)
        self.assertEqual(keys, ["sale-live"])

    def test_events_param_livestream(self):
        count, keys = self._keys(transaction_type="sale", events="livestream")
        self.assertEqual(count, 1)
        self.assertEqual(keys, ["sale-live"])

    def test_events_param_open_house(self):
        count, keys = self._keys(transaction_type="sale", events="open_house")
        self.assertGreaterEqual(count, 2)
        self.assertIn("sale-live", keys)
        self.assertIn("sale-oh", keys)

    def test_has_livestream_rent(self):
        count, keys = self._keys(transaction_type="rent", has_livestream="1")
        self.assertEqual(count, 1)
        self.assertEqual(keys, ["rent-live"])

    def test_excludes_past_and_empty_url(self):
        _, keys = self._keys(transaction_type="sale", has_livestream="1")
        self.assertNotIn("sale-past", keys)
        self.assertNotIn("sale-blank", keys)
        self.assertNotIn("sale-oh", keys)
        self.assertNotIn("sale-none", keys)

    def test_has_open_house_still_includes_non_livestream(self):
        count, keys = self._keys(transaction_type="sale", has_open_house="1")
        self.assertGreaterEqual(count, 2)
        self.assertIn("sale-live", keys)
        self.assertIn("sale-oh", keys)
        self.assertNotIn("sale-past", keys)

    def test_both_params_prefer_livestream_only(self):
        count, keys = self._keys(
            transaction_type="sale",
            has_open_house="1",
            has_livestream="1",
        )
        self.assertEqual(count, 1)
        self.assertEqual(keys, ["sale-live"])

    def test_composes_with_price_filter(self):
        count, keys = self._keys(
            transaction_type="sale",
            has_livestream="1",
            price_min="790000",
        )
        self.assertEqual(count, 1)
        self.assertEqual(keys, ["sale-live"])

        count, keys = self._keys(
            transaction_type="sale",
            has_livestream="1",
            price_max="100000",
        )
        self.assertEqual(count, 0)
        self.assertEqual(keys, [])

    def test_list_payload_exposes_has_livestream_and_url(self):
        response = self.client.get(
            FILTER_URL,
            {
                "limit": 50,
                "allow_fallback": "false",
                "transaction_type": "sale",
                "has_livestream": "1",
            },
        )
        self.assertEqual(response.status_code, 200)
        row = response.json()["results"][0]
        self.assertTrue(row["has_livestream"])
        self.assertEqual(
            row["next_open_house"]["livestream_url"],
            "https://live.example/sale",
        )
