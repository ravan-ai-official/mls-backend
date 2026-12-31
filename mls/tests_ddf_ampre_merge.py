"""
DDF-primary / AMPRE-fill merge, duplicate prevention, open-house time zone.

Fixtures are trimmed from the real feeds for MLS W14235618 (222 Albright Rd,
Brampton) on 2026-12-06: DDF ListingKey 30572504, AMPRE ListingKey W14235618.
"""
import io
from datetime import date, time, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from mls.management.commands.sync_ddf_properties import Command as DdfCommand
from mls.models import Media, OpenHouse, Property, UserFavorite
from mls.serializers import PropertySerializer, listing_today
from mls.services.ddf.mapper import build_full_address, format_postal_code
from mls.services.listing_merge import apply_primary, apply_supplement, enrich_from_ampre
from mls.services.listing_refresh import map_ampre_row, parse_living_area_range

AMPRE_ROW = {
    "ListingKey": "W14235618",
    "ListingId": "W14235618",
    "StandardStatus": "Active",
    "ListPrice": 650000.0,
    "OriginalListPrice": 650000.0,
    "UnparsedAddress": "222 Albright Road, Brampton, ON L6X 5E7",
    "City": "Brampton",
    "PropertySubType": "Att/Row/Townhouse",
    "ArchitecturalStyle": ["2-Storey"],
    "KitchensTotal": 1,
    "HeatType": "Forced Air",
    "HeatSource": "Gas",
    "LivingAreaRange": "1500-2000",
    "LotWidth": 19.69,
    "LotDepth": 129.95,
    "LotSizeUnits": "Feet",
    "RoomsAboveGrade": 8,
    "RoomsBelowGrade": 2,
    "DenFamilyroomYN": True,
    "CoveredSpaces": 1.0,
    "ParkingSpaces": 3,
    "GarageType": "Attached",
    "RentalItems": "Hot Water Tank",
    "PossessionType": "Flexible",
    "PossessionDetails": "TBA",
    "Water": "Municipal",
    "ListOfficeName": "RE/MAX REALTY SPECIALISTS INC.",
    "OriginatingSystemName": "Toronto Regional Real Estate Board",
    "ListAOR": "Toronto",
    "TaxYear": 2025,
    "StreetNumber": "222",
    "StreetName": "Albright",
    "StreetSuffix": "Road",
    "WashroomsType1": 1,
    "WashroomsType1Pcs": 2,
    "WashroomsType1Level": "Main",
    "WashroomsType2": 1,
    "WashroomsType2Pcs": 4,
    "WashroomsType2Level": "Second",
    "WashroomsType3": 1,
    "WashroomsType3Pcs": 3,
    "WashroomsType3Level": "Second",
    "WashroomsType4": 1,
    "WashroomsType4Pcs": 3,
    "WashroomsType4Level": "Basement",
    "ModificationTimestamp": "2026-12-05T15:25:39Z",
}

DDF_ROW = {
    "ListingKey": "30572504",
    "ListingId": "W14235618",
    "StandardStatus": "Active",
    "PropertySubType": "Single Family",
    "StructureType": ["Row / Townhouse"],
    "ListPrice": 650000,
    "UnparsedAddress": "222 ALBRIGHT ROAD",
    "StreetNumber": "222",
    "StreetName": "Albright",
    "StreetSuffix": "Road",
    "City": "Brampton (Fletcher's Creek Village)",
    "StateOrProvince": "Ontario",
    "PostalCode": "L6X5E7",
    "Heating": ["Forced air", "Natural gas"],
    "Stories": 2.0,
    "LivingAreaMinimum": 1500,
    "LivingAreaMaximum": 2000,
    "BathroomsPartial": 1,
    "BathroomsTotalInteger": 4,
    "CommonInterest": "Freehold",
    "ModificationTimestamp": "2026-12-06T05:45:43.86Z",
    "OriginatingSystemName": "Toronto Regional Real Estate Board",
}


