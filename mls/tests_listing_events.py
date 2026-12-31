"""Listing events (PropertySnapshot) recording, status precedence, the
Buy/Sell History builder and the backfill command.

The W14214052 case (2026-12): listed 2026-11-26 at $999,000, reported sold
2026-12-17 for $985,000, back on the market ("New") 2026-12-23. Our row kept
the sale price/date with status Active, and no event was ever recorded.
"""
import io
from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from mls.management.commands.sync_ampre_closed import Command as AmpreCommand
from mls.management.commands.sync_ddf_properties import Command as DdfCommand
from mls.models import Property, PropertySnapshot
from mls.services.listing_events import (
    EventBuffer,
    snapshot_sort_key,
    status_update_allowed,
    tracked_state,
)
from mls.services.listing_history import build_listing_history


def utc(*args):
    return datetime(*args, tzinfo=dt_timezone.utc)


def ddf_row(**over):
    row = {
        "ListingKey": "30000001",
        "ListingId": "30000001",
        "StandardStatus": "Active",
        "PropertySubType": "Single Family",
        "ListPrice": 800000,
        "UnparsedAddress": "1 TEST STREET",
        "City": "Ottawa",
        "ModificationTimestamp": "2026-11-01T15:00:00Z",
        "StatusChangeTimestamp": "2026-11-01T15:00:00Z",
        "OriginalEntryTimestamp": "2026-11-01T15:00:00Z",
    }
    row.update(over)
    return row


def ampre_row(**over):
    row = {
        "ListingKey": "W14214052",
        "ListingId": "W14214052",
        "StandardStatus": "Active",
        "MlsStatus": "New",
        "TransactionType": "For Sale",
        "ListPrice": 999000.0,
        "OriginalListPrice": 999000.0,
        "City": "Mississauga",
        "PropertySubType": "Detached",
        "UnparsedAddress": "10 Example Crescent, Mississauga, ON L5N 1A1",
        "ModificationTimestamp": "2026-11-26T19:24:02Z",
        "OriginalEntryTimestamp": "2026-11-26T19:24:02Z",
    }
    row.update(over)
    return row


def events(key):
    """A listing's events in the order they happened."""
    return sorted(PropertySnapshot.objects.filter(listing_key=key), key=snapshot_sort_key)


