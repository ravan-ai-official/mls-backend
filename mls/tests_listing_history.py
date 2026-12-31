from django.test import SimpleTestCase, TestCase

from mls.services.listing_history import coalesce_snapshots, event_label


class ListingHistoryCoalesceTests(SimpleTestCase):
    def test_event_labels(self):
        self.assertEqual(event_label("Active"), "For Sale")
        self.assertEqual(event_label("Closed"), "Sold")
        self.assertEqual(event_label("Expired"), "Expired")

    def test_collapses_identical_mt_noise(self):
        snaps = [
            {
                "list_price": 999999,
                "standard_status": "Active",
                "source_modification_timestamp": "2026-11-19T10:00:00Z",
            },
            {
                "list_price": 999999,
                "standard_status": "Active",
                "source_modification_timestamp": "2026-11-19T12:00:00Z",
            },
            {
                "list_price": 999999,
                "standard_status": "Active",
                "source_modification_timestamp": "2026-11-19T18:00:00Z",
            },
        ]
        rows = coalesce_snapshots(snaps, listing_id="X14145328", listing_key="abc")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event"], "For Sale")
        self.assertEqual(rows[0]["price"], 999999.0)
        self.assertEqual(rows[0]["listing_id"], "X14145328")
        self.assertIsNone(rows[0]["date_end"])
        self.assertEqual(rows[0]["date_start"], "2026-11-19T10:00:00Z")

    def test_price_change_starts_new_period(self):
        snaps = [
            {
                "list_price": 999999,
                "standard_status": "Active",
                "source_modification_timestamp": "2026-11-01T00:00:00Z",
            },
            {
                "list_price": 949999,
                "standard_status": "Active",
                "source_modification_timestamp": "2026-11-15T00:00:00Z",
            },
        ]
        rows = coalesce_snapshots(snaps, listing_id="X1")
        self.assertEqual(len(rows), 2)
        # Newest first
        self.assertEqual(rows[0]["price"], 949999.0)
        self.assertEqual(rows[0]["date_start"], "2026-11-15T00:00:00Z")
        self.assertIsNone(rows[0]["date_end"])
        self.assertEqual(rows[1]["price"], 999999.0)
        self.assertEqual(rows[1]["date_end"], "2026-11-15T00:00:00Z")


class BoardStatusAndPriceChangeTests(SimpleTestCase):
    def open_row(self, **over):
        row = {
            "date_start": "2026-03-19T10:00:00+00:00",
            "date_end": None,
            "price": 749000.0,
            "event": "For Sale",
            "standard_status": "Active",
            "listing_id": "W12901740",
            "listing_key": "W12901740",
        }
        row.update(over)
        return row

    def test_board_price_change_splits_the_open_period(self):
        from mls.services.listing_history import add_board_price_change

        rows = [self.open_row()]
        add_board_price_change(
            rows,
            {"list_price": 749000, "previous_list_price": 799000, "price_change_timestamp": "2026-11-02T15:00:00+00:00"},
        )
        self.assertEqual([r["price"] for r in rows], [749000.0, 799000.0])
        self.assertEqual(str(rows[0]["date_start"])[:10], "2026-11-02")
        self.assertEqual(str(rows[1]["date_end"])[:10], "2026-11-02")
        self.assertEqual(rows[1]["date_start"], "2026-03-19T10:00:00+00:00")

    def test_no_split_when_already_recorded_or_unchanged(self):
        from mls.services.listing_history import add_board_price_change

        board = {"list_price": 749000, "previous_list_price": 799000, "price_change_timestamp": "2026-11-02T15:00:00+00:00"}
        rows = [self.open_row(date_start="2026-11-02T15:00:00+00:00"), self.open_row(price=799000.0, date_end="2026-11-02")]
        add_board_price_change(rows, board)
        self.assertEqual(len(rows), 2)
        rows = [self.open_row()]
        add_board_price_change(rows, {**board, "previous_list_price": 749000})
        self.assertEqual(len(rows), 1)


