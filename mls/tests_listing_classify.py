from decimal import Decimal

from django.test import SimpleTestCase

from mls.services.listing_classify import (
    classify_home_type,
    classify_storeys,
    classify_transaction,
    classify_unit_floor,
    classify_values,
    floor_bucket,
    storeys_from_style,
    transaction_from_ampre,
)


class TransactionTests(SimpleTestCase):
    def test_ddf_rental_without_price(self):
        self.assertEqual(classify_transaction(total_actual_rent=2500), "rent")

    def test_income_property_for_sale_is_sale(self):
        self.assertEqual(classify_transaction(list_price=1_200_000, total_actual_rent=6000), "sale")

    def test_zero_rent_fields_are_sale(self):
        self.assertEqual(classify_transaction(list_price=650_000, lease_amount=0, total_actual_rent=0), "sale")

    def test_monthly_rent_in_price_field(self):
        self.assertEqual(classify_transaction(list_price=2800), "rent")

    def test_leased_status_is_rent(self):
        self.assertEqual(classify_transaction(list_price=3000, standard_status="Leased"), "rent")

    def test_ampre_value_kept_without_amounts(self):
        self.assertEqual(classify_transaction(current="rent"), "rent")
        self.assertEqual(classify_transaction(), "sale")

    def test_placeholder_price_is_sale(self):
        """C13534956: a bungalow for sale listed at $1 price and $1 lease."""
        self.assertEqual(classify_transaction(list_price=1, lease_amount=1, current="rent"), "sale")
        self.assertEqual(classify_transaction(list_price=1), "sale")
        self.assertEqual(classify_transaction(list_price="1.00", lease_amount="1.00"), "sale")

    def test_placeholder_rent_with_real_price(self):
        self.assertEqual(classify_transaction(list_price=899_000, lease_amount=1), "sale")
        self.assertEqual(classify_transaction(list_price=2400, lease_amount=1), "rent")

    def test_placeholder_lease_cleared_on_sale(self):
        from types import SimpleNamespace

        from mls.services.listing_classify import classify_property

        prop = SimpleNamespace(
            structure_type="House", property_sub_type="Single Family", architectural_style=None,
            property_attached_yn=False, stories=1, storeys=None, unit_number=None,
            unparsed_address="203 GODDARD STREET", list_price=Decimal("1.00"),
            lease_amount=Decimal("1.00"), total_actual_rent=None, standard_status="Active",
            txn_type="rent", home_type="detached", storeys_label="1", unit_floor=None,
            is_penthouse=False,
        )
        changed = classify_property(prop)
        self.assertEqual(prop.txn_type, "sale")
        self.assertIsNone(prop.lease_amount)
        self.assertIn("txn_type", changed)
        self.assertIn("lease_amount", changed)

    def test_ampre_transaction_type(self):
        self.assertEqual(transaction_from_ampre("For Lease"), "rent")
        self.assertEqual(transaction_from_ampre("For Sale"), "sale")
        self.assertEqual(transaction_from_ampre("For Sale or Lease"), "sale")
        self.assertIsNone(transaction_from_ampre(""))


