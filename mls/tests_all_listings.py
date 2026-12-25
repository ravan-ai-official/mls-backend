"""transaction_type=all: for sale, for rent, sold, precon and assignments in one list."""

from datetime import date, timedelta
from unittest import mock
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.http import QueryDict
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from mls.models import Content, ListingSubmission, PreComProperty, Property
from mls.services.all_listings import (
    PERIOD,
    SLOT,
    non_mls_allowed,
    split_position,
)
from mls.services.listing_search import as_params, search_queryset, tab_params

FILTER_URL = "/api/mls/properties/filter/"


def _sequence(non_mls_total, mls_total):
    """The whole mixed list as "N"/"M" letters, position by position."""
    total = non_mls_total + mls_total
    out = []
    for n in range(total):
        before, _ = split_position(n, non_mls_total, mls_total)
        after, _ = split_position(n + 1, non_mls_total, mls_total)
        out.append("N" if after > before else "M")
    return "".join(out)


class MixingTests(SimpleTestCase):
    def test_pattern_while_both_sides_last(self):
        seq = _sequence(3, 30)
        self.assertEqual(seq[:PERIOD * 3], ("M" * SLOT + "N" + "M" * (PERIOD - SLOT - 1)) * 3)
        self.assertEqual(seq.count("N"), 3)
        self.assertEqual(len(seq), 33)

    def test_non_mls_fill_the_rest_when_mls_runs_out(self):
        self.assertEqual(_sequence(5, 2), "MMNNNNN")
        self.assertEqual(_sequence(4, 0), "NNNN")
        self.assertEqual(_sequence(0, 3), "MMM")

    def test_pages_join_into_the_whole_list(self):
        for non_mls_total, mls_total in ((7, 40), (40, 7), (0, 9), (9, 0), (13, 13)):
            total = non_mls_total + mls_total
            for limit in (1, 4, 6, 12):
                seen_non_mls, seen_mls = 0, 0
                for start in range(0, total, limit):
                    end = min(start + limit, total)
                    a0, m0 = split_position(start, non_mls_total, mls_total)
                    a1, m1 = split_position(end, non_mls_total, mls_total)
                    self.assertEqual((a0, m0), (seen_non_mls, seen_mls))
                    seen_non_mls, seen_mls = a1, m1
                self.assertEqual((seen_non_mls, seen_mls), (non_mls_total, mls_total))

    def test_non_mls_only_for_filters_they_understand(self):
        self.assertTrue(non_mls_allowed(QueryDict("transaction_type=all&search=king&limit=12&offset=0")))
        self.assertTrue(non_mls_allowed(QueryDict("transaction_type=all&city=Toronto&bedrooms=2&home_type=condo")))
        self.assertFalse(non_mls_allowed(QueryDict("transaction_type=all&has_open_house=1")))
        self.assertFalse(non_mls_allowed(QueryDict("transaction_type=all&lat_min=43&lat_max=44&lng_min=-80&lng_max=-79")))
        self.assertFalse(non_mls_allowed(QueryDict("transaction_type=all&status_group=sold")))
        # Empty values are not filters.
        self.assertTrue(non_mls_allowed(QueryDict("transaction_type=all&postal_code=&search=king")))

    def test_all_without_status_means_active_in_search_queryset(self):
        query = str(search_queryset(QueryDict("transaction_type=all"), allow_delisted=False)[0].query)
        where = query.split(" WHERE ", 1)[1]
        # Live listings only; "closed" appears only in the closed-rental exclusion.
        status_filter = where.rsplit(" AND (UPPER(", 1)[1]
        self.assertIn("UPPER(active)", where)
        self.assertNotIn("closed", status_filter)
        # Sales and rentals only, like the tabs.
        self.assertIn("txn_type", where)


class AllIsMlsOnlyTests(TestCase):
    def test_all_leaves_out_precon_and_assignments(self):
        content = Content.objects.create(
            wp_id=990002, content_type=Content.PROPERTY, title="Queen Tower", slug="queen-tower",
            status=Content.PUBLISH, published_at=timezone.now(),
        )
        PreComProperty.objects.update_or_create(
            content=content,
            defaults={"price": Decimal("650000"), "address": "1 Queen St, Toronto",
                      "sales_stage": PreComProperty.SALES_STAGE_NOW_SELLING},
        )
        body = APIClient().get("/api/mls/properties/filter/?transaction_type=all&limit=20&offset=0").json()
        self.assertFalse(any(str(r.get("listing_key", "")).startswith(("precon-", "assignment-")) for r in body["results"]))
        self.assertEqual(body["inventory_counts"]["precon"], 0)
        self.assertEqual(body["inventory_counts"]["assignment"], 0)


