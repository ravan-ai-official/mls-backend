from decimal import Decimal

from django.http import QueryDict
from django.test import SimpleTestCase, TestCase

from mls.models import Property
from mls.services.listing_search import (
    _build_listing_facets,
    as_params,
    property_type_facet,
    scoped,
    search_queryset,
    visible_groups,
)
from mls.services.property_types import group_of_label, parse_home_type, token_for
from mls.services.valuation.geocode import approximate_location


class PropertyTypeValueTests(SimpleTestCase):
    def test_groups_of_board_types(self):
        for label, group in {
            "Detached": "detached",
            "Detached Condo": "detached",
            "Semi-Detached Condo": "semi",
            "Att/Row/Townhouse": "townhouse",
            "Condo Townhouse": "townhouse",
            "Condo Apartment": "condo",
            "Common Element Condo": "condo",
            "Fourplex": "multiplex",
            "Vacant Land Condo": "land",
            "Sale Of Business": "commercial",
            "Store W Apt/Office": "commercial",
            "Modular Home": "other",
            "Lower Level": "other",
            "Something New": "other",
        }.items():
            with self.subTest(label=label):
                self.assertEqual(group_of_label(label), group)

    def test_parse(self):
        self.assertEqual(parse_home_type(" Detached "), "detached")
        self.assertEqual(parse_home_type("other.Modular Home"), "other.Modular Home")
        # The group is ours to decide, whatever the link says.
        self.assertEqual(parse_home_type("detached.Modular Home"), "other.Modular Home")
        for bad in ("", "castle", "castle.Detached", "detached.", "x" * 200, "other." + "x" * 101):
            self.assertIsNone(parse_home_type(bad), bad)

    def test_a_type_shows_the_filters_of_its_group(self):
        self.assertIn("unit_floor", visible_groups(["condo.Condo Apartment"]))
        self.assertNotIn("storeys", visible_groups(["condo.Condo Apartment"]))
        from django.db.models import Q

        floor = Q(unit_floor__gte=20)
        self.assertIsNone(scoped(floor, "unit_floor", ["detached.Detached"]))
        self.assertIs(scoped(floor, "unit_floor", ["condo.Condo Apartment"]), floor)


