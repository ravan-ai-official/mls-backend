from unittest import mock

from django.test import TestCase

from mls.models import Property
from mls.services.board_status import apply_board_statuses, sync_board_statuses
from mls.services.listing_refresh import map_ampre_row


def _row(key, listing_id=None, status="Active", mls_status=None):
    return Property.objects.create(
        listing_key=key, listing_id=listing_id, standard_status=status, mls_status=mls_status
    )


class BoardStatusTests(TestCase):
    def test_ddf_and_ampre_rows_get_the_board_status_by_mls_number(self):
        ddf = _row("30467851", listing_id="W14138698")
        ampre = _row("N1234567", listing_id="N1234567", status="Active Under Contract")
        other = _row("99999999", listing_id="X0000001")
        result = apply_board_statuses({"W14138698": "Price Change", "N1234567": "Sold Conditional"})
        self.assertEqual(result["updated"], 2)
        ddf.refresh_from_db(); ampre.refresh_from_db(); other.refresh_from_db()
        self.assertEqual(ddf.mls_status, "Price Change")
        self.assertEqual(ampre.mls_status, "Sold Conditional")
        self.assertIsNone(other.mls_status)

    def test_off_market_rows_are_left_alone(self):
        sold = _row("30000001", listing_id="W1000001", status="Closed")
        apply_board_statuses({"W1000001": "New"})
        sold.refresh_from_db()
        self.assertIsNone(sold.mls_status)

    def test_full_pass_clears_listings_the_board_dropped(self):
        gone = _row("30000002", listing_id="W1000002", mls_status="New")
        kept = _row("30000003", listing_id="W1000003", mls_status="New")
        result = apply_board_statuses({"W1000003": "New"}, clear_missing=True)
        gone.refresh_from_db(); kept.refresh_from_db()
        self.assertIsNone(gone.mls_status)
        self.assertEqual(kept.mls_status, "New")
        self.assertEqual(result, {"fetched": 1, "updated": 0, "cleared": 1})

    def test_incremental_pass_keeps_values_it_did_not_see(self):
        row = _row("30000004", listing_id="W1000004", mls_status="Extension")
        with mock.patch("mls.services.board_status.fetch_board_listings", return_value={}):
            sync_board_statuses(full=False)
        row.refresh_from_db()
        self.assertEqual(row.mls_status, "Extension")

    def test_ampre_mapper_keeps_mls_status(self):
        mapped = map_ampre_row({"ListingKey": "W1", "StandardStatus": "Active", "MlsStatus": "Price Change"})
        self.assertEqual(mapped["mls_status"], "Price Change")
