"""Listings saved without their full DDF record get re-downloaded whole."""
import io
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.utils.dateparse import parse_datetime

from mls.models import Media, OpenHouse, Property
from mls.services.ddf.listing_repair import incomplete_listings, refetch_ddf_listings

FULL_ROW = {
    "ListingKey": "30580405",
    "ListingId": "40882677",
    "StandardStatus": "Active",
    "PropertySubType": "Single Family",
    "ListPrice": 999000,
    "UnparsedAddress": "145 Vanier Drive",
    "City": "Cambridge",
    "StateOrProvince": "Ontario",
    "PublicRemarks": "Bright family home.",
    "PhotosCount": 2,
    "ModificationTimestamp": "2026-12-08T10:00:00Z",
    "Media": [
        {"MediaURL": "https://ddfcdn.realtor.ca/a.jpg", "Order": 1, "PreferredPhotoYN": True},
        {"MediaURL": "https://ddfcdn.realtor.ca/b.jpg", "Order": 2, "PreferredPhotoYN": False},
    ],
}

OPEN_HOUSE = {
    "OpenHouseKey": "OH-9",
    "ListingKey": "30580405",
    "ListingId": "40882677",
    "OpenHouseDate": "2026-12-13",
    "OpenHouseStartTime": "14:00:00",
    "OpenHouseEndTime": "16:00:00",
    "OpenHouseStatus": "Active",
}

FETCH = "mls.services.ddf.listing_repair.fetch_all_properties"
NO_ENRICH = "mls.services.listing_merge.enrich_from_ampre"


def stub(**extra):
    """The compact row the old open-house refresh created."""
    fields = dict(
        listing_key="30580405",
        listing_id="40882677",
        category_type=Property.DDF,
        standard_status="Active",
        list_price=Decimal("999000"),
        city="Cambridge",
    )
    fields.update(extra)
    return Property.objects.create(**fields)


class IncompleteListingTests(TestCase):
    def test_rows_without_photos_and_no_known_zero_count(self):
        never_full = stub()
        lost = stub(listing_key="2", listing_id="M2", photos_count=5)
        stub(listing_key="3", listing_id="M3", photos_count=0)  # DDF: no photos
        with_photo = stub(listing_key="4", listing_id="M4")
        Media.objects.create(property=with_photo, media_url="https://x/1.jpg", order=1)
        stub(listing_key="5", listing_id="M5", category_type=Property.PRE_CONN)
        ids = set(incomplete_listings().values_list("id", flat=True))
        self.assertEqual(ids, {never_full.id, lost.id})


@patch(NO_ENRICH, return_value=0)
class RefetchTests(TestCase):
    @patch(FETCH, return_value=([FULL_ROW], 1))
    def test_stub_gets_its_full_record_and_photos(self, fetch, _enrich):
        row = stub(modification_timestamp=parse_datetime("2026-12-08T10:00:00Z"))
        result = refetch_ddf_listings({}, [("30580405", "40882677")])
        self.assertEqual(
            result,
            {"requested": 1, "returned": 1, "written": 1, "removed": 0},
        )
        self.assertIn("ListingKey eq '30580405'", fetch.call_args.kwargs["filter_expression"])
        row.refresh_from_db()
        # Same timestamp/price/status: the fast path is skipped for repairs.
        self.assertEqual(row.public_remarks, "Bright family home.")
        self.assertEqual(row.photos_count, 2)
        self.assertEqual(row.media.count(), 2)
        self.assertEqual(Property.objects.filter(listing_id="40882677").count(), 1)

    @patch(
        FETCH,
        return_value=(
            [{
                **FULL_ROW,
                "PropertySubType": "Agriculture",
                "Media": [
                    {"MediaURL": "https://ddfcdn.realtor.ca/a.jpg", "Order": 1, "PreferredPhotoYN": True},
                ],
            }],
            1,
        ),
    )
    def test_agriculture_stub_is_removed_not_written(self, fetch, _enrich):
        row = stub(property_sub_type="Agriculture")
        result = refetch_ddf_listings({}, [("30580405", "40857490")])
        self.assertEqual(result["written"], 0)
        self.assertEqual(result["removed"], 1)
        self.assertFalse(Property.objects.filter(id=row.id).exists())
        fetch.assert_called_once()

    @patch(FETCH, return_value=([], 1))
    def test_mls_keyed_rows_are_looked_up_by_listing_id(self, fetch, _enrich):
        refetch_ddf_listings({}, [("C14130898", "C14130898"), ("30580405", "")])
        expression = fetch.call_args.kwargs["filter_expression"]
        self.assertIn("ListingId eq 'C14130898'", expression)
        self.assertNotIn("ListingKey eq 'C14130898'", expression)
        self.assertIn("ListingKey eq '30580405'", expression)


@patch(NO_ENRICH, return_value=0)
@patch("mls.services.ddf.open_house_cache.set_cached_open_houses", side_effect=lambda rows: len(rows))
@patch("mls.services.ddf.open_house_cache.fetch_all_open_houses", return_value=([OPEN_HOUSE], 1))
class OpenHouseParentRepairTests(TestCase):
    def refresh(self):
        from mls.services.ddf.open_house_cache import refresh_open_house_cache

        return refresh_open_house_cache(headers={})

    @patch(FETCH, return_value=([FULL_ROW], 1))
    def test_missing_parent_is_created_from_the_full_record(self, _fetch, *_):
        result = self.refresh()
        prop = Property.objects.get(listing_key="30580405")
        self.assertEqual(prop.media.count(), 2)
        self.assertEqual(prop.public_remarks, "Bright family home.")
        self.assertEqual(result["properties_upserted"], 1)
        self.assertEqual(OpenHouse.objects.get().property_id, prop.id)

    @patch(FETCH, return_value=([FULL_ROW], 1))
    def test_existing_stub_parent_is_repaired(self, fetch, *_):
        row = stub()
        self.refresh()
        fetch.assert_called_once()
        row.refresh_from_db()
        self.assertEqual(row.media.count(), 2)
        self.assertEqual(OpenHouse.objects.get().property_id, row.id)

    @patch(FETCH)
    def test_complete_parent_is_not_downloaded_again(self, fetch, *_):
        row = stub(photos_count=1)
        Media.objects.create(property=row, media_url="https://x/1.jpg", order=1)
        self.refresh()
        fetch.assert_not_called()
        self.assertEqual(OpenHouse.objects.get().property_id, row.id)


class RepairCommandTests(TestCase):
    @patch(FETCH)
    def test_dry_run_reports_without_downloading(self, fetch):
        stub()
        out = io.StringIO()
        call_command("repair_ddf_listings", stdout=out)
        fetch.assert_not_called()
        self.assertIn("Active DDF listings without photos: 1", out.getvalue())
        self.assertIn("Dry run", out.getvalue())

    @patch(NO_ENRICH, return_value=0)
    @patch("mls.management.commands.repair_ddf_listings.get_access_token", return_value="t")
    @patch(FETCH, return_value=([FULL_ROW], 1))
    def test_apply_repairs_the_listing(self, _fetch, _token, _enrich):
        row = stub()
        out = io.StringIO()
        call_command("repair_ddf_listings", apply=True, stdout=out)
        row.refresh_from_db()
        self.assertEqual(row.media.count(), 2)
        self.assertIn("Still without photos: 0", out.getvalue())
