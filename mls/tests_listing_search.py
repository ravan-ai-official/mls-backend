from django.http import QueryDict
from django.test import SimpleTestCase

from mls.services.listing_search import (
    FILTER_GROUPS,
    Params,
    SearchParamError,
    has_listing_filters,
    scoped,
    search_queryset,
    selected_home_types,
    storeys_q,
    tab_params,
    unit_floor_q,
    visible_groups,
)
from django.db.models import Q


def sql(params: str, **kwargs) -> str:
    """The WHERE clause only: the SELECT list names every column."""
    qs, _ = search_queryset(QueryDict(params), allow_delisted=False, **kwargs)
    return str(qs.query).partition(" WHERE ")[2]


class ScopedRuleTests(SimpleTestCase):
    floor = Q(unit_floor__gte=20)

    def test_no_type_selected_applies_everywhere(self):
        self.assertIs(scoped(self.floor, "unit_floor", []), self.floor)

    def test_only_matching_type(self):
        self.assertIs(scoped(self.floor, "unit_floor", ["condo"]), self.floor)

    def test_filter_for_unselected_type_does_nothing(self):
        self.assertIsNone(scoped(self.floor, "unit_floor", ["detached"]))

    def test_mixed_types_narrow_only_their_own(self):
        q = str(scoped(self.floor, "unit_floor", ["condo", "detached"]))
        self.assertIn("unit_floor__gte", q)
        self.assertIn("'condo'", q)
        self.assertIn("'detached'", q)


class ParamsTests(SimpleTestCase):
    def test_drop_and_override(self):
        p = Params(QueryDict("a=1&b=2&home_type=condo,detached&home_type=semi"))
        self.assertEqual(p.without(["a"]).get("a"), None)
        self.assertEqual(p.with_values(b="9").get("b"), "9")
        self.assertEqual(selected_home_types(p), ["condo", "detached", "semi"])
        self.assertIn("b", p)
        self.assertNotIn("zzz", p)

    def test_tab_params_drop_price_and_status(self):
        p = tab_params(Params(QueryDict("price_min=500000&status=Active&beds_min=2")), "rent")
        self.assertIsNone(p.get("price_min"))
        self.assertIsNone(p.get("status"))
        self.assertEqual(p.get("transaction_type"), "rent")
        self.assertEqual(p.get("status_group"), "active")
        self.assertEqual(p.get("beds_min"), "2")

    def test_has_listing_filters_ignores_viewport(self):
        self.assertFalse(has_listing_filters(QueryDict("lat_min=1&lat_max=2&lng_min=3&lng_max=4&zoom=10")))
        self.assertTrue(has_listing_filters(QueryDict("home_type=condo")))
        self.assertTrue(has_listing_filters(QueryDict("transaction_type=sale")))


class FilterQTests(SimpleTestCase):
    def test_storeys_labels_and_legacy_range(self):
        self.assertIn("storeys_label__in", str(storeys_q(Params({"storeys": "2,1.5"}))))
        legacy = str(storeys_q(Params({"stories_min": "1.5"})))
        self.assertIn("storeys__gte", legacy)
        self.assertIn("stories__gte", legacy)
        self.assertIsNone(storeys_q(Params({})))

    def test_unit_floor_buckets(self):
        q = str(unit_floor_q(["21-30", "ph"]))
        self.assertIn("unit_floor__gte", q)
        self.assertIn("is_penthouse", q)
        self.assertIsNone(unit_floor_q(["nonsense"]))

    def test_visible_groups(self):
        self.assertNotIn("unit_floor", visible_groups([]))
        self.assertIn("unit_floor", visible_groups(["condo"]))
        self.assertNotIn("storeys", visible_groups(["condo"]))
        self.assertIn("storeys", visible_groups(["detached"]))
        both = visible_groups(["condo", "detached"])
        self.assertIn("storeys", both)
        self.assertIn("unit_floor", both)