class AmpreMappingTests(SimpleTestCase):
    def test_trreb_specific_fields_are_mapped(self):
        mapped = map_ampre_row(AMPRE_ROW)
        self.assertEqual(mapped["kitchens"], 1)
        self.assertEqual(mapped["heating"], "Forced Air, Gas")
        self.assertEqual(mapped["living_area_minimum"], Decimal("1500"))
        self.assertEqual(mapped["living_area_maximum"], Decimal("2000"))
        self.assertEqual(mapped["lot_size_dimensions"], "19.69 x 129.95 ft")
        self.assertEqual(mapped["frontage_length_numeric"], Decimal("19.69"))
        self.assertEqual(mapped["rooms_total"], 10)
        self.assertIs(mapped["family_room_yn"], True)
        self.assertEqual(mapped["garages"], 1)
        self.assertEqual(mapped["open_parking_spaces"], 3)
        self.assertEqual(mapped["other_equipment"], "Hot Water Tank")
        self.assertEqual(mapped["possession"], "Flexible · TBA")
        self.assertEqual(mapped["water_source"], "Municipal")
        self.assertEqual(mapped["tax_year"], 2025)
        self.assertEqual(mapped["origin_system_name"], "Toronto Regional Real Estate Board")
        self.assertEqual(mapped["list_aor"], "Toronto")
        self.assertEqual(
            mapped["washrooms_json"],
            [
                {"count": 1, "pieces": 2, "level": "Main"},
                {"count": 1, "pieces": 4, "level": "Second"},
                {"count": 1, "pieces": 3, "level": "Second"},
                {"count": 1, "pieces": 3, "level": "Basement"},
            ],
        )

    def test_ampre_defaults_data_source_when_board_fields_omitted(self):
        mapped = map_ampre_row(
            {k: v for k, v in AMPRE_ROW.items() if k not in ("OriginatingSystemName", "ListAOR")}
        )
        self.assertEqual(mapped["origin_system_name"], "Toronto Regional Real Estate Board")
        self.assertIsNone(mapped["list_aor"])

    def test_living_area_range_variants(self):
        self.assertEqual(parse_living_area_range("700-1100"), (Decimal("700"), Decimal("1100")))
        self.assertEqual(parse_living_area_range("< 700"), (None, Decimal("700")))
        self.assertEqual(parse_living_area_range("5000+"), (Decimal("5000"), None))
        self.assertEqual(parse_living_area_range(None), (None, None))

    def test_approximate_age_band_is_not_turned_into_a_year(self):
        mapped = map_ampre_row({**AMPRE_ROW, "ApproximateAge": "6-15"})
        self.assertIsNone(mapped["year_built"])

    def test_approximate_age_band_is_kept_as_the_board_writes_it(self):
        self.assertEqual(map_ampre_row({**AMPRE_ROW, "ApproximateAge": "6-15"})["approximate_age"], "6-15")
        self.assertEqual(map_ampre_row({**AMPRE_ROW, "ApproximateAge": "New"})["approximate_age"], "New")
        self.assertIsNone(map_ampre_row({**AMPRE_ROW, "ApproximateAge": None})["approximate_age"])


class DdfAddressTests(SimpleTestCase):
    def test_full_address_from_parts(self):
        self.assertEqual(
            build_full_address(DDF_ROW),
            "222 Albright Road, Brampton, ON L6X 5E7",
        )

    def test_unit_and_upper_case_street(self):
        row = {**DDF_ROW, "UnitNumber": "1203", "StreetName": "YORK", "StreetSuffix": "Street"}
        self.assertTrue(build_full_address(row).startswith("1203-222 York Street, Brampton"))

    def test_postal_code(self):
        self.assertEqual(format_postal_code("l6x5e7"), "L6X 5E7")
        self.assertEqual(format_postal_code("90210"), "90210")