class PropertyTypeSearchTests(TestCase):
    ROWS = (
        # key, home_type, board type, structure, ownership
        ("A1", "detached", "Detached", "House", "Freehold"),
        ("A2", "detached", None, "House", "Freehold"),
        ("A3", "other", "Modular Home", "Modular", "Freehold"),
        ("A4", "detached", "Modular Home", "Modular", "Freehold"),  # not re-classified yet
        ("A5", "other", None, "Modular", "Freehold"),
        ("A6", "detached", "Lower Level", "House", "Freehold"),
        ("A7", "condo", "Condo Apartment", "Apartment", "Condo/Strata"),
        ("A8", "condo", "", "Apartment", "Condo/Strata"),
        ("A9", "townhouse", None, "Row / Townhouse", "Condo/Strata"),
        ("B1", "townhouse", None, "Row / Townhouse", None),
        ("B2", "multiplex", None, "Duplex", "Freehold"),
        ("B3", "multiplex", None, None, "Freehold"),
        ("B4", "commercial", None, "Offices", None),
        ("B5", "commercial", "Office", None, None),
        ("B6", "other", None, None, None),
        ("B7", "other", None, "Mobile Home", None),
        ("B8", "land", None, None, None),
        ("B9", "other", "Houseboat", None, None),  # a type the board just added
    )

    @classmethod
    def setUpTestData(cls):
        Property.objects.bulk_create(
            Property(
                listing_key=key, listing_id=key, home_type=home_type, board_property_type=board,
                structure_type=structure, common_interest=ownership, standard_status="Active",
                txn_type="sale", list_price=Decimal("500000"), storeys_label="2",
            )
            for key, home_type, board, structure, ownership in cls.ROWS
        )

    def keys(self, home_type=None, **extra):
        query = QueryDict(mutable=True)
        query["transaction_type"] = "sale"
        if home_type:
            query.setlist("home_type", [home_type] if isinstance(home_type, str) else home_type)
        for name, value in extra.items():
            query[name] = value
        qs, _ = search_queryset(query, allow_delisted=False)
        return sorted(qs.values_list("listing_key", flat=True))

    def facets(self, query="transaction_type=sale"):
        return _build_listing_facets(as_params(QueryDict(query)), allow_delisted=False, can_view_sold=False)

    def test_detached_has_no_modular_homes_or_basement_units(self):
        self.assertEqual(self.keys("detached.Detached"), ["A1", "A2"])
        self.assertEqual(self.keys("detached"), ["A1", "A2"])
        self.assertEqual(self.keys("other.Modular Home"), ["A3", "A4", "A5"])

    def test_every_listing_is_in_exactly_one_option_and_counts_match(self):
        options = self.facets()["property_types"]
        found = []
        for option in options:
            keys = self.keys(option["value"])
            self.assertEqual(len(keys), option["count"], option)
            found += keys
        self.assertEqual(sorted(found), sorted(row[0] for row in self.ROWS))
        self.assertIn(
            {"value": "other.Houseboat", "label": "Houseboat", "group": "other", "count": 1}, options
        )

    def test_the_quick_list_is_the_same_whatever_is_picked(self):
        from django.core.cache import cache

        cache.clear()
        for query in ("transaction_type=sale", "transaction_type=sale&home_type=land.Farm&lot_acres=0-1"):
            types = property_type_facet(QueryDict(query), allow_delisted=False, can_view_sold=False)
            self.assertEqual(types["property_types"], self.facets()["property_types"])

    def test_option_counts_of_recent_searches_are_rebuilt_before_they_go_cold(self):
        from django.core.cache import cache

        from mls.services import listing_search as search

        cache.clear()
        flags = {"allow_delisted": False, "can_view_sold": False}
        query = QueryDict("transaction_type=sale&home_type=condo.Condo Apartment&v=2")
        first = search.listing_facets(query, **flags)
        self.assertEqual(search.warm_listing_facets()["fresh"], 1)
        key = next(iter(cache.get(search.FACETS_REGISTRY_KEY)))
        cache.set(key, {"v": {}, "at": 0}, 60)
        self.assertEqual(search.warm_listing_facets()["rebuilt"], 1)
        self.assertEqual(cache.get(key)["v"], first)

    def test_group_counts_match_the_plain_group_filter(self):
        for option in self.facets()["home_type"]:
            self.assertEqual(len(self.keys(option["value"])), option["count"], option)

    def test_several_types_and_all_homes(self):
        self.assertEqual(self.keys(["multiplex.Duplex", "land.Vacant Land"]), ["B2", "B8"])
        self.assertEqual(self.keys(["semi", "multiplex.Duplex"]), ["B2"])
        everything = self.keys()
        self.assertNotIn("B4", everything)
        self.assertEqual(len(everything), len(self.ROWS) - 2)

    def test_counts_follow_a_filter_that_belongs_to_some_types(self):
        Property.objects.filter(listing_key="A2").update(storeys_label="1")
        query = QueryDict(mutable=True)
        query.update({"transaction_type": "sale", "home_type": "detached.Detached", "storeys": "1"})
        options = {
            o["value"]: o["count"]
            for o in _build_listing_facets(as_params(query), allow_delisted=False, can_view_sold=False)["property_types"]
        }
        self.assertEqual(options["detached.Detached"], 1)
        self.assertEqual(self.keys("detached.Detached", storeys="1"), ["A2"])
        self.assertEqual(options[token_for("Condo Apartment")], 2)


class ApproximateLocationTests(TestCase):
    def test_one_misplaced_listing_does_not_move_the_home(self):
        rows = [(f"N{i}", f"M2J 1A{i}", 43.77 + i / 1000, -79.35) for i in range(6)]
        rows.append(("BAD", "M2J 4H1", 43.662, -79.382))
        Property.objects.bulk_create(
            Property(listing_key=key, listing_id=key, postal_code=code, latitude=lat, longitude=lng)
            for key, code, lat, lng in rows
        )
        lat, lng, how = approximate_location("M2J 4H8", "Elsa Vine")
        self.assertEqual(how, "area")
        self.assertAlmostEqual(lat, 43.7725, places=2)
        self.assertAlmostEqual(lng, -79.35, places=2)