class SearchQuerysetTests(SimpleTestCase):
    def test_all_transactions_is_sale_or_rent(self):
        """"All" is the For sale, For rent and Sold tabs together: sales and
        rentals only, without closed rentals, so its count is their sum."""
        where = sql("transaction_type=all&status_group=active&search=123 Main")
        self.assertIn("txn_type\" = sale", where)
        self.assertIn("txn_type\" = rent", where)
        self.assertIn("UPPER(leased)", where)  # closed rentals are excluded
        self.assertIn("txn_type", sql("transaction_type=sale&status_group=active"))

    def test_rent_uses_classified_column(self):
        query = sql("transaction_type=rent")
        self.assertIn("txn_type", query)

    def test_half_storey_is_accepted(self):
        sql("home_type=detached&stories_min=1.5")  # used to be HTTP 400

    def test_bad_number_raises(self):
        with self.assertRaises(SearchParamError):
            sql("price_min=abc")

    def test_condo_floor_filter_ignored_for_detached_search(self):
        self.assertNotIn("unit_floor", sql("home_type=detached&unit_floor=21-30"))

    def test_mixed_types_keep_other_type(self):
        query = sql("home_type=condo&home_type=detached&unit_floor=21-30")
        self.assertIn("unit_floor", query)
        self.assertIn("detached", query)

    def test_skip_group(self):
        self.assertNotIn("bedrooms_total", sql("beds_min=3", skip=["beds"]))
        self.assertIn("bedrooms_total", sql("beds_min=3"))

    def test_garages_use_garage_count(self):
        query = sql("home_type=detached&garages_min=2")
        self.assertIn('"garages"', query)

    def test_duplicates_always_hidden(self):
        self.assertIn("Duplicate", sql(""))

    def test_all_homes_hides_commercial(self):
        excluded = 'NOT ("mls_property"."home_type" IN (commercial)'
        self.assertIn(excluded, sql("transaction_type=sale"))
        self.assertNotIn(excluded, sql("home_type=commercial"))
        self.assertIn('"home_type" IN (commercial)', sql("home_type=commercial"))
        self.assertNotIn(excluded, sql("search=W1234567"))  # MLS number search finds it
        self.assertNotIn(excluded, sql("transaction_type=sale", skip=["home_type"]))

    def test_multiplex_units_and_land_acres(self):
        query = sql("home_type=multiplex&units=2,5%2B")
        self.assertIn("number_of_units_total", query)
        self.assertIn("duplex", query.lower())
        query = sql("home_type=land&lot_acres=1-5")
        self.assertIn("lot_size_area", query)
        self.assertNotIn("lot_size_area", sql("home_type=condo&lot_acres=1-5"))

    def test_every_group_has_params(self):
        for key, group in FILTER_GROUPS.items():
            self.assertTrue(group.params, key)


class MlsNumberSearchTests(SimpleTestCase):
    def test_mls_numbers_use_exact_lookup(self):
        from mls.services.query_helpers import looks_like_mls_number

        for term in ("C12594932", "w1234567", "40712345", "H4201234"):
            self.assertTrue(looks_like_mls_number(term), term)
        for term in ("123 Main St", "M5V 2T6", "Toronto", "12", "1234"):
            self.assertFalse(looks_like_mls_number(term), term)
        where = sql("search=C12594932")
        self.assertIn("listing_id", where)
        self.assertNotIn("public_remarks", where)
        # Text searches match the indexed short-field text, not the remarks
        # (migration 0089; remarks are the Keywords filter's job).
        text = sql("search=Main%20Street")
        self.assertIn("unparsed_address", text)
        self.assertNotIn("public_remarks", text)


class CardRowTests(SimpleTestCase):
    def test_trims_remarks_and_keeps_size_phrase(self):
        from mls.views_properties import CARD_REMARKS_CHARS, card_row

        remarks = "Lovely home. " * 40 + "About 1,850 sq ft of living space."
        row = card_row({"listing_key": "X1", "public_remarks": remarks, "directions": "Hwy 7", "media": [1]})
        self.assertNotIn("directions", row)
        self.assertEqual(row["media"], [1])
        self.assertLess(len(row["public_remarks"]), CARD_REMARKS_CHARS + 40)
        self.assertTrue(row["public_remarks"].endswith("1,850 sq ft"))
        self.assertEqual(card_row({"public_remarks": "Short."})["public_remarks"], "Short.")


class CountCacheKeyTests(SimpleTestCase):
    def test_paging_and_sorting_share_one_count(self):
        from mls.services.listing_search import count_cache_key

        a = count_cache_key(QueryDict("transaction_type=sale&city=Toronto&limit=24&offset=0&orderby=-list_price"), False)
        b = count_cache_key(QueryDict("city=Toronto&transaction_type=sale&offset=48&compact=1&limit=24"), False)
        self.assertEqual(a, b)

    def test_filters_and_visibility_change_the_key(self):
        from mls.services.listing_search import count_cache_key

        base = count_cache_key(QueryDict("transaction_type=sale&city=Toronto"), False)
        self.assertNotEqual(base, count_cache_key(QueryDict("transaction_type=sale&city=Toronto&bedrooms=3"), False))
        self.assertNotEqual(base, count_cache_key(QueryDict("transaction_type=sale&city=Toronto"), True))