class MergeRuleTests(SimpleTestCase):
    def test_primary_never_blanks(self):
        prop = Property(listing_key="K", list_office_name="Office", kitchens=2)
        changed = apply_primary(prop, {"list_office_name": "", "kitchens": None, "heating": "Gas"})
        self.assertEqual(changed, ["heating"])
        self.assertEqual(prop.list_office_name, "Office")
        self.assertEqual(prop.kitchens, 2)

    def test_supplement_fills_gaps_and_prefers_trreb_facts_only(self):
        prop = Property(listing_key="K", heating="Forced air", architectural_style="", kitchens=None)
        apply_supplement(
            prop,
            {"heating": "Forced Air, Gas", "architectural_style": "2-Storey", "kitchens": 1,
             "standard_status": "Closed", "list_price": Decimal("1")},
        )
        self.assertEqual(prop.heating, "Forced air")  # DDF value kept
        self.assertEqual(prop.architectural_style, "2-Storey")
        self.assertEqual(prop.kitchens, 1)
        self.assertIsNone(prop.standard_status)  # never changed by enrichment
        self.assertIsNone(prop.list_price)


class DdfSyncMergeTests(TestCase):
    def setUp(self):
        # Row AMPRE wrote first, stored under the MLS number.
        self.row = Property.objects.create(
            listing_key="W14235618",
            listing_id="W14235618",
            category_type=Property.DDF,
            standard_status="Active",
            list_price=Decimal("650000"),
            kitchens=1,
            list_office_name="RE/MAX REALTY SPECIALISTS INC.",
        )
        Media.objects.create(property=self.row, media_url="https://img/1.jpg", order=1)

    def test_ddf_updates_the_mls_keyed_row_instead_of_duplicating(self):
        DdfCommand().process_batch([DDF_ROW])
        self.assertEqual(Property.objects.filter(listing_id="W14235618").count(), 1)
        self.row.refresh_from_db()
        self.assertEqual(self.row.listing_key, "W14235618")
        self.assertEqual(self.row.heating, "Forced air, Natural gas")
        self.assertEqual(self.row.stories, 2)
        self.assertEqual(self.row.living_area_minimum, Decimal("1500"))
        self.assertEqual(self.row.unparsed_address, "222 Albright Road, Brampton, ON L6X 5E7")
        self.assertEqual(self.row.postal_code, "L6X 5E7")
        self.assertEqual(self.row.origin_system_name, "Toronto Regional Real Estate Board")
        # AMPRE-only facts survive a DDF write that lacks them.
        self.assertEqual(self.row.kitchens, 1)
        self.assertEqual(self.row.list_office_name, "RE/MAX REALTY SPECIALISTS INC.")
        # DDF sent no photos, so AMPRE's are kept.
        self.assertEqual(self.row.media.count(), 1)

    def test_co_ownership_replaces_the_ddf_freehold_and_stays(self):
        """C14122268: "Freehold" on DDF, a Co-Ownership Apartment on TRREB."""
        Property.objects.filter(pk=self.row.pk).update(common_interest="Freehold")
        co_owned = {"W14235618": {**AMPRE_ROW, "PropertySubType": "Co-Ownership Apartment"}}
        with patch("mls.services.listing_merge.fetch_ampre_rows", return_value=co_owned):
            enrich_from_ampre([Property.objects.get(pk=self.row.pk)])
        self.row.refresh_from_db()
        self.assertEqual(self.row.common_interest, "Undivided Co-ownership")

        DdfCommand().process_batch([{**DDF_ROW, "CommonInterest": "Freehold"}])
        self.row.refresh_from_db()
        self.assertEqual(self.row.common_interest, "Undivided Co-ownership")

        Property.objects.filter(pk=self.row.pk).update(common_interest="Leasehold")
        with patch("mls.services.listing_merge.fetch_ampre_rows", return_value=co_owned):
            enrich_from_ampre([Property.objects.get(pk=self.row.pk)])
        self.row.refresh_from_db()
        self.assertEqual(self.row.common_interest, "Leasehold")

    def test_other_homes_keep_the_ownership_ddf_gives(self):
        self.assertNotIn("common_interest", map_ampre_row(AMPRE_ROW))

    @patch("mls.services.ampre_client.fetch_property_page", return_value=[AMPRE_ROW])
    def test_enrich_fills_trreb_facts_without_touching_status(self, _fetch):
        ddf_only = Property.objects.create(
            listing_key="30000001",
            listing_id="W14235618X",
            category_type=Property.DDF,
            standard_status="Active",
            list_price=Decimal("700000"),
        )
        # Pretend AMPRE answers for this MLS number.
        with patch(
            "mls.services.listing_merge.fetch_ampre_rows",
            return_value={"W14235618X": AMPRE_ROW},
        ):
            self.assertEqual(enrich_from_ampre([ddf_only]), 1)
        ddf_only.refresh_from_db()
        self.assertEqual(ddf_only.kitchens, 1)
        self.assertEqual(ddf_only.other_equipment, "Hot Water Tank")
        self.assertEqual(len(ddf_only.washrooms_json), 4)
        self.assertEqual(ddf_only.list_price, Decimal("700000"))
        self.assertEqual(ddf_only.standard_status, "Active")


