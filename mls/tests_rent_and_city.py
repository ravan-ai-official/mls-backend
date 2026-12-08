"""3032 Hancock Road, Clarington: for sale (E14243320, from DDF, city
"Clarington (Courtice)") and for lease (E14243470, from AMPRE, city
"Clarington", CityRegion "Courtice", rent only in ListPrice). The lease was
missing from "For Rent" results filtered to Clarington (Courtice)."""
from decimal import Decimal

from django.test import TestCase

from mls.models import Property
from mls.services.listing_classify import classify_property
from mls.services.query_helpers import city_match_q


def _home(**fields):
    values = dict(category_type=Property.DDF, standard_status="Active", postal_code="L1E 2M2",
                  unparsed_address="3032 Hancock Road, Clarington, ON L1E 2M2")
    values.update(fields)
    return Property.objects.create(**values)


class CityAndCommunityTests(TestCase):
    def setUp(self):
        self.sale = _home(listing_key="30580189", listing_id="E14243320", city="Clarington (Courtice)",
                          city_region="Courtice", list_price=Decimal("699000"), txn_type="sale")
        self.lease = _home(listing_key="E14243470", listing_id="E14243470", city="Clarington",
                           city_region="Courtice", list_price=Decimal("2700"), txn_type="rent")
        self.elsewhere = _home(listing_key="3", listing_id="E1", city="Clarington",
                               city_region="Bowmanville", list_price=Decimal("2500"), txn_type="rent")
        self.other_city = _home(listing_key="4", listing_id="E2", city="Oshawa (Courtice Line)",
                                city_region="Samac", list_price=Decimal("2600"), txn_type="rent")

    def ids(self, city):
        return set(Property.objects.filter(city_match_q(city)).values_list("listing_id", flat=True))

    def test_city_with_community_matches_both_spellings(self):
        self.assertEqual(self.ids("Clarington (Courtice)"), {"E14243320", "E14243470"})

    def test_the_city_alone_matches_all_its_communities(self):
        self.assertEqual(self.ids("Clarington"), {"E14243320", "E14243470", "E1"})

    def test_a_community_on_its_own_matches_both_spellings(self):
        self.assertEqual(self.ids("Courtice"), {"E14243320", "E14243470"})

    def test_a_city_name_is_not_read_as_a_community(self):
        _home(listing_key="5", listing_id="E3", city="Whitby", city_region="Clarington")
        self.assertNotIn("E3", self.ids("Clarington"))


class RentalRentTests(TestCase):
    def test_an_ampre_rental_gets_its_rent(self):
        lease = Property(listing_key="E14243470", listing_id="E14243470", txn_type="rent",
                         list_price=Decimal("2700"), standard_status="Active")
        changed = classify_property(lease)
        self.assertEqual(lease.lease_amount, Decimal("2700"))
        self.assertIn("lease_amount", changed)

    def test_a_sale_is_left_alone(self):
        sale = Property(listing_key="E14243320", listing_id="E14243320", txn_type="sale",
                        list_price=Decimal("699000"), standard_status="Active")
        classify_property(sale)
        self.assertIsNone(sale.lease_amount)

    def test_an_existing_rent_is_kept(self):
        lease = Property(listing_key="1", txn_type="rent", list_price=Decimal("2700"),
                         lease_amount=Decimal("2650"), standard_status="Active")
        classify_property(lease)
        self.assertEqual(lease.lease_amount, Decimal("2650"))

    def test_the_migration_fills_stored_rentals(self):
        import importlib

        from django.apps import apps as django_apps

        lease = _home(listing_key="E14243470", listing_id="E14243470", city="Clarington",
                      list_price=Decimal("2700"), txn_type="rent")
        sale = _home(listing_key="30580189", listing_id="E14243320", city="Clarington",
                     list_price=Decimal("699000"), txn_type="sale")
        migration = importlib.import_module("mls.migrations.0079_rentals_rent_from_list_price")
        migration.fill_rent(django_apps, None)
        lease.refresh_from_db()
        sale.refresh_from_db()
        self.assertEqual(lease.lease_amount, Decimal("2700"))
        self.assertIsNone(sale.lease_amount)
