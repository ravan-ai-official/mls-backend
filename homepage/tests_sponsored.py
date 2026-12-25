"""Sponsored listings: Studio rules, pins, public list and the agent/brokerage pickers."""

from datetime import datetime, timezone as dt_tz
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from access.testing import grant_role
from homepage.models import HomepageRailPin, SponsoredListingsConfig
from homepage.services import sponsored
from mls.models import DdfMember, Property
from mls.services.ddf import client as ddf_client

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "sponsored-tests"}}


def listing(
    key,
    *,
    office="Other Realty",
    agent="",
    mls="",
    status="Active",
    city="Toronto",
    price=900000,
    day=1,
    txn="sale",
    home_type="detached",
):
    return Property.objects.create(
        listing_key=key,
        listing_id=mls or None,
        list_office_name=office,
        list_agent_key=agent or None,
        standard_status=status,
        city=city,
        list_price=price,
        txn_type=txn,
        home_type=home_type,
        unparsed_address=f"{key} Main St",
        original_entry_timestamp=datetime(2026, 11, day, tzinfo=dt_tz.utc),
    )


def keys(rows):
    return [p.listing_key for p in rows]


@override_settings(CACHES=LOCMEM)
class SponsoredRulesTests(TestCase):
    def setUp(self):
        cache.clear()
        self.home = listing("A1", office="HomeAtlas Realty", day=1)
        self.home2 = listing("A2", office="homeatlas realty", day=5, city="Oakville")
        self.agent = listing("B1", agent="AG-7", day=3)
        self.mls = listing("C1", mls="W1234567", day=2)
        self.sold = listing("D1", office="HomeAtlas Realty", status="Sold")
        self.rent = listing("E1", office="HomeAtlas Realty", txn="rent", day=4)
        self.other = listing("F1", day=6)
        self.config = SponsoredListingsConfig.load()

    def page(self, **overrides):
        for name, value in overrides.items():
            setattr(self.config, name, value)
        rows, total, pinned = sponsored.sponsored_page(self.config, offset=0, limit=50)
        return keys(rows), total, pinned

    def test_no_rules_means_nothing_but_pins(self):
        self.assertEqual(self.page(), ([], 0, 0))

    def test_brokerage_agent_and_mls_number_are_any_of(self):
        got, total, _ = self.page(brokerages=["HomeAtlas Realty"], agents=[{"key": "AG-7", "name": "Pat"}], mls_numbers=["w1234567"])
        # Newest first; the brokerage match ignores case; sold and rentals drop out.
        self.assertEqual(got, ["A2", "B1", "C1", "A1"])
        self.assertEqual(total, 4)

    def test_transaction_city_exclusions_and_sort(self):
        self.assertEqual(self.page(brokerages=["HomeAtlas Realty"], transaction="rent")[0], ["E1"])
        self.assertEqual(set(self.page(brokerages=["HomeAtlas Realty"], transaction="any")[0]), {"A1", "A2", "E1"})
        self.assertEqual(self.page(brokerages=["HomeAtlas Realty"], transaction="sale", cities=["Oakville"])[0], ["A2"])
        self.assertEqual(self.page(cities=[], brokerages=["HomeAtlas Realty"], excluded_mls_numbers=["A2"])[0], ["A1"])

    def test_property_class_filters_residential_and_commercial(self):
        listing("G1", office="HomeAtlas Realty", day=7, home_type="commercial")
        listing("G2", office="HomeAtlas Realty", day=8, home_type="condo")
        self.assertEqual(
            set(self.page(brokerages=["HomeAtlas Realty"], transaction="any", property_class="any")[0]),
            {"A1", "A2", "E1", "G1", "G2"},
        )
        self.assertEqual(
            set(self.page(brokerages=["HomeAtlas Realty"], transaction="any", property_class="residential")[0]),
            {"A1", "A2", "E1", "G2"},
        )
        self.assertEqual(
            self.page(brokerages=["HomeAtlas Realty"], transaction="any", property_class="commercial")[0],
            ["G1"],
        )

    def test_pins_lead_and_inactive_pins_are_skipped(self):
        HomepageRailPin.objects.create(rail="sponsored", listing_key="F1", order=1)
        HomepageRailPin.objects.create(rail="sponsored", listing_key="D1", order=2)  # sold
        got, total, pinned = self.page(brokerages=["HomeAtlas Realty"])
        self.assertEqual(got, ["F1", "A2", "A1"])
        self.assertEqual((total, pinned), (3, 1))

    def test_pages_continue_after_the_pins(self):
        HomepageRailPin.objects.create(rail="sponsored", listing_key="F1", order=1)
        self.config.brokerages = ["HomeAtlas Realty"]
        first, total, _ = sponsored.sponsored_page(self.config, offset=0, limit=2)
        second, _, _ = sponsored.sponsored_page(self.config, offset=2, limit=2)
        self.assertEqual((keys(first), keys(second), total), (["F1", "A2"], ["A1"], 3))

    def test_public_endpoint(self):
        self.config.brokerages = ["HomeAtlas Realty"]
        self.config.save()
        response = APIClient().get("/api/home/sponsored-listings/", {"page_size": 1})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["count"], len(body["results"])), (2, 1))
        self.assertEqual(body["results"][0]["badge"], "Sponsored")

    def test_brokerage_suggestions_count_active_listings(self):
        rows = sponsored.brokerage_suggestions("homeatlas")
        self.assertEqual(rows[0], {"name": "HomeAtlas Realty", "count": 2})