# The mixing machinery, kept for if All ever includes them again.
@mock.patch("mls.services.all_listings.INCLUDE_NON_MLS_IN_ALL", True)
class AllListingsEndpointTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        now = timezone.now()
        Property.objects.create(
            listing_key="S1", standard_status="Active", txn_type="sale", list_price=Decimal("900000"),
            unparsed_address="1 King St", city="Toronto", modification_timestamp=now,
        )
        Property.objects.create(
            listing_key="R1", standard_status="Active", txn_type="rent", lease_amount=Decimal("2500"),
            unparsed_address="2 King St", city="Toronto", modification_timestamp=now - timedelta(minutes=1),
        )
        Property.objects.create(
            listing_key="C1", standard_status="Closed", txn_type="sale", list_price=Decimal("800000"),
            unparsed_address="3 King St", city="Toronto", modification_timestamp=now - timedelta(minutes=2),
        )
        Property.objects.create(
            listing_key="X1", standard_status="Expired", txn_type="sale", list_price=Decimal("700000"),
            unparsed_address="4 King St", city="Toronto", modification_timestamp=now - timedelta(minutes=3),
        )
        # A closed rental: in none of the For sale, For rent or Sold tabs.
        Property.objects.create(
            listing_key="L1", standard_status="Leased", txn_type="rent", lease_amount=Decimal("2400"),
            unparsed_address="7 King St", city="Toronto", modification_timestamp=now - timedelta(minutes=4),
        )
        # Neither a sale nor a rental (e.g. a bad feed row): in no tab either.
        Property.objects.create(
            listing_key="U1", standard_status="Active", txn_type="other", list_price=Decimal("1"),
            unparsed_address="8 King St", city="Toronto", modification_timestamp=now - timedelta(minutes=5),
        )
        content = Content.objects.create(
            wp_id=990001, content_type=Content.PROPERTY, title="King Tower", slug="king-tower",
            status=Content.PUBLISH, published_at=now,
        )
        PreComProperty.objects.update_or_create(
            content=content,
            defaults={
                "price": Decimal("750000"), "bedrooms": 2, "address": "5 King St, Toronto",
                "sales_stage": PreComProperty.SALES_STAGE_NOW_SELLING,
            },
        )
        owner = get_user_model().objects.create_user(email="owner@example.com", password="pass12345")
        ListingSubmission.objects.create(
            submitted_by=owner,
            submitter_type=ListingSubmission.SubmitterType.OWNER,
            purpose=ListingSubmission.Purpose.ASSIGNMENT,
            status=ListingSubmission.Status.APPROVED,
            publication_consent=True,
            address_line_1="6 King St",
            city="Toronto",
            province="ON",
            property_type="Condo",
            bedrooms=2,
            bathrooms=Decimal("1.0"),
            asking_price=Decimal("650000"),
            project_name="King Assignment",
            builder_name="King Build",
            occupancy_date=date(2027, 6, 1),
            original_purchase_price=Decimal("600000"),
            ownership_confirmed=True,
            consent_to_advertise=True,
            contact_name="Pat",
            contact_email="pat@example.com",
            contact_phone="4165550100",
            reviewed_at=now,
            submitted_at=now,
        )
        self.viewer = get_user_model().objects.create_user(email="viewer@example.com", password="pass12345")

    def _keys(self, client=None, query="transaction_type=all&limit=20&offset=0"):
        response = (client or self.client).get(f"{FILTER_URL}?{query}")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        return body, [row["listing_key"] for row in body["results"]]

    def test_anonymous_gets_sold_as_locked_cards(self):
        body, keys = self._keys()
        self.assertEqual(set(keys), {"S1", "R1", "C1", f"precon-{PreComProperty.objects.get().id}",
                                     f"assignment-{ListingSubmission.objects.get().id}"})
        self.assertEqual(body["count"], 5)
        self.assertEqual(body["inventory_counts"], {"mls": 3, "precon": 1, "assignment": 1})
        self.assertTrue(body["sold_locked"])
        sold = next(row for row in body["results"] if row["listing_key"] == "C1")
        self.assertTrue(sold["sold_locked"])
        self.assertIsNone(sold["close_price"])
        self.assertNotIn("X1", keys)

    def test_signed_in_viewer_also_gets_sold(self):
        client = APIClient()
        client.force_authenticate(self.viewer)
        body, keys = self._keys(client)
        self.assertIn("C1", keys)
        self.assertNotIn("X1", keys)  # de-listed never joins "All"
        self.assertNotIn("L1", keys)  # closed rentals aren't in the Sold tab
        self.assertNotIn("U1", keys)
        self.assertEqual(body["inventory_counts"]["mls"], 3)

    def test_all_count_is_the_tabs_added_up(self):
        client = APIClient()
        client.force_authenticate(self.viewer)
        body, _ = self._keys(client)
        p = as_params(QueryDict("transaction_type=all"))
        tabs = sum(
            search_queryset(tab_params(p, txn), allow_delisted=True)[0].count()
            for txn in ("sale", "rent", "sold")
        )
        self.assertEqual(tabs, 3)
        self.assertEqual(body["count"], tabs + 2)  # + one pre-con, one assignment

    def test_search_term_matches_across_inventories(self):
        _, keys = self._keys(query="transaction_type=all&search=King%20Tower&limit=20&offset=0")
        self.assertIn(f"precon-{PreComProperty.objects.get().id}", keys)
        self.assertNotIn(f"assignment-{ListingSubmission.objects.get().id}", keys)
        _, keys = self._keys(query="transaction_type=all&search=King%20Assignment&limit=20&offset=0")
        self.assertIn(f"assignment-{ListingSubmission.objects.get().id}", keys)

    def test_mls_only_filter_drops_precon_and_assignments(self):
        body, keys = self._keys(query="transaction_type=all&has_open_house=1&limit=20&offset=0")
        self.assertEqual(body["inventory_counts"]["precon"], 0)
        self.assertEqual(body["inventory_counts"]["assignment"], 0)
        self.assertTrue(all(not k.startswith(("precon-", "assignment-")) for k in keys))

    def test_home_type_precon_lacks_drops_it(self):
        body, _ = self._keys(query="transaction_type=all&home_type=land&limit=20&offset=0")
        self.assertEqual(body["inventory_counts"]["precon"], 0)

    def test_paging_has_no_repeats_or_gaps(self):
        _, everything = self._keys()
        paged = []
        for offset in range(0, len(everything), 2):
            body, keys = self._keys(query=f"transaction_type=all&limit=2&offset={offset}")
            paged.extend(keys)
        self.assertEqual(paged, everything)
        self.assertIsNone(body["next"])