class HomeTypeTests(SimpleTestCase):
    def test_ddf_structure(self):
        self.assertEqual(classify_home_type(structure_type="House", property_attached_yn=False), "detached")
        self.assertEqual(classify_home_type(structure_type="House", property_attached_yn=True), "semi")
        self.assertEqual(classify_home_type(structure_type="Apartment"), "condo")
        self.assertEqual(classify_home_type(structure_type="Row / Townhouse"), "townhouse")

    def test_trreb_sub_types(self):
        self.assertEqual(classify_home_type(property_sub_type="Condo Apartment"), "condo")
        self.assertEqual(classify_home_type(property_sub_type="Condo Townhouse"), "townhouse")
        self.assertEqual(classify_home_type(property_sub_type="Att/Row/Townhouse"), "townhouse")
        self.assertEqual(classify_home_type(property_sub_type="Semi-Detached"), "semi")
        self.assertEqual(classify_home_type(property_sub_type="Detached"), "detached")
        self.assertEqual(classify_home_type(property_sub_type="Vacant Land"), "land")

    def test_former_other_rows(self):
        """The (structure, sub-type) pairs that used to land in "other" on prod."""
        cases = {
            (None, "Vacant Land"): "land",
            ("No Building", "Vacant Land"): "land",
            (None, "Agriculture"): "land",
            (None, "Retail"): "commercial",
            ("Offices", "Office"): "commercial",
            (None, "Business"): "commercial",
            ("Retail", "Retail"): "commercial",
            ("Residential Commercial Mix", "Retail"): "commercial",
            ("Residential Commercial Mix", "Single Family"): "commercial",
            (None, "Industrial"): "commercial",
            (None, "Sale Of Business"): "commercial",
            (None, "Commercial Retail"): "commercial",
            ("Parking", "Parking"): "commercial",
            ("Other", "Multi-family"): "multiplex",
            ("Duplex", "Multi-family"): "multiplex",
            ("Triplex", "Multi-family"): "multiplex",
            ("Fourplex", "Multi-family"): "multiplex",
            ("Multi-Family", "Multi-family"): "multiplex",
            ("Other", "Single Family"): "detached",
            (None, "Single Family"): "detached",
            ("Modular", "Single Family"): "other",
            ("Mobile Home", "Single Family"): "other",
        }
        for (structure, sub), expected in cases.items():
            with self.subTest(structure=structure, sub=sub):
                self.assertEqual(classify_home_type(structure_type=structure, property_sub_type=sub), expected)

    def test_trreb_multiplex_and_attached_single_family(self):
        self.assertEqual(classify_home_type(property_sub_type="Duplex"), "multiplex")
        self.assertEqual(classify_home_type(property_sub_type="Triplex"), "multiplex")
        self.assertEqual(classify_home_type(property_sub_type="Farm"), "land")
        self.assertEqual(
            classify_home_type(property_sub_type="Single Family", property_attached_yn=True), "semi"
        )

    def test_condo_owned_single_family_is_not_assumed_detached(self):
        """DDF files apartments, townhouses and lockers as "Single Family"."""
        cases = [
            ("", "409-4006 Kilmer Drive", "Beautifully maintained 2-bedroom condo with a detached garage", "condo"),
            ("Other", "31-515 Skyline Avenue", "Exceptional home with a finished basement", "condo"),
            (None, "17 New Port Way", "Refurbished 2-storey semi-detached home", "semi"),
            (None, "2195 Stonehenge Crescent", "Updated end-unit townhome near detached homes", "townhouse"),
            (None, "20-10 Greenbrook Drive", "This detached bungalow in a peaceful court", "detached"),
            ("House", "704-515 Riverside Drive", "Views from this beautiful condo", "condo"),
            ("House", "233-2025 Meadowgate Boulevard", "This detached corner condo offers space", "detached"),
            ("House", "23 North Pointe Drive", "This 2+1 bedroom brick bungalow", "detached"),
            ("House", "26-383 Daventry Way", "Welcome to Kilworth Heights", "detached"),
        ]
        for structure, address, remarks, expected in cases:
            with self.subTest(address=address):
                self.assertEqual(
                    classify_home_type(
                        structure_type=structure, property_sub_type="Single Family",
                        common_interest="Condo/Strata", unparsed_address=address,
                        public_remarks=remarks, bedrooms_total=2,
                    ),
                    expected,
                )
        for address, remarks in [
            ("Locker 148-15 Fort York Boulevard", "Short of storage space"),
            ("C-68-2221 Yonge Street", "Bicycle/Storage unit for sale"),
        ]:
            self.assertEqual(
                classify_home_type(
                    property_sub_type="Single Family", common_interest="Condo/Strata",
                    unparsed_address=address, public_remarks=remarks,
                ),
                "other",
            )
        # A studio with no bedroom count is still a home.
        for remarks, baths in [("Bright Studio suite, locker included", 0), ("Live above it all. Parking available", 1)]:
            self.assertEqual(
                classify_home_type(
                    property_sub_type="Single Family", common_interest="Condo/Strata",
                    unparsed_address="413-6 Flavelle Trail South", public_remarks=remarks,
                    bedrooms_total=0, bathrooms_total=baths,
                ),
                "condo",
            )
        # Freehold is unchanged.
        self.assertEqual(classify_home_type(property_sub_type="Single Family", common_interest="Freehold"), "detached")

    def test_condo_and_townhouse_win(self):
        self.assertEqual(classify_home_type(structure_type="Apartment", property_sub_type="Multi-family"), "condo")
        self.assertEqual(classify_home_type(structure_type="Row / Townhouse", property_sub_type="Retail"), "townhouse")


