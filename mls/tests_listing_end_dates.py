"""When a listing left the market: real end dates, never "the day we noticed".

Case behind this: MLS 40860552 (a Cornerstone listing, not on AMPRE) expired
on its board 2026-11-27, but showed Dec 7 because a page view marked it Expired
with the time of the view.
"""
import io
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from mls.models import ListingSyncStatus, Property
from mls.services import listing_merge, listing_refresh
from mls.services.listing_refresh import _ampre_status_date, last_confirmed_on_ddf

TORONTO = ZoneInfo("America/Toronto")


class AmpreEndDateTests(SimpleTestCase):
    def test_expired_uses_the_board_expiration_date(self):
        row = {
            "StandardStatus": "Expired",
            "ExpirationDate": "2026-11-27",
            "ModificationTimestamp": "2026-12-07T10:55:00Z",
        }
        when = _ampre_status_date(row)
        self.assertEqual(when.astimezone(TORONTO).date(), date(2026, 11, 27))

    def test_terminated_uses_terminated_date_then_unavailable_date(self):
        self.assertEqual(
            _ampre_status_date({"StandardStatus": "Terminated", "TerminatedDate": "2026-10-02"}).date(),
            date(2026, 10, 2),
        )
        self.assertEqual(
            _ampre_status_date({"StandardStatus": "Withdrawn", "UnavailableDate": "2026-10-05"}).date(),
            date(2026, 10, 5),
        )

    def test_active_or_no_end_date_falls_back_to_modification(self):
        for row in (
            {"StandardStatus": "Active", "ExpirationDate": "2027-03-01", "ModificationTimestamp": "2026-12-01T12:00:00Z"},
            {"StandardStatus": "Expired", "ModificationTimestamp": "2026-12-01T12:00:00Z"},
        ):
            self.assertEqual(_ampre_status_date(row), datetime(2026, 12, 1, 12, tzinfo=ZoneInfo("UTC")))


def _ddf_listing(**fields):
    values = dict(
        listing_key="30244931",
        listing_id="40860552",
        category_type=Property.DDF,
        standard_status="Active",
        list_price=Decimal("329900"),
        modification_timestamp=timezone.now() - timedelta(days=19),
    )
    values.update(fields)
    return Property.objects.create(**values)


# The real function, before the tests below replace it.
_real_fetch_ampre_rows = listing_merge.fetch_ampre_rows


class PageViewNeverExpiresTests(TestCase):
    def test_ampre_miss_leaves_a_non_trreb_listing_active(self):
        prop = _ddf_listing()
        with patch.object(listing_refresh, "fetch_property_page", return_value=[]):
            self.assertIsNone(listing_refresh.refresh_listing_from_ampre(prop))
        prop.refresh_from_db()
        self.assertEqual(prop.standard_status, "Active")
        self.assertIsNone(prop.status_change_timestamp)


class LastConfirmedOnDdfTests(TestCase):
    def test_latest_of_last_change_and_last_nightly_check(self):
        prop = _ddf_listing()
        self.assertEqual(last_confirmed_on_ddf(prop), prop.modification_timestamp)
        checked = timezone.now() - timedelta(days=1)
        ListingSyncStatus.objects.create(key="ddf_reconcile", last_successful_at=checked)
        self.assertEqual(last_confirmed_on_ddf(prop), checked)