@override_settings(CACHES=LOCMEM)
class SponsoredStudioTests(TestCase):
    def setUp(self):
        cache.clear()
        self.staff = get_user_model().objects.create_user(
            email="sp-staff@example.com", password="x", is_active=True, is_staff=True
        )
        self.staff = grant_role(self.staff, "manager")
        self.client = APIClient()
        self.client.force_authenticate(user=self.staff)
        listing("A1", office="HomeAtlas Realty", agent="AG-1")
        listing("A2", office="HomeAtlas Realty", agent="AG-2")
        listing("S1", status="Sold", agent="AG-9")

    def test_staff_only(self):
        self.assertIn(APIClient().get("/api/home/studio/sponsored/").status_code, (401, 403))
        user = get_user_model().objects.create_user(email="plain@example.com", password="x")
        client = APIClient()
        client.force_authenticate(user=user)
        self.assertEqual(client.put("/api/home/studio/sponsored/", {}, format="json").status_code, 403)

    def test_put_saves_and_previews(self):
        response = self.client.put(
            "/api/home/studio/sponsored/",
            {
                "brokerages": [" HomeAtlas  Realty ", "homeatlas realty"],
                "mls_numbers": "w1234567, W7654321\nw1234567",
                "transaction": "any",
                "property_class": "residential",
                "sort": "price_desc",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["settings"]["brokerages"], ["HomeAtlas Realty"])
        self.assertEqual(body["settings"]["mls_numbers"], ["W1234567", "W7654321"])
        self.assertEqual(body["settings"]["property_class"], "residential")
        self.assertEqual(body["preview"]["count"], 2)

    def test_put_rejects_bad_values(self):
        for payload in (
            {"transaction": "lease"},
            {"property_class": "industrial"},
            {"mls_numbers": ["<script>"]},
            {"agents": [{"name": "no key"}]},
            {"brokerages": "not a list"},
            {"sort": "random"},
        ):
            self.assertEqual(self.client.put("/api/home/studio/sponsored/", payload, format="json").status_code, 400, payload)

    def test_agents_by_brokerage_look_up_missing_names(self):
        def fake_fetch(keys):
            for key in keys:
                DdfMember.objects.create(member_key=key, full_name=f"Agent {key}")
            return len(keys)

        with mock.patch("homepage.services.sponsored.fetch_and_store_members", side_effect=fake_fetch) as fetch:
            response = self.client.get("/api/home/studio/sponsored/agents/", {"brokerage": "HomeAtlas Realty"})
        self.assertEqual(response.status_code, 200)
        names = sorted(a["name"] for a in response.json()["results"])
        self.assertEqual(names, ["Agent AG-1", "Agent AG-2"])
        fetch.assert_called_once()

    def test_agents_by_name_use_cached_names_only(self):
        DdfMember.objects.create(member_key="AG-1", full_name="Jordan Lee")
        with mock.patch("homepage.services.sponsored.fetch_and_store_members") as fetch:
            rows = self.client.get("/api/home/studio/sponsored/agents/", {"q": "jordan"}).json()["results"]
        self.assertEqual([(r["key"], r["name"], r["count"]) for r in rows], [("AG-1", "Jordan Lee", 1)])
        fetch.assert_not_called()

    def test_sponsored_rail_pins(self):
        url = "/api/mls/studio/rail-pins/sponsored/"
        self.assertEqual(self.client.patch(url, {"key": "S1", "pinned": True}, format="json").status_code, 404)
        response = self.client.patch(url, {"key": "A1", "pinned": True, "order": 1}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        body = self.client.get(url).json()
        self.assertEqual([p["key"] for p in body["pins"]], ["A1"])
        self.assertIn("HomeAtlas Realty", body["pins"][0]["subtitle"])
        found = self.client.get(url, {"q": "HomeAtlas"}).json()["results"]
        self.assertEqual({r["key"] for r in found}, {"A1", "A2"})


class DdfMemberLookupTests(SimpleTestCase):
    def test_name_from_full_or_parts(self):
        self.assertEqual(sponsored._member_name({"MemberFullName": " Jo  Lee "}), "Jo Lee")
        self.assertEqual(sponsored._member_name({"MemberFirstName": "Jo", "MemberLastName": "Lee"}), "Jo Lee")
        self.assertEqual(sponsored._member_name({}), "")

    def test_member_requests_are_batched_and_quoted(self):
        response = mock.Mock()
        response.json.return_value = {"value": [{"MemberKey": "1"}]}
        with mock.patch.object(ddf_client, "get_page_with_retries", return_value=response) as get:
            records = ddf_client.fetch_members_by_keys({}, [str(n) for n in range(25)] + ["o'neil"])
        self.assertEqual(get.call_count, 2)
        first_filter = get.call_args_list[0].kwargs["params"]["$filter"]
        self.assertTrue(first_filter.startswith("MemberKey in ('0', '1'"))
        self.assertIn("'o''neil'", get.call_args_list[1].kwargs["params"]["$filter"])
        self.assertEqual(get.call_args_list[0].args[0], ddf_client.DDF_MEMBERS_URL)
        self.assertEqual(len(records), 2)


@override_settings(CACHES=LOCMEM)
class NightlyAgentNamesTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_only_unnamed_agents_on_active_listings_are_looked_up(self):
        listing("n1", agent="111")
        listing("n2", agent="222")
        listing("n3", agent="333", status="Closed")
        DdfMember.objects.create(member_key="222", full_name="Known Agent")
        asked = []

        def fake_fetch(batch):
            asked.extend(batch)
            for key in batch:
                DdfMember.objects.update_or_create(member_key=key, defaults={"full_name": f"Agent {key}"})
            return len(batch)

        with mock.patch.object(sponsored, "fetch_and_store_members", side_effect=fake_fetch):
            result = sponsored.sync_agent_names()
        self.assertEqual(asked, ["111"])
        self.assertEqual(result, {"looked_up": 1, "named": 1})
        # The search now finds the new agent by name.
        self.assertEqual([a["key"] for a in sponsored.agent_suggestions("Agent 111")], ["111"])

    def test_nightly_task_runs_the_sync_and_is_scheduled(self):
        from django.conf import settings

        from mls import tasks

        with mock.patch.object(sponsored, "sync_agent_names", return_value={"looked_up": 3, "named": 2}) as run:
            result = tasks.sync_listing_agent_names()
        run.assert_called_once_with(limit=tasks.AGENT_NAMES_NIGHTLY_LIMIT)
        self.assertEqual(result, {"ok": True, "looked_up": 3, "named": 2})
        self.assertEqual(
            settings.CELERY_BEAT_SCHEDULE["sync-listing-agent-names"]["task"], "mls.tasks.sync_listing_agent_names"
        )