class OpenHouseTimeZoneTests(TestCase):
    def test_ddf_wall_clock_time_is_toronto_not_utc(self):
        prop = Property.objects.create(listing_key="W1", category_type=Property.DDF)
        day = listing_today() + timedelta(days=1)
        OpenHouse.objects.create(
            property=prop,
            open_house_key="OH-TZ",
            date=day,
            start_time=time(13, 30),
            end_time=time(15, 30),
        )
        data = PropertySerializer(prop).data["next_open_house"]
        self.assertTrue(data["start"].startswith(f"{day.isoformat()}T13:30:00"))
        self.assertTrue(data["start"].endswith(("-05:00", "-04:00")))
        self.assertTrue(data["end"].startswith(f"{day.isoformat()}T15:30:00"))


class OpenHouseParentTests(TestCase):
    def test_open_house_attaches_to_mls_keyed_row(self):
        from mls.services.ddf.open_house_cache import _parents_by_ddf_key

        row = Property.objects.create(
            listing_key="W14235618", listing_id="W14235618", category_type=Property.DDF
        )
        parents = _parents_by_ddf_key(
            [{"ListingKey": "30572504", "ListingId": "W14235618", "OpenHouseKey": "OH"}]
        )
        self.assertEqual(parents["30572504"].pk, row.pk)


class DedupeTests(TestCase):
    def test_duplicates_fold_into_the_ddf_keyed_row(self):
        from django.core.management import call_command

        user = get_user_model().objects.create_user(email="u1@example.com", password="x")
        ddf = Property.objects.create(
            listing_key="30572504", listing_id="W14235618", category_type=Property.DDF,
            heating="Forced air", standard_status="Active",
        )
        ampre = Property.objects.create(
            listing_key="W14235618", listing_id="W14235618", category_type=Property.DDF,
            kitchens=1, list_office_name="RE/MAX", standard_status="Active",
        )
        OpenHouse.objects.create(property=ampre, open_house_key="OH-D", date=date(2030, 1, 1))
        UserFavorite.objects.create(user=user, property_key="W14235618")

        call_command("dedupe_listings", apply=True, stdout=io.StringIO())

        self.assertFalse(Property.objects.filter(pk=ampre.pk).exists())
        ddf.refresh_from_db()
        self.assertEqual(ddf.kitchens, 1)
        self.assertEqual(ddf.list_office_name, "RE/MAX")
        self.assertEqual(ddf.heating, "Forced air")
        self.assertEqual(OpenHouse.objects.get(open_house_key="OH-D").property_id, ddf.pk)
        self.assertTrue(UserFavorite.objects.filter(user=user, property_key="30572504").exists())