class RecordingTests(TestCase):
    def test_new_listing_records_its_listing_event(self):
        DdfCommand().process_batch([ddf_row()])
        snaps = events("30000001")
        self.assertEqual(len(snaps), 1)
        self.assertEqual(snaps[0].standard_status, "Active")
        self.assertEqual(snaps[0].list_price, Decimal("800000.00"))
        self.assertEqual(snaps[0].event_at, utc(2026, 11, 1, 15))
        self.assertEqual(snaps[0].source, "ddf")

    def test_price_change_is_recorded_with_old_and_new_price(self):
        DdfCommand().process_batch([ddf_row()])
        DdfCommand().process_batch([ddf_row(ListPrice=760000, ModificationTimestamp="2026-11-10T15:00:00Z")])
        snaps = events("30000001")
        self.assertEqual([s.list_price for s in snaps], [Decimal("800000.00"), Decimal("760000.00")])
        last = snaps[-1]
        self.assertEqual(last.previous_list_price, Decimal("800000.00"))
        self.assertIn("list_price", last.changed_fields)
        # The sync stamps the price change with the feed's modification time.
        self.assertEqual(last.event_at, utc(2026, 11, 10, 15))

    def test_a_new_rent_becomes_the_price_of_a_rental(self):
        def sync(rent, day):
            DdfCommand().process_batch([ddf_row(
                ListPrice=None, TotalActualRent=rent, LeaseAmountFrequency="Monthly",
                ModificationTimestamp=f"2026-11-{day}T15:00:00Z",
            )])
            return Property.objects.get(listing_key="30000001")

        prop = sync(1850, "01")
        Property.objects.filter(pk=prop.pk).update(list_price=1850)  # as the board fills it
        prop = sync(1799, "05")
        self.assertEqual((prop.list_price, prop.total_actual_rent, prop.previous_list_price), (1799, 1799, 1850))

        # A price that is not the monthly rent (per sq ft here) stays.
        Property.objects.filter(pk=prop.pk).update(list_price=20)
        prop = sync(1700, "09")
        self.assertEqual((prop.list_price, prop.total_actual_rent), (20, 1700))

    def test_status_change_uses_the_feed_status_timestamp(self):
        DdfCommand().process_batch([ddf_row()])
        DdfCommand().process_batch([
            ddf_row(
                StandardStatus="Active Under Contract",
                ModificationTimestamp="2026-11-12T15:00:00Z",
                StatusChangeTimestamp="2026-11-11T09:00:00Z",
            )
        ])
        last = events("30000001")[-1]
        self.assertEqual(last.standard_status, "Active Under Contract")
        self.assertEqual(last.previous_status, "Active")
        self.assertEqual(last.event_at, utc(2026, 11, 11, 9))

    def test_resync_of_the_same_data_writes_no_duplicates(self):
        DdfCommand().process_batch([ddf_row()])
        DdfCommand().process_batch([ddf_row(ListPrice=760000, ModificationTimestamp="2026-11-10T15:00:00Z")])
        before = PropertySnapshot.objects.count()
        # Same values again, even forced and with a new modification time.
        DdfCommand().process_batch([ddf_row(ListPrice=760000, ModificationTimestamp="2026-11-11T15:00:00Z")], force=True)
        DdfCommand().process_batch([ddf_row(ListPrice=760000, ModificationTimestamp="2026-11-11T15:00:00Z")], force=True)
        self.assertEqual(PropertySnapshot.objects.count(), before)

    def test_ampre_sold_merge_records_the_sale(self):
        AmpreCommand()._bulk_upsert_rows([ampre_row()], skip_media=True)
        AmpreCommand()._bulk_upsert_rows(
            [
                ampre_row(
                    StandardStatus="Closed",
                    MlsStatus="Sold",
                    ClosePrice=985000.0,
                    PurchaseContractDate="2026-12-17",
                    CloseDate="2027-02-01",
                    ModificationTimestamp="2026-12-18T14:00:00Z",
                )
            ],
            skip_media=True,
        )
        prop = Property.objects.get(listing_key="W14214052")
        self.assertEqual(prop.standard_status, "Closed")
        sold = events("W14214052")[-1]
        self.assertEqual(sold.standard_status, "Closed")
        self.assertEqual(sold.close_price, Decimal("985000.00"))
        self.assertEqual(sold.close_date, date(2026, 12, 17))
        self.assertEqual(sold.previous_status, "Active")
        # Dated by the sale (the firm deal), at noon Toronto.
        self.assertEqual(sold.event_at.date(), date(2026, 12, 17))
        self.assertEqual(sold.source, "ampre")

    def test_first_change_on_an_untracked_listing_adds_its_listing_event(self):
        prop = Property.objects.create(
            listing_key="W1000001", listing_id="W1000001", standard_status="Active",
            list_price=Decimal("500000"), original_list_price=Decimal("520000"),
            original_entry_timestamp=utc(2026, 10, 1, 12), modification_timestamp=utc(2026, 10, 1, 12),
        )
        before = tracked_state(prop)
        prop.standard_status = "Closed"
        prop.close_price = Decimal("495000")
        prop.close_date = date(2026, 11, 3)
        buffer = EventBuffer("ampre")
        buffer.add(prop, before)
        buffer.save()
        snaps = events("W1000001")
        self.assertEqual([s.standard_status for s in snaps][-1], "Closed")
        self.assertEqual(snaps[0].standard_status, "Active")
        self.assertEqual(snaps[0].event_at, utc(2026, 10, 1, 12))
        self.assertEqual(snaps[0].list_price, Decimal("520000.00"))

    def test_board_status_update_records_a_milestone(self):
        from mls.services.board_status import apply_board_statuses

        Property.objects.create(
            listing_key="W1000002", listing_id="W1000002", standard_status="Active",
            list_price=Decimal("700000"), mls_status="New",
        )
        PropertySnapshot.objects.create(listing_key="W1000002", standard_status="Active", list_price=Decimal("700000"))
        apply_board_statuses({"W1000002": "Sold Conditional"})
        last = events("W1000002")[-1]
        self.assertEqual(last.mls_status, "Sold Conditional")
        self.assertEqual(last.source, "board")