class StoreysTests(SimpleTestCase):
    def test_styles(self):
        self.assertEqual(storeys_from_style("2-Storey"), (Decimal("2"), "2"))
        self.assertEqual(storeys_from_style("1 1/2 Storey"), (Decimal("1.5"), "1.5"))
        self.assertEqual(storeys_from_style("2 1/2 Storey"), (Decimal("2.5"), "2.5"))
        self.assertEqual(storeys_from_style("3-Storey"), (Decimal("3"), "3+"))
        self.assertEqual(storeys_from_style("Bungalow"), (Decimal("1"), "1"))
        self.assertEqual(storeys_from_style("Bungalow-Raised"), (Decimal("1"), "1"))
        self.assertEqual(storeys_from_style("Bungaloft"), (Decimal("1.5"), "1.5"))
        self.assertEqual(storeys_from_style("Backsplit 4"), (None, "split"))
        self.assertEqual(storeys_from_style("Apartment"), (None, None))

    def test_ddf_number(self):
        self.assertEqual(classify_storeys(stories=Decimal("1.5")), (Decimal("1.5"), "1.5"))
        self.assertEqual(classify_storeys(stories=2), (Decimal("2"), "2"))
        self.assertEqual(classify_storeys(stories=4), (Decimal("4"), "3+"))
        self.assertEqual(classify_storeys(stories=40), (None, None))  # a building, not a house

    def test_condo_has_no_storeys(self):
        self.assertEqual(classify_storeys(stories=2, home_type="condo"), (None, None))


class UnitFloorTests(SimpleTestCase):
    def test_numbers(self):
        self.assertEqual(classify_unit_floor("1504"), (15, False))
        self.assertEqual(classify_unit_floor("803"), (8, False))
        self.assertEqual(classify_unit_floor("#2210"), (22, False))
        self.assertEqual(classify_unit_floor("Unit 905"), (9, False))
        self.assertEqual(classify_unit_floor("1203A"), (12, False))

    def test_unknown(self):
        self.assertEqual(classify_unit_floor("12"), (None, False))
        self.assertEqual(classify_unit_floor("TH5"), (None, False))
        self.assertEqual(classify_unit_floor("G01"), (None, False))
        self.assertEqual(classify_unit_floor("007"), (None, False))
        self.assertEqual(classify_unit_floor(""), (None, False))

    def test_penthouse(self):
        self.assertEqual(classify_unit_floor("PH3"), (None, True))
        self.assertEqual(classify_unit_floor("LPH02"), (None, True))
        self.assertEqual(classify_unit_floor("UPH 5"), (None, True))

    def test_from_address(self):
        self.assertEqual(classify_unit_floor(None, "1504-100 Queen St W, Toronto"), (15, False))

    def test_buckets(self):
        self.assertEqual(floor_bucket(3), "1-5")
        self.assertEqual(floor_bucket(15), "11-20")
        self.assertEqual(floor_bucket(45), "31+")
        self.assertEqual(floor_bucket(None, True), "ph")
        self.assertIsNone(floor_bucket(None))


class ClassifyValuesTests(SimpleTestCase):
    def test_condo(self):
        values = classify_values(
            {"structure_type": "Apartment", "unit_number": "1504", "list_price": 650000, "stories": 30}
        )
        self.assertEqual(values["home_type"], "condo")
        self.assertEqual(values["unit_floor"], 15)
        self.assertIsNone(values["storeys"])
        self.assertEqual(values["txn_type"], "sale")

    def test_house(self):
        values = classify_values(
            {"property_sub_type": "Detached", "architectural_style": "2-Storey", "list_price": 1_500_000}
        )
        self.assertEqual(values["home_type"], "detached")
        self.assertEqual(values["storeys_label"], "2")
        self.assertIsNone(values["unit_floor"])