@patch("mls.management.commands.reconcile_ddf_listings.get_access_token", return_value="token")
@patch("mls.services.listing_merge.fetch_ampre_rows", return_value={})
class ReconcileEndDateTests(TestCase):
    def _run(self, ddf_keys, ddf_mls):
        from mls.management.commands.reconcile_ddf_listings import Command

        with patch.object(Command, "_scan_ids", return_value=(set(ddf_keys), set(ddf_mls), len(ddf_keys))), \
                patch.object(Command, "_verify_live", return_value=set()):
            call_command("reconcile_ddf_listings", apply=True, max_share=1.0, stdout=io.StringIO())

    def test_gone_listing_ends_when_last_seen_not_when_noticed(self, *_mocks):
        last_check = timezone.now() - timedelta(days=1)
        ListingSyncStatus.objects.create(key="ddf_reconcile", last_successful_at=last_check)
        gone = _ddf_listing()
        _ddf_listing(listing_key="30551924", listing_id="40880818")
        self._run({"30551924"}, {"40880818"})
        gone.refresh_from_db()
        self.assertEqual(gone.standard_status, "Expired")
        self.assertEqual(gone.status_change_timestamp, last_check)

    def test_a_home_under_contract_is_retired_when_its_deal_closes(self, fetch, _token):
        leased = _ddf_listing(listing_key="1", listing_id="X14149450", standard_status="Active Under Contract")
        still = _ddf_listing(listing_key="2", listing_id="X14149451", standard_status="Active Under Contract")
        fetch.return_value = {
            "X14149450": {"ListingKey": "X14149450", "StandardStatus": "Closed", "MlsStatus": "Leased"},
            "X14149451": {"ListingKey": "X14149451", "StandardStatus": "Active Under Contract"},
        }
        self._run({"3"}, {"3"})
        fetch.return_value = {}
        leased.refresh_from_db()
        still.refresh_from_db()
        self.assertEqual((leased.standard_status, leased.mls_status), ("Closed", "Leased"))
        self.assertEqual(still.standard_status, "Active Under Contract")

    def test_a_failed_board_lookup_never_retires_a_home(self, *_mocks):
        from mls.services.ampre_client import AmpreClientError
        from mls.services.listing_merge import fetch_ampre_rows

        failed = set()
        with patch("mls.services.ampre_client.fetch_property_page", side_effect=AmpreClientError("down")):
            self.assertEqual(_real_fetch_ampre_rows(["X1"], failed=failed), {})
        self.assertEqual(failed, {"X1"})

        home = _ddf_listing()
        fetch_ampre_rows.side_effect = lambda ids, failed: failed.update(ids) or {}
        self.addCleanup(setattr, fetch_ampre_rows, "side_effect", None)
        self._run({"3"}, {"3"})
        home.refresh_from_db()
        self.assertEqual(home.standard_status, "Active")

    def test_rows_are_compared_in_batches(self, fetch, _token):
        homes = [_ddf_listing(listing_key=str(n), listing_id=f"X{n}") for n in range(10, 15)]
        fetch.side_effect = lambda ids, failed: {
            i: {"ListingKey": i, "StandardStatus": "Active" if i == "X12" else "Closed"} for i in ids
        }
        with patch("mls.management.commands.reconcile_ddf_listings.RESOLVE_CHUNK", 2):
            self._run({"3"}, {"3"})
        self.assertEqual(fetch.call_count, 3)
        for home in homes:
            home.refresh_from_db()
        self.assertEqual([h.standard_status for h in homes], ["Closed", "Closed", "Active", "Closed", "Closed"])

    def test_expired_listing_still_on_ddf_is_restored(self, *_mocks):
        wrongly = _ddf_listing(standard_status="Expired", status_change_timestamp=timezone.now())
        self._run({"30244931"}, {"40860552"})
        wrongly.refresh_from_db()
        self.assertEqual(wrongly.standard_status, "Active")
        self.assertIsNone(wrongly.status_change_timestamp)


@patch("mls.management.commands.fix_listing_end_dates.fetch_ampre_rows")
class FixListingEndDatesTests(TestCase):
    def test_trreb_rows_get_ampre_end_dates_and_other_boards_are_left(self, fetch):
        late = timezone.now()
        trreb = _ddf_listing(listing_key="W1234567", listing_id="W1234567", standard_status="Expired",
                             status_change_timestamp=late)
        other = _ddf_listing(standard_status="Expired", status_change_timestamp=late)
        fetch.return_value = {"W1234567": {"ListingKey": "W1234567", "StandardStatus": "Expired",
                                           "ExpirationDate": "2026-11-27"}}
        out = io.StringIO()
        call_command("fix_listing_end_dates", stdout=out)
        trreb.refresh_from_db()
        self.assertEqual(trreb.status_change_timestamp, late)  # dry run writes nothing
        self.assertIn("Wrong end dates: 1", out.getvalue())

        call_command("fix_listing_end_dates", apply=True, stdout=io.StringIO())
        trreb.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(trreb.status_change_timestamp.astimezone(TORONTO).date(), date(2026, 11, 27))
        self.assertEqual(other.status_change_timestamp, late)
        fetch.assert_called_with(["W1234567"])

    def test_listing_back_on_the_market_is_not_touched(self, fetch):
        late = timezone.now()
        prop = _ddf_listing(listing_key="W7654321", listing_id="W7654321", standard_status="Expired",
                            status_change_timestamp=late)
        fetch.return_value = {"W7654321": {"ListingKey": "W7654321", "StandardStatus": "Active",
                                           "ExpirationDate": "2027-02-01"}}
        call_command("fix_listing_end_dates", apply=True, stdout=io.StringIO())
        prop.refresh_from_db()
        self.assertEqual(prop.status_change_timestamp, late)


