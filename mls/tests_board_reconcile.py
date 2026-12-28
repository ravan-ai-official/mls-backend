"""Client complaint 183: leases missing from the site or shown as For Sale."""
from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase

from mls.models import Property, PropertySnapshot
from mls.services import board_status
from mls.services.board_status import _board_listing, reconcile_with_board, sync_board_statuses
from mls.services.listing_classify import classify_property, classify_transaction


def feed_row(key, *, txn="For Lease", price=2900, **extra):
    return {
        "ListingKey": key, "StandardStatus": "Active", "MlsStatus": "New", "TransactionType": txn,
        "ListPrice": price, "PropertySubType": "Detached", "City": "Brampton",
        "InternetEntireListingDisplayYN": True, "ModificationTimestamp": "2026-12-19T20:24:09Z", **extra,
    }


def board(*rows):
    return {row["ListingKey"]: _board_listing(row) for row in rows}


class BoardTypeWinsTests(SimpleTestCase):
    def test_board_type_beats_every_amount(self):
        self.assertEqual(classify_transaction(list_price=1, total_actual_rent=1, board="rent"), "rent")
        self.assertEqual(classify_transaction(list_price=15000, board="rent"), "rent")
        self.assertEqual(classify_transaction(list_price=8000, board="sale"), "sale")
        self.assertEqual(classify_transaction(list_price=1, lease_amount=1, board="sale"), "sale")


class ReconcileTests(TestCase):
    def setUp(self):
        cache.clear()

    def run_with(self, *rows, **kwargs):
        by_key = {row["ListingKey"]: row for row in rows}

        def fetch(expr, *_args, **_kw):
            return [row for key, row in by_key.items() if f"'{key}'" in expr]

        with mock.patch("mls.services.ampre_client.fetch_property_page", side_effect=fetch), mock.patch(
            "mls.management.commands.sync_ampre_closed.refresh_property_media_from_ampre", return_value=0
        ):
            return reconcile_with_board(board(*rows), **kwargs)

    def test_one_dollar_lease_shown_as_sale_is_corrected(self):
        """W14117710: a $4,000 lease relisted at $1."""
        prop = Property.objects.create(
            listing_key="30444955", listing_id="W14117710", standard_status="Active",
            list_price=1, total_actual_rent=1, txn_type="sale", property_sub_type="Single Family",
        )
        PropertySnapshot.objects.create(listing_key="30444955", list_price=1, standard_status="Active", txn_type="sale")
        result = self.run_with(feed_row("W14117710", price=1))
        prop.refresh_from_db()
        self.assertEqual((prop.txn_type, prop.board_txn_type), ("rent", "rent"))
        self.assertEqual(result["mislabelled"], 1)
        self.assertFalse(PropertySnapshot.objects.filter(txn_type="sale").exists())
        # The next DDF write reclassifies the row: the answer must stick.
        classify_property(prop)
        self.assertEqual(prop.txn_type, "rent")

    def test_missing_lease_is_imported(self):
        """W14267872: on TRREB, not in DDF."""
        result = self.run_with(feed_row("W14267872"))
        prop = Property.objects.get(listing_id="W14267872")
        self.assertEqual((prop.txn_type, prop.lease_amount), ("rent", Decimal("2900")))
        self.assertEqual((result["missing"], result["created"]), (1, 1))
        self.assertEqual(self.run_with(feed_row("W14267872"))["missing"], 0)

    def test_not_imported(self):
        self.run_with(
            feed_row("W1000001", InternetEntireListingDisplayYN=False),
            feed_row("W1000002", PropertySubType="Industrial"),
            feed_row("W1000003", StandardStatus="Active Under Contract"),
        )
        self.assertEqual(Property.objects.count(), 0)

    def test_changed_rent_is_followed(self):
        self.run_with(feed_row("W1000004", price=2900))
        self.run_with(feed_row("W1000004", price=2700, ModificationTimestamp="2026-12-20T20:24:09Z"))
        prop = Property.objects.get(listing_id="W1000004")
        self.assertEqual((prop.list_price, prop.lease_amount), (Decimal("2700"), Decimal("2700")))

    def test_wrongly_expired_listing_comes_back(self):
        Property.objects.create(
            listing_key="W1000005", listing_id="W1000005", standard_status="Expired",
            status_change_timestamp="2026-12-25T00:00:00Z", list_price=2900,
        )
        self.run_with(feed_row("W1000005"))
        self.assertEqual(Property.objects.get(listing_id="W1000005").standard_status, "Active")

    def test_manual_and_merged_rows_are_left_alone(self):
        Property.objects.create(listing_key="1", listing_id="W1000006", standard_status="Active", is_manual=True, txn_type="sale")
        Property.objects.create(listing_key="2", listing_id="W1000007", standard_status="Duplicate", txn_type="sale")
        result = self.run_with(feed_row("W1000006"), feed_row("W1000007"))
        self.assertEqual((result["corrected"], result["missing"], result["outdated"]), (0, 0, 0))

    def test_dry_run_writes_nothing(self):
        result = self.run_with(feed_row("W1000008"), dry_run=True)
        self.assertEqual((result["missing"], Property.objects.count()), (1, 0))

    def test_scheduled_sync_runs_the_reconcile(self):
        with mock.patch.object(board_status, "fetch_board_listings", return_value=board(feed_row("W1000009"))), mock.patch.object(
            board_status, "_fetch_and_save", return_value=(1, 1, 0)
        ) as save:
            sync_board_statuses(full=False)
        save.assert_called_once_with(["W1000009"])


class MlsNumberSearchTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_search_finds_a_listing_that_arrived_after_a_zero_count(self):
        url = "/api/mls/properties/filter/"
        for txn in ("all", "rent"):
            params = {"transaction_type": txn, "search": "W14267872", "limit": 3}
            with mock.patch("mls.services.listing_refresh.import_listings_from_ampre", return_value=[]):
                self.assertEqual(self.client.get(url, params).json()["count"], 0)
        Property.objects.create(
            listing_key="W14267872", listing_id="W14267872", standard_status="Active",
            list_price=2900, lease_amount=2900, txn_type="rent", home_type="detached",
        )
        self.assertEqual(self.client.get(url, {"transaction_type": "all", "search": "W14267872", "limit": 3}).json()["count"], 1)

    def test_unknown_mls_number_is_fetched_from_the_board(self):
        with mock.patch("mls.services.listing_refresh.import_listings_from_ampre") as fetch:
            self.client.get("/api/mls/properties/filter/", {"transaction_type": "rent", "search": "w14267872"})
            self.client.get("/api/mls/properties/filter/", {"transaction_type": "sale", "search": "W14267872"})
            self.client.get("/api/mls/properties/filter/", {"transaction_type": "sale", "search": "Brampton"})
        fetch.assert_called_once_with(["W14267872"])