class PrecedenceTests(TestCase):
    def sold_trreb(self):
        return Property.objects.create(
            listing_key="30000009", listing_id="W2000009", standard_status="Closed",
            list_price=Decimal("900000"), close_price=Decimal("880000"), close_date=date(2026, 12, 1),
            status_change_timestamp=utc(2026, 12, 2, 12), modification_timestamp=utc(2026, 12, 2, 12),
            category_type=Property.DDF,
        )

    def test_old_ddf_active_does_not_reopen_a_sold_trreb_listing(self):
        self.sold_trreb()
        DdfCommand().process_batch([
            ddf_row(ListingKey="30000009", ListingId="W2000009", ListPrice=900000,
                    ModificationTimestamp="2026-11-20T10:00:00Z")
        ])
        prop = Property.objects.get(listing_key="30000009")
        self.assertEqual(prop.standard_status, "Closed")
        self.assertEqual(prop.close_price, Decimal("880000.00"))
        self.assertFalse(PropertySnapshot.objects.filter(listing_key="30000009", standard_status="Active").exists())

    def test_newer_ddf_active_still_does_not_reopen_trreb(self):
        # DDF only re-syndicates TRREB listings; AMPRE decides their status.
        self.sold_trreb()
        DdfCommand().process_batch([
            ddf_row(ListingKey="30000009", ListingId="W2000009", ListPrice=900000,
                    ModificationTimestamp="2026-12-05T10:00:00Z")
        ])
        self.assertEqual(Property.objects.get(listing_key="30000009").standard_status, "Closed")

    def test_rules(self):
        other_board = Property(listing_key="40000001", listing_id="40000001", standard_status="Expired",
                               status_change_timestamp=utc(2026, 12, 2))
        self.assertTrue(status_update_allowed(other_board, "Active", utc(2026, 11, 1), source="ddf"))
        cancelled = Property(listing_key="40000002", listing_id="40000002", standard_status="Cancelled",
                             status_change_timestamp=utc(2026, 12, 2))
        self.assertFalse(status_update_allowed(cancelled, "Active", utc(2026, 11, 1), source="ddf"))
        self.assertTrue(status_update_allowed(cancelled, "Active", utc(2026, 12, 3), source="ddf"))
        sold = Property(listing_key="W3", listing_id="W3000003", standard_status="Closed",
                        status_change_timestamp=utc(2026, 12, 2))
        self.assertFalse(status_update_allowed(sold, "Active", utc(2026, 12, 1), source="ampre"))
        self.assertTrue(status_update_allowed(sold, "Active", utc(2026, 12, 3), source="ampre"))
        active = Property(listing_key="W4", listing_id="W4000004", standard_status="Active")
        self.assertTrue(status_update_allowed(active, "Closed", None, source="ampre"))

    def test_ampre_reactivation_clears_the_fallen_through_sale(self):
        # Our row as production had it: Active, still holding the sale.
        Property.objects.create(
            listing_key="W14214052", listing_id="W14214052", standard_status="Active", mls_status="New",
            list_price=Decimal("999000"), original_list_price=Decimal("999000"),
            close_price=Decimal("985000"), close_date=date(2026, 12, 17),
            original_entry_timestamp=utc(2026, 11, 26, 19, 24, 2),
            modification_timestamp=utc(2026, 12, 24, 1, 46, 37),
            status_change_timestamp=utc(2026, 12, 24, 1, 46, 37),
            category_type=Property.DDF,
        )
        # AMPRE now: Active / New, no sale, same modification time.
        AmpreCommand()._bulk_upsert_rows([ampre_row(ModificationTimestamp="2026-12-24T01:46:37Z")], skip_media=True)
        prop = Property.objects.get(listing_key="W14214052")
        self.assertEqual(prop.standard_status, "Active")
        self.assertIsNone(prop.close_price)
        self.assertIsNone(prop.close_date)