class RelistHistoryTests(TestCase):
    """Unit 406 - 510 Queenston Road, Hamilton, as HouseSigma shows it:
    40860552 Terminated 2026-11-27, relisted the same day as 40880818."""

    def setUp(self):
        from django.core.cache import cache

        from mls.models import PropertySnapshot

        cache.clear()
        no_ampre = patch("mls.services.ampre_client.fetch_property_page", return_value=[])
        no_ampre.start()
        self.addCleanup(no_ampre.stop)
        home = dict(
            unparsed_address="510 Queenston Road Unit 406, Hamilton, Ontario L8K1H7",
            street_number="510", street_name="Queenston", unit_number="406", postal_code="L8K 1H7",
        )
        _ddf_listing(
            standard_status="Expired",
            original_entry_timestamp=datetime(2026, 9, 8, 16, 29, tzinfo=ZoneInfo("UTC")),
            modification_timestamp=datetime(2026, 11, 19, 18, 10, tzinfo=ZoneInfo("UTC")),
            status_change_timestamp=datetime(2026, 12, 7, 10, 55, tzinfo=ZoneInfo("UTC")),
            **home,
        )
        _ddf_listing(
            listing_key="30551924", listing_id="40880818", list_price=Decimal("299900"),
            original_entry_timestamp=datetime(2026, 11, 27, 16, 8, tzinfo=ZoneInfo("UTC")),
            **home,
        )
        PropertySnapshot.objects.create(
            listing_key="30551924", list_price=Decimal("299900"), standard_status="Active",
            source_modification_timestamp=datetime(2026, 12, 5, 15, 25, tzinfo=ZoneInfo("UTC")),
        )

    def test_matches_the_board_dates(self):
        from mls.services.listing_history import build_listing_history

        rows = build_listing_history("30551924")["history"]
        new, old = rows
        self.assertEqual(new["listing_id"], "40880818")
        self.assertEqual(new["date_start"].astimezone(TORONTO).date(), date(2026, 11, 27))
        self.assertIsNone(new["date_end"])
        self.assertEqual(old["listing_id"], "40860552")
        self.assertIsNone(old["event"])  # DDF sent no final status
        self.assertEqual(old["state"], "ended")
        self.assertEqual(old["date_end"].astimezone(TORONTO).date(), date(2026, 11, 27))

    def test_trreb_listing_keeps_its_ampre_status_and_date(self):
        from mls.services.listing_history import end_at_relist

        ended = datetime(2026, 12, 1, tzinfo=ZoneInfo("UTC"))
        rows = [
            {"source": "this_listing", "listing_id": "W2", "date_start": datetime(2026, 11, 27, tzinfo=ZoneInfo("UTC"))},
            {"source": "address", "listing_id": "W1", "standard_status": "Expired", "event": "Expired",
             "date_start": datetime(2026, 9, 1, tzinfo=ZoneInfo("UTC")), "date_end": ended},
        ]
        end_at_relist(rows)
        self.assertEqual(rows[1]["event"], "Expired")
        self.assertEqual(rows[1]["date_end"], ended)


class NumberedRoadAddressTests(SimpleTestCase):
    def test_numbered_road_spellings_are_one_street(self):
        from mls.services.cross_listings import _street_core

        same = {_street_core(name) for name in ("County Road 42", "County Rd 42", "County 42 Road", "County 42")}
        self.assertEqual(same, {"COUNTY 42"})
        self.assertEqual(_street_core("Hwy 7"), _street_core("Highway 7"))
        self.assertEqual(_street_core("Manse Road"), "MANSE")
        self.assertEqual(_street_core("Queen St W"), "QUEEN")


def _ampre(key, status, mls_status, start, *, street="County Road 42", price=1075000.0, **dates):
    return {
        "ListingKey": key, "ListingId": key, "StandardStatus": status, "MlsStatus": mls_status,
        "StreetNumber": "2553", "StreetName": street, "PostalCode": "L0M 1S0",
        "UnparsedAddress": f"2553 {street}, Clearview, ON L0M 1S0", "City": "Clearview",
        "ListPrice": price, "TransactionType": "For Sale",
        "OriginalEntryTimestamp": start, "ModificationTimestamp": start, **dates,
    }


