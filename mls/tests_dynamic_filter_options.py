"""Home type and ownership options come from the listings, and cover all of them."""
from django.http import QueryDict
from django.test import TestCase

from mls.models import Property
from mls.services.listing_search import _build_listing_facets, as_params, search_queryset
from mls.services.query_helpers import OWNERSHIP_UNSPECIFIED


class DynamicOptionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        rows = [
            ("1", "detached", "Freehold"), ("2", "detached", None), ("3", "condo", "Condo/Strata"),
            ("4", "other", "Timeshare/Fractional"), ("5", "other", ""), ("6", None, "freehold"),
            ("7", "commercial", "Leasehold"),
        ]
        for key, home_type, ownership in rows:
            Property.objects.create(listing_key=key, standard_status="Active", list_price=500000, txn_type="sale")
            # update(): save hooks would classify the row again.
            Property.objects.filter(listing_key=key).update(home_type=home_type, common_interest=ownership)

    def facets(self, query="transaction_type=sale"):
        return _build_listing_facets(as_params(QueryDict(query)), allow_delisted=False, can_view_sold=True)

    def count(self, query):
        return search_queryset(QueryDict("transaction_type=sale&" + query), allow_delisted=False)[0].count()

    def test_every_option_count_is_what_the_filter_returns(self):
        body = self.facets()
        for option in body["home_type"]:
            self.assertEqual(self.count(f"home_type={option['value']}"), option["count"], option)
        for option in body["fields"]["common_interest"]["options"]:
            self.assertEqual(self.count(f"common_interest={option['value']}"), option["count"], option)

    def test_no_listing_is_left_out(self):
        body = self.facets()
        self.assertEqual(sum(o["count"] for o in body["home_type"]), Property.objects.count())
        ownership = {o["value"].lower(): o["count"] for o in body["fields"]["common_interest"]["options"]}
        self.assertEqual(sum(ownership.values()), body["total"])
        self.assertEqual(ownership["freehold"], 2)
        self.assertEqual(ownership[OWNERSHIP_UNSPECIFIED], 2)
        self.assertIn("timeshare/fractional", ownership)

    def test_ownership_options_follow_the_home_type(self):
        body = self.facets("transaction_type=sale&home_type=condo")
        self.assertEqual(body["fields"]["common_interest"]["options"], [{"value": "Condo/Strata", "count": 1}])