class SourceEventTests(SimpleTestCase):
    """The event is the feed's own wording, never ours."""

    def word(self, event, status, mls="", listing_id="W1", live=None):
        from mls.services.listing_history import source_event

        return source_event(
            {"event": event, "standard_status": status, "_mls": mls, "listing_id": listing_id}, live
        )

    def test_board_status_is_shown_as_sent(self):
        self.assertEqual(self.word("For Sale", "Active", "Price Change"), "Price Change")
        self.assertEqual(self.word("For Sale", "Active", "Sold Conditional Escape"), "Sold Conditional Escape")
        self.assertEqual(self.word("Withdrawn", "Withdrawn", "Suspended"), "Suspended")
        self.assertEqual(self.word("Terminated", "Cancelled", "Terminated"), "Terminated")
        self.assertEqual(self.word("Leased", "Closed", "Leased"), "Leased")

    def test_standard_status_when_there_is_no_board_status(self):
        self.assertEqual(self.word("For Sale", "Active", listing_id="40880046"), "Active")
        self.assertEqual(self.word("For Lease", "Active"), "Active")

    def test_a_missing_board_status_is_the_word_the_board_uses(self):
        self.assertEqual(self.word("Withdrawn", "Withdrawn"), "Suspended")
        self.assertEqual(self.word("Terminated", "Cancelled"), "Terminated")
        self.assertEqual(self.word("Expired", "Expired"), "Expired")
        self.assertEqual(self.word("Sold", "Closed"), "Sold")

    def test_a_stale_board_status_gives_way_to_the_feeds_current_row(self):
        live = {"standard_status": "Active", "mls_status": "Extension"}
        self.assertEqual(self.word("For Sale", "Active", "Expired", live=live), "Extension")
        self.assertEqual(self.word("For Sale", "Active", "not"), "Active")
        self.assertEqual(self.word("Sold", "Closed", "New"), "Sold")
        # A live row in another state says nothing about this one.
        self.assertEqual(self.word("Sold", "Closed", "New", live=live), "Sold")

    def test_no_event_when_the_listing_just_left_the_feed(self):
        self.assertIsNone(self.word("Expired", "Expired", listing_id="40880046"))
        self.assertIsNone(self.word("Terminated", "Expired", listing_id="40880046"))
        self.assertIsNone(self.word("Expired", "Expired", "New"))


class EarlierPeriodTests(TestCase):
    def test_the_feeds_current_word_is_not_put_on_earlier_periods(self):
        from datetime import datetime, timezone as tz
        from unittest.mock import patch

        from mls.models import Property, PropertySnapshot
        from mls.services.listing_history import build_listing_history

        Property.objects.create(
            listing_key="X14277182", listing_id="X14277182", standard_status="Active", mls_status=None,
            list_price=200000, category_type=Property.DDF,
        )
        for day, price in ((1, 250000), (9, 200000)):
            PropertySnapshot.objects.create(
                listing_key="X14277182", list_price=price, standard_status="Active",
                event_at=datetime(2026, 12, day, tzinfo=tz.utc),
            )
        live = [{"listing_key": "X14277182", "standard_status": "Active", "mls_status": "Price Change"}]
        with patch("mls.services.listing_history.ampre_address_rows", return_value=live), patch(
            "mls.services.listing_history.address_history", return_value=[]
        ):
            rows = build_listing_history("X14277182")["history"]
        self.assertEqual([r["event"] for r in rows], ["Price Change", "Active"])


class FutureDateTests(SimpleTestCase):
    def test_a_change_dated_noon_today_is_kept_and_later_days_are_not(self):
        from datetime import datetime, timezone as tz
        from unittest.mock import patch

        from mls.services.listing_history import no_future_dates

        now = datetime(2026, 12, 31, 13, tzinfo=tz.utc)  # 8 AM in Toronto
        rows = [
            {"date_start": datetime(2026, 12, 31, 17, tzinfo=tz.utc), "date_end": None},
            {"date_start": None, "date_end": datetime(2027, 1, 7, 17, tzinfo=tz.utc)},
        ]
        with patch("django.utils.timezone.now", return_value=now):
            no_future_dates(rows)
        self.assertEqual(rows[0]["date_start"], now)
        self.assertIsNone(rows[1]["date_end"])