class AmpreAddressHistoryTests(TestCase):
    """2553 County Road 42, Clearview (S13722014), as HouseSigma shows it: the
    earlier TRREB listing S12896830, Terminated 2026-03-18 to 2026-08-28. Our
    AMPRE sync skips Clearview, so it is only in AMPRE."""

    ROWS = [
        _ampre("S13722014", "Active", "New", "2026-08-28T15:14:03Z", price=999900.0),
        _ampre("S12896830", "Cancelled", "Terminated", "2026-03-18T18:52:45Z", TerminatedDate="2026-08-28"),
        _ampre("S12022484", "Expired", "Expired", "2025-03-17T12:56:19Z", street="County 42",
               price=1195000.0, ExpirationDate="2025-10-17"),
        _ampre("S99", "Cancelled", "Terminated", "2026-01-01T00:00:00Z", street="Other Road"),
    ]

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        _ddf_listing(
            listing_key="29811111", listing_id="S13722014", list_price=Decimal("999900"),
            unparsed_address="2553 County Road 42, Clearview, Ontario L0M1S0",
            street_number="2553", street_name="County Road 42", postal_code="L0M 1S0",
            original_entry_timestamp=datetime(2026, 8, 28, 15, 14, tzinfo=ZoneInfo("UTC")),
        )

    def history(self):
        from mls.services.listing_history import build_listing_history

        with patch("mls.services.ampre_client.fetch_property_page", return_value=self.ROWS) as fetch:
            rows = build_listing_history("29811111")["history"]
        return rows, fetch

    def test_shows_earlier_listings_only_ampre_has(self):
        rows, _ = self.history()
        self.assertEqual([r["listing_id"] for r in rows], ["S13722014", "S12896830", "S12022484"])
        old = rows[1]
        self.assertEqual(old["event"], "Terminated")
        self.assertEqual(old["date_start"].astimezone(TORONTO).date(), date(2026, 3, 18))
        self.assertEqual(old["date_end"].astimezone(TORONTO).date(), date(2026, 8, 28))
        self.assertEqual(old["price"], 1075000.0)
        self.assertEqual(rows[2]["event"], "Expired")
        self.assertEqual(rows[2]["date_end"].astimezone(TORONTO).date(), date(2025, 10, 17))

    def test_ampre_is_asked_once_per_address(self):
        self.history()
        _, fetch = self.history()
        fetch.assert_not_called()

    def test_a_listing_we_have_is_not_shown_twice(self):
        _ddf_listing(
            listing_key="S12896830", listing_id="S12896830", standard_status="Cancelled",
            unparsed_address="2553 County Road 42, Clearview, Ontario L0M1S0",
            street_number="2553", street_name="County Road 42", postal_code="L0M 1S0",
            original_entry_timestamp=datetime(2026, 3, 18, 18, 52, tzinfo=ZoneInfo("UTC")),
        )
        rows, _ = self.history()
        self.assertEqual([r["listing_id"] for r in rows].count("S12896830"), 1)

    def test_ampre_failure_still_shows_our_history(self):
        from mls.services.listing_history import build_listing_history

        with patch("mls.services.ampre_client.fetch_property_page", side_effect=RuntimeError("down")):
            rows = build_listing_history("29811111")["history"]
        self.assertEqual([r["listing_id"] for r in rows], ["S13722014"])


class ContractDateStartTests(TestCase):
    """Unit 8 - 3070 Thomas Street, Mississauga (W14242968), as HouseSigma
    shows it: each listing starts on its contract date, not on the day it
    was typed into the system (W14242968: contract Dec 7, entered Dec 8)."""

    def _row(self, key, status, contract, entry, **extra):
        return {
            "ListingKey": key, "ListingId": key, "StandardStatus": status,
            "StreetNumber": "3070", "StreetName": "Thomas", "UnitNumber": "8",
            "PostalCode": "L5M 0T2", "UnparsedAddress": "3070 Thomas Street 8, Mississauga, ON L5M 0T2",
            "ListPrice": 739900.0, "TransactionType": "For Sale", "ListingContractDate": contract,
            "OriginalEntryTimestamp": entry, "ModificationTimestamp": entry, **extra,
        }

    def setUp(self):
        from django.core.cache import cache

        from mls.models import PropertySnapshot

        cache.clear()
        _ddf_listing(
            listing_key="29900001", listing_id="W14242968", list_price=Decimal("739900"),
            unparsed_address="3070 Thomas Street 8, Mississauga, Ontario L5M0T2",
            street_number="3070", street_name="Thomas Street", unit_number="8", postal_code="L5M 0T2",
            original_entry_timestamp=datetime(2026, 12, 8, 15, 11, tzinfo=ZoneInfo("UTC")),
        )
        PropertySnapshot.objects.create(
            listing_key="29900001", list_price=Decimal("739900"), standard_status="Active",
            source_modification_timestamp=datetime(2026, 12, 8, 15, 47, tzinfo=ZoneInfo("UTC")),
        )
        self.rows = [
            self._row("W14242968", "Active", "2026-12-07", "2026-12-08T15:11:39Z"),
            self._row("W13775074", "Cancelled", "2026-09-11", "2026-09-11T21:29:19Z", TerminatedDate="2026-12-07"),
        ]

    def test_listings_start_on_their_contract_date(self):
        from mls.services.listing_history import build_listing_history

        with patch("mls.services.ampre_client.fetch_property_page", return_value=self.rows):
            new, old = build_listing_history("29900001")["history"]
        self.assertEqual(new["listing_id"], "W14242968")
        self.assertEqual(new["date_start"].astimezone(TORONTO).date(), date(2026, 12, 7))
        self.assertEqual(old["listing_id"], "W13775074")
        self.assertEqual(old["date_start"].astimezone(TORONTO).date(), date(2026, 9, 11))
        self.assertEqual(old["date_end"].astimezone(TORONTO).date(), date(2026, 12, 7))