class HistoryBuilderTests(TestCase):
    def setUp(self):
        patcher = patch("mls.services.listing_history.ampre_address_rows", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def w14214052(self, **over):
        values = dict(
            listing_key="W14214052", listing_id="W14214052", standard_status="Active", mls_status="New",
            list_price=Decimal("999000"), original_list_price=Decimal("999000"),
            close_price=Decimal("985000"), close_date=date(2026, 12, 17), txn_type="sale",
            original_entry_timestamp=utc(2026, 11, 26, 19, 24, 2),
            modification_timestamp=utc(2026, 12, 24, 1, 46, 37),
            status_change_timestamp=utc(2026, 12, 24, 1, 46, 37),
            unparsed_address="10 Example Crescent, Mississauga, ON L5N 1A1",
            street_number="10", street_name="Example", postal_code="L5N 1A1",
            category_type=Property.DDF,
        )
        values.update(over)
        return Property.objects.create(**values)

    def test_no_sold_row_with_an_active_status(self):
        # Before any backfill: the stale sale no longer reads as "Sold".
        self.w14214052()
        history = build_listing_history("W14214052")["history"]
        own = [r for r in history if r["source"] == "this_listing"]
        for row in own:
            if row["event"] in {"Sold", "Leased"}:
                self.assertIn(row["standard_status"].lower(), {"closed", "sold", "leased"})
        self.assertEqual(own[0]["event"], "New")
        self.assertIsNone(own[0]["date_end"])

    def test_backfilled_history_lists_sale_then_relisting(self):
        self.w14214052()
        call_command("backfill_listing_history", "--apply", stdout=io.StringIO())
        prop = Property.objects.get(listing_key="W14214052")
        self.assertEqual(prop.standard_status, "Active")
        self.assertIsNone(prop.close_price)
        history = build_listing_history("W14214052")["history"]
        own = [r for r in history if r["source"] == "this_listing"]
        self.assertEqual([r["event"] for r in own], ["New", "Sold", "Active"])
        relisted, sold, listed = own
        self.assertEqual(sold["standard_status"], "Closed")
        self.assertEqual(sold["price"], 985000.0)
        self.assertEqual(str(sold["date_start"])[:10], "2026-12-17")
        self.assertEqual(str(sold["date_end"])[:10], "2026-12-17")
        self.assertEqual(listed["price"], 999000.0)
        self.assertEqual(str(listed["date_start"])[:10], "2026-11-26")
        self.assertEqual(str(listed["date_end"])[:10], "2026-12-17")
        self.assertEqual(str(relisted["date_start"])[:10], "2026-12-24")
        self.assertIsNone(relisted["date_end"])

    def test_sold_listing_history_carries_sale_price_and_date(self):
        self.w14214052(standard_status="Closed", mls_status=None,
                       status_change_timestamp=utc(2026, 12, 18, 14), modification_timestamp=utc(2026, 12, 18, 14))
        call_command("backfill_listing_history", "--apply", stdout=io.StringIO())
        own = [r for r in build_listing_history("W14214052")["history"] if r["source"] == "this_listing"]
        self.assertEqual([r["event"] for r in own], ["Sold", "Active"])
        self.assertEqual(own[0]["price"], 985000.0)
        self.assertEqual(str(own[0]["date_end"])[:10], "2026-12-17")

    def test_address_history_is_kept(self):
        self.w14214052()
        Property.objects.create(
            listing_key="W13689096", listing_id="W13689096", standard_status="Cancelled",
            list_price=Decimal("1115000"), txn_type="sale",
            original_entry_timestamp=utc(2026, 8, 17, 12), status_change_timestamp=utc(2026, 11, 26, 12),
            unparsed_address="10 Example Crescent, Mississauga, ON L5N 1A1",
            street_number="10", street_name="Example", postal_code="L5N 1A1",
            category_type=Property.DDF,
        )
        history = build_listing_history("W14214052")["history"]
        past = [r for r in history if r["source"] == "address"]
        self.assertEqual(len(past), 1)
        self.assertEqual(past[0]["event"], "Terminated")
        self.assertEqual(past[0]["listing_id"], "W13689096")

    def test_anonymous_viewer_gets_no_sold_price(self):
        self.w14214052()
        call_command("backfill_listing_history", "--apply", stdout=io.StringIO())
        response = self.client.get("/api/mls/properties/W14214052/snapshots/")
        self.assertEqual(response.status_code, 200)
        sold = [r for r in response.json()["history"] if r["state"] in {"sold", "leased"}]
        self.assertTrue(sold)
        for row in sold:
            self.assertIsNone(row["price"])


class BackfillCommandTests(TestCase):
    def setUp(self):
        self.reverted = Property.objects.create(
            listing_key="W14214052", listing_id="W14214052", standard_status="Active",
            list_price=Decimal("999000"), original_list_price=Decimal("999000"),
            close_price=Decimal("985000"), close_date=date(2026, 12, 17),
            original_entry_timestamp=utc(2026, 11, 26, 19), status_change_timestamp=utc(2026, 12, 24, 1),
            modification_timestamp=utc(2026, 12, 24, 1),
        )
        # Sold, but a lagging DDF record put it back to Active.
        self.stale = Property.objects.create(
            listing_key="30000077", listing_id="W5000077", standard_status="Active",
            list_price=Decimal("650000"), original_list_price=Decimal("675000"),
            previous_list_price=Decimal("675000"), price_change_timestamp=utc(2026, 11, 5, 12),
            close_price=Decimal("640000"), close_date=date(2026, 11, 20),
            original_entry_timestamp=utc(2026, 10, 20, 12), status_change_timestamp=utc(2026, 10, 20, 12),
            modification_timestamp=utc(2026, 11, 25, 12),
        )
        self.cancelled = Property.objects.create(
            listing_key="W6000006", listing_id="W6000006", standard_status="Cancelled",
            list_price=Decimal("1100000"), original_entry_timestamp=utc(2026, 8, 17, 12),
            status_change_timestamp=utc(2026, 11, 26, 12),
        )

    def run_cmd(self, *args):
        out = io.StringIO()
        call_command("backfill_listing_history", *args, stdout=out)
        return out.getvalue()

    def count(self, output, label):
        for line in output.splitlines():
            if line.strip().startswith(label + ":"):
                return int(line.split(":")[1].strip().replace(",", ""))
        raise AssertionError(f"{label} missing from:\n{output}")

    def test_dry_run_writes_nothing(self):
        out = self.run_cmd()
        self.assertIn("Dry run", out)
        self.assertEqual(self.count(out, "stale_active_to_closed"), 1)
        self.assertEqual(self.count(out, "reverted_sale_cleared"), 1)
        self.assertEqual(self.count(out, "listings_without_events"), 3)
        self.assertGreater(self.count(out, "events_created"), 0)
        self.assertEqual(PropertySnapshot.objects.count(), 0)
        self.stale.refresh_from_db()
        self.assertEqual(self.stale.standard_status, "Active")

    def test_apply_repairs_and_is_idempotent(self):
        out = self.run_cmd("--apply")
        created = self.count(out, "events_created")
        self.assertEqual(PropertySnapshot.objects.count(), created)
        self.stale.refresh_from_db()
        self.assertEqual(self.stale.standard_status, "Closed")
        self.assertEqual(self.stale.close_price, Decimal("640000.00"))
        self.assertEqual(self.stale.status_change_timestamp.date(), date(2026, 11, 20))
        self.reverted.refresh_from_db()
        self.assertIsNone(self.reverted.close_date)
        # Stale: listed 675k -> 650k on Nov 5 -> sold Nov 20.
        stale_events = events("30000077")
        self.assertEqual(
            [(s.standard_status, s.list_price) for s in stale_events],
            [("Active", Decimal("675000.00")), ("Active", Decimal("650000.00")), ("Closed", Decimal("650000.00"))],
        )
        self.assertEqual(stale_events[-1].close_price, Decimal("640000.00"))
        # Old events are dated when they happened (alerts read created_at).
        self.assertEqual(stale_events[0].created_at, stale_events[0].event_at)
        cancelled = events("W6000006")
        self.assertEqual([s.standard_status for s in cancelled], ["Active", "Cancelled"])

        again = self.run_cmd("--apply")
        self.assertEqual(self.count(again, "events_created"), 0)
        self.assertEqual(self.count(again, "stale_active_to_closed"), 0)
        self.assertEqual(self.count(again, "reverted_sale_cleared"), 0)
        self.assertEqual(PropertySnapshot.objects.count(), created)

    def test_one_listing_only(self):
        out = self.run_cmd("--listing-key", "W14214052", "--apply")
        self.assertIn("scanned 1 listings", out)
        self.assertFalse(PropertySnapshot.objects.filter(listing_key="30000077").exists())