SOLD_W14084446 = {
    "ListingKey": "W14084446", "StandardStatus": "Closed", "MlsStatus": "Sold",
    "ClosePrice": 762500.0, "CloseDate": "2027-01-27", "PurchaseContractDate": "2026-11-23",
    "UnavailableDate": "2026-11-24", "LivingAreaRange": "700-1100",
}


class SoldDateTests(SimpleTestCase):
    """5537 Linwell Place (W14084446) sold 2026-11-23; CloseDate 2027-01-27 is
    the closing. The card said "Sold today" and "Sold date: Jan 2027"."""

    def test_sold_date_is_the_firm_deal_not_the_closing(self):
        from mls.services.listing_refresh import _ampre_sold_date

        self.assertEqual(_ampre_sold_date(SOLD_W14084446), date(2026, 11, 23))

    def test_without_a_deal_date_a_past_closing_is_used(self):
        from mls.services.listing_refresh import _ampre_sold_date

        row = {"CloseDate": "2025-05-01", "UnavailableDate": "2025-03-01"}
        self.assertEqual(_ampre_sold_date(row), date(2025, 5, 1))

    def test_without_a_deal_date_a_future_closing_falls_back_to_unavailable(self):
        from mls.services.listing_refresh import _ampre_sold_date

        row = {"CloseDate": "2099-01-27", "UnavailableDate": "2026-11-24"}
        self.assertEqual(_ampre_sold_date(row), date(2026, 11, 24))

    def test_an_unsold_listing_has_no_sold_date(self):
        from mls.services.listing_refresh import _ampre_sold_date

        self.assertIsNone(_ampre_sold_date({"StandardStatus": "Active", "UnavailableDate": "2026-11-24"}))

    def test_ampre_mapping_uses_it(self):
        self.assertEqual(listing_refresh.map_ampre_row(SOLD_W14084446)["close_date"], date(2026, 11, 23))


@patch("mls.management.commands.fix_listing_end_dates.fetch_ampre_rows")
class FixSoldDatesTests(TestCase):
    def test_closing_dates_become_sale_dates(self, fetch):
        sold = _ddf_listing(listing_key="30408695", listing_id="W14084446", standard_status="Closed",
                            close_date=date(2027, 1, 27))
        other = _ddf_listing(listing_key="1", listing_id="40000001", standard_status="Closed",
                             close_date=date(2026, 11, 2))
        fetch.return_value = {"W14084446": SOLD_W14084446}
        out = io.StringIO()
        call_command("fix_listing_end_dates", stdout=out)
        sold.refresh_from_db()
        self.assertEqual(sold.close_date, date(2027, 1, 27))  # dry run
        self.assertIn("1 with a sold date in the future", out.getvalue())
        self.assertIn("Sold dates to correct: 1", out.getvalue())

        call_command("fix_listing_end_dates", apply=True, stdout=io.StringIO())
        sold.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(sold.close_date, date(2026, 11, 23))
        self.assertEqual(other.close_date, date(2026, 11, 2))


class EnrichSoldSizeTests(TestCase):
    def test_sold_homes_without_a_size_get_ampre_range(self):
        prop = _ddf_listing(listing_key="30408695", listing_id="W14084446", standard_status="Closed",
                            close_date=date(2026, 11, 23), kitchens=1, list_office_name="X",
                            washrooms_json=[{"pieces": 2}])
        active = _ddf_listing(listing_key="2", listing_id="W2000000", kitchens=1, list_office_name="X",
                              washrooms_json=[{"pieces": 2}])
        with patch("mls.services.listing_merge.fetch_ampre_rows",
                   return_value={"W14084446": SOLD_W14084446, "W2000000": {**SOLD_W14084446, "ListingKey": "W2000000"}}) as fetch:
            call_command("enrich_listings_from_ampre", sold=True, stdout=io.StringIO())
        prop.refresh_from_db()
        active.refresh_from_db()
        self.assertEqual((prop.living_area_minimum, prop.living_area_maximum), (700, 1100))
        self.assertEqual(prop.close_date, date(2026, 11, 23))  # enrichment never moves dates
        self.assertIsNone(active.living_area_minimum)  # --sold leaves active rows alone
        fetch.assert_called_once_with(["W14084446"])


class HistoryConsistencyTests(TestCase):
    """Edge cases found auditing 1,152 live listings' Buy/Sell History."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        no_ampre = patch("mls.services.ampre_client.fetch_property_page", return_value=[])
        no_ampre.start()
        self.addCleanup(no_ampre.stop)

    def test_a_lease_that_leased_reads_for_lease_then_leased(self):
        """W14230530: a lease listed Dec 2, leased Dec 7, lease starting Dec 15.
        It showed "For Sale" from Dec 3 and a "Leased" row from Dec 2 to Dec 15."""
        from mls.models import PropertySnapshot
        from mls.services.listing_history import build_listing_history

        _ddf_listing(
            listing_key="30567728", listing_id="W14230530", standard_status="Closed", txn_type="rent",
            list_price=Decimal("2800"), lease_amount=Decimal("2800"), close_price=Decimal("2800"),
            close_date=date(2026, 12, 7),
            original_entry_timestamp=datetime(2026, 12, 2, 17, tzinfo=ZoneInfo("UTC")),
        )
        PropertySnapshot.objects.create(
            listing_key="30567728", list_price=Decimal("2800"), standard_status="Active",
            source_modification_timestamp=datetime(2026, 12, 3, 12, 6, tzinfo=ZoneInfo("UTC")),
        )
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 8, 18, tzinfo=ZoneInfo("UTC"))):
            leased, active = build_listing_history("30567728")["history"]
        self.assertEqual(active["event"], "Active")
        self.assertEqual(leased["event"], "Leased")
        self.assertGreaterEqual(leased["date_start"], active["date_start"])
        self.assertEqual(active["date_end"], leased["date_start"])
        self.assertEqual(leased["date_end"], date(2026, 12, 7))

    def test_a_late_active_snapshot_does_not_reopen_a_leased_listing(self):
        """W14274678: "Active" arrived after the lease was already recorded."""
        from mls.models import PropertySnapshot
        from mls.services.listing_history import build_listing_history

        _ddf_listing(
            listing_key="30612970", listing_id="W14274678", standard_status="Closed", mls_status="Leased",
            txn_type="rent", list_price=Decimal("2200"), close_price=Decimal("2200"), close_date=date(2026, 12, 6),
            original_entry_timestamp=datetime(2026, 12, 6, 15, tzinfo=ZoneInfo("UTC")),
        )
        for hour, status in ((16, "Closed"), (17, "Active")):
            PropertySnapshot.objects.create(
                listing_key="30612970", list_price=Decimal("2200"), standard_status=status,
                close_price=Decimal("2200") if status == "Closed" else None,
                event_at=datetime(2026, 12, 6, hour, tzinfo=ZoneInfo("UTC")),
            )
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 8, 18, tzinfo=ZoneInfo("UTC"))):
            leased, active = build_listing_history("30612970")["history"]
        self.assertEqual((leased["event"], active["event"]), ("Leased", "Active"))
        self.assertIsNotNone(active["date_end"])

    def test_a_closing_date_still_ahead_is_never_shown(self):
        from mls.services.listing_history import build_listing_history

        now = datetime(2026, 12, 8, 18, tzinfo=ZoneInfo("UTC"))
        _ddf_listing(
            listing_key="30408695", listing_id="W14084446", standard_status="Closed",
            close_price=Decimal("762500"), close_date=date(2027, 1, 27),
            status_change_timestamp=datetime(2026, 11, 24, 16, tzinfo=ZoneInfo("UTC")),
            original_entry_timestamp=datetime(2026, 10, 15, 16, tzinfo=ZoneInfo("UTC")),
        )
        with patch("django.utils.timezone.now", return_value=now):
            rows = build_listing_history("30408695")["history"]
        for row in rows:
            for field in ("date_start", "date_end"):
                value = row[field]
                if value is not None:
                    from mls.services.listing_history import _as_dt

                    self.assertLessEqual(_as_dt(value), now, f"{field} {value}")
        self.assertEqual(rows[0]["event"], "Sold")
        self.assertEqual(rows[0]["date_end"].date(), date(2026, 11, 24))

    def test_active_under_contract_reads_sold_conditional(self):
        from mls.services.listing_history import event_label

        self.assertEqual(event_label("Active Under Contract"), "Sold Conditional")

    def test_an_expired_listing_has_an_end_date(self):
        from mls.models import PropertySnapshot
        from mls.services.listing_history import build_listing_history

        ended = datetime(2026, 11, 27, 17, tzinfo=ZoneInfo("UTC"))
        _ddf_listing(listing_key="5", listing_id="40000005", standard_status="Expired",
                     status_change_timestamp=ended,
                     original_entry_timestamp=datetime(2026, 9, 1, tzinfo=ZoneInfo("UTC")))
        PropertySnapshot.objects.create(
            listing_key="5", list_price=Decimal("329900"), standard_status="Active",
            source_modification_timestamp=datetime(2026, 9, 1, tzinfo=ZoneInfo("UTC")),
        )
        PropertySnapshot.objects.create(
            listing_key="5", list_price=Decimal("329900"), standard_status="Expired",
            source_modification_timestamp=ended,
        )
        expired, active = build_listing_history("5")["history"]
        self.assertEqual((expired["event"], expired["state"]), (None, "ended"))
        self.assertIsNotNone(expired["date_end"])
        self.assertEqual(active["date_end"], expired["date_start"])

    def test_templemead_sold_listing_ends_on_the_sale_after_its_for_sale_period(self):
        """467 Templemead Dr, Hamilton (X14138028): listed Nov 2, sold Nov 26
        for $650,000, closing Jan 7, 2027. Showed "For Sale" above "Sold" with
        the closing date as its end."""
        from mls.models import PropertySnapshot
        from mls.services.listing_history import build_listing_history

        _ddf_listing(
            listing_key="30467401", listing_id="X14138028", standard_status="Closed",
            list_price=Decimal("689900"), close_price=Decimal("650000"), close_date=date(2026, 11, 26),
            original_entry_timestamp=datetime(2026, 11, 2, 17, tzinfo=ZoneInfo("UTC")),
        )
        PropertySnapshot.objects.create(
            listing_key="30467401", list_price=Decimal("689900"), standard_status="Active",
            source_modification_timestamp=datetime(2026, 11, 2, 14, 36, tzinfo=ZoneInfo("UTC")),
        )
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 8, 18, tzinfo=ZoneInfo("UTC"))):
            sold, active = build_listing_history("30467401")["history"]
        self.assertEqual((sold["event"], sold["price"], sold["date_end"]), ("Sold", 650000.0, date(2026, 11, 26)))
        self.assertEqual(active["event"], "Active")
        self.assertIsNotNone(active["date_end"])  # closed by the sale, not left open
        self.assertLessEqual(active["date_start"], sold["date_start"])


class BoardCopiesTests(TestCase):
    """317 Rexford Dr, Hamilton: listed on Cornerstone (40864700) and TRREB
    (X13794616) at once. TRREB: sold 2026-12-03. HouseSigma shows one row,
    40864700 Sold. We showed 40864700 Terminated and X13794616 For Sale."""

    NOW = datetime(2026, 12, 8, 18, tzinfo=ZoneInfo("UTC"))

    def setUp(self):
        from django.core.cache import cache

        from mls.models import PropertySnapshot

        cache.clear()
        no_ampre = patch("mls.services.ampre_client.fetch_property_page", return_value=[])
        no_ampre.start()
        self.addCleanup(no_ampre.stop)
        home = dict(street_number="317", street_name="Rexford Drive", postal_code="L8W 1W2",
                    unparsed_address="317 Rexford Drive, Hamilton, ON L8W 1W2")
        _ddf_listing(listing_key="30299186", listing_id="40864700", standard_status="Expired",
                     list_price=Decimal("699000"),
                     original_entry_timestamp=datetime(2026, 9, 18, 16, 59, tzinfo=ZoneInfo("UTC")),
                     status_change_timestamp=datetime(2026, 11, 21, 17, tzinfo=ZoneInfo("UTC")), **home)
        PropertySnapshot.objects.create(
            listing_key="30299186", list_price=Decimal("699000"), standard_status="Active",
            source_modification_timestamp=datetime(2026, 9, 18, 16, 59, tzinfo=ZoneInfo("UTC")),
        )
        _ddf_listing(listing_key="30290664", listing_id="X13794616", standard_status="Closed",
                     list_price=Decimal("699000"), close_price=Decimal("665000"), close_date=date(2026, 12, 3),
                     original_entry_timestamp=datetime(2026, 9, 16, 16, tzinfo=ZoneInfo("UTC")), **home)

    def history(self, key):
        from mls.services.listing_history import build_listing_history

        with patch("django.utils.timezone.now", return_value=self.NOW):
            return build_listing_history(key)["history"]

    def test_the_other_boards_copy_shows_the_trreb_sale(self):
        rows = self.history("30299186")
        self.assertEqual({r["listing_id"] for r in rows}, {"40864700"})
        final = rows[0]
        self.assertEqual((final["event"], final["price"], final["date_end"]), ("Sold", 665000.0, date(2026, 12, 3)))
        self.assertNotIn("Terminated", [r["event"] for r in rows])
        self.assertNotIn("Expired", [r["event"] for r in rows])

    def test_the_trreb_copy_hides_the_other_boards_copy(self):
        rows = self.history("30290664")
        self.assertEqual({r["listing_id"] for r in rows}, {"X13794616"})
        self.assertEqual(rows[0]["event"], "Sold")

    def test_a_real_earlier_listing_of_the_home_still_shows(self):
        _ddf_listing(listing_key="9", listing_id="X12000000", standard_status="Expired",
                     list_price=Decimal("759000"),
                     original_entry_timestamp=datetime(2026, 2, 1, tzinfo=ZoneInfo("UTC")),
                     status_change_timestamp=datetime(2026, 5, 1, tzinfo=ZoneInfo("UTC")),
                     street_number="317", street_name="Rexford Drive", postal_code="L8W 1W2",
                     unparsed_address="317 Rexford Drive, Hamilton, ON L8W 1W2")
        rows = self.history("30299186")
        self.assertIn("X12000000", {r["listing_id"] for r in rows})


class FinalStatusTests(TestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        no_ampre = patch("mls.services.ampre_client.fetch_property_page", return_value=[])
        no_ampre.start()
        self.addCleanup(no_ampre.stop)

    def test_a_status_change_without_a_snapshot_still_ends_the_history(self):
        from mls.models import PropertySnapshot
        from mls.services.listing_history import build_listing_history

        ended = datetime(2026, 11, 27, 17, tzinfo=ZoneInfo("UTC"))
        _ddf_listing(listing_key="7", listing_id="40000007", standard_status="Expired",
                     status_change_timestamp=ended,
                     original_entry_timestamp=datetime(2026, 9, 1, tzinfo=ZoneInfo("UTC")))
        PropertySnapshot.objects.create(
            listing_key="7", list_price=Decimal("329900"), standard_status="Active",
            source_modification_timestamp=datetime(2026, 9, 1, tzinfo=ZoneInfo("UTC")),
        )
        expired, active = build_listing_history("7")["history"]
        self.assertEqual((expired["event"], expired["state"], expired["date_end"]), (None, "ended", ended))
        self.assertEqual(active["date_end"], expired["date_start"])

    def test_a_lease_shows_its_rent_and_never_ends_before_it_starts(self):
        """W14173120: lease entered 05:27 UTC on its contract day; the contract
        date (pinned to noon) moved its start after its end."""
        from mls.models import PropertySnapshot
        from mls.services.listing_history import _as_dt, build_listing_history

        _ddf_listing(listing_key="30504981", listing_id="W14173120", standard_status="Active", txn_type="rent",
                     list_price=None, lease_amount=Decimal("3200"),
                     original_entry_timestamp=datetime(2026, 11, 12, 5, 27, tzinfo=ZoneInfo("UTC")))
        PropertySnapshot.objects.create(
            listing_key="30504981", list_price=None, standard_status="Active",
            source_modification_timestamp=datetime(2026, 11, 12, 5, 27, tzinfo=ZoneInfo("UTC")),
        )
        rows = [{"ListingKey": "W14173120", "ListingId": "W14173120", "StandardStatus": "Active",
                 "ListingContractDate": "2026-11-12", "StreetNumber": "1", "StreetName": "X"}]
        with patch("mls.services.listing_history.contract_dates", return_value={
            "W14173120": datetime(2026, 11, 12, 12, tzinfo=TORONTO)}):
            (row,) = build_listing_history("30504981")["history"]
        self.assertEqual((row["event"], row["lease"]), ("Active", True))
        self.assertEqual(row["price"], 3200.0)
        self.assertEqual(_as_dt(row["date_start"]), datetime(2026, 11, 12, 5, 27, tzinfo=ZoneInfo("UTC")))

    def test_a_board_deleted_entry_is_not_shown(self):
        from mls.services.listing_history import _past_listing_event

        self.assertIsNone(_past_listing_event({"standard_status": "Delete", "list_price": 1,
                                               "original_entry_timestamp": datetime(2026, 1, 1, tzinfo=ZoneInfo("UTC"))}))
