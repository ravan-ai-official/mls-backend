"""Studio user tracking: directory, profile and paginated timeline."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from access.models import AuditLogEntry
from access.testing import grant_role, make_staff
from mls.models import ListingViewEvent, PropertyInquiry, SavedSearch, SearchEvent, UserFavorite
from mls.views_user_activity import describe_user_agent

User = get_user_model()
IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1"
WIN_CHROME = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


@override_settings(CACHES=LOCMEM)
class UserTrackingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user(email="staff@example.com", password="x", first_name="S")
        cls.staff.is_staff = True
        cls.staff.is_active = True
        cls.staff.save()
        cls.staff = grant_role(cls.staff, "manager")
        cls.buyer = User.objects.create_user(email="buyer@example.com", password="x", first_name="Bea", last_name="Buyer")
        cls.idle = User.objects.create_user(email="idle@example.com", password="x", first_name="Idle")
        for i in range(30):
            ListingViewEvent.objects.create(
                listing_key=f"K{i % 4}", session_key="s1" if i < 20 else "s2", user=cls.buyer,
                ip_address="203.0.113.5", user_agent=IPHONE if i % 2 else WIN_CHROME,
            )
        SearchEvent.objects.create(user=cls.buyer, query="condo", city="Toronto", result_count=12)
        UserFavorite.objects.create(user=cls.buyer, property_key="K1")
        SavedSearch.objects.create(user=cls.buyer, name="Toronto condos", filters_json={"city": "Toronto"})
        PropertyInquiry.objects.create(
            user=cls.buyer, first_name="Bea", email="buyer@example.com", message="Can I see it Saturday?",
            listing_key="K1",
        )

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.staff)

    def test_non_staff_cannot_read(self):
        client = APIClient()
        client.force_authenticate(self.buyer)
        self.assertEqual(client.get("/api/mls/studio/users/").status_code, 403)
        self.assertEqual(client.get(f"/api/mls/studio/users/{self.buyer.pk}/").status_code, 403)

    def test_directory_rows_and_summary(self):
        res = self.client.get("/api/mls/studio/users/", {"sort": "views"})
        self.assertEqual(res.status_code, 200)
        first = res.data["results"][0]
        self.assertEqual(first["email"], "buyer@example.com")
        self.assertEqual(first["views_30d"], 30)
        self.assertEqual(first["favorites_total"], 1)
        self.assertEqual(first["inquiries_total"], 1)
        self.assertIsNotNone(first["last_active_at"])
        self.assertEqual(res.data["summary"]["total"], 3)
        self.assertEqual(res.data["summary"]["active_7d"], 1)

    def test_directory_search_and_segments(self):
        res = self.client.get("/api/mls/studio/users/", {"q": "idle"})
        self.assertEqual([r["email"] for r in res.data["results"]], ["idle@example.com"])
        res = self.client.get("/api/mls/studio/users/", {"segment": "leads"})
        self.assertEqual([r["email"] for r in res.data["results"]], ["buyer@example.com"])
        res = self.client.get("/api/mls/studio/users/", {"segment": "dormant"})
        self.assertNotIn("buyer@example.com", [r["email"] for r in res.data["results"]])

    def test_profile(self):
        res = self.client.get(f"/api/mls/studio/users/{self.buyer.pk}/", {"days": 30})
        self.assertEqual(res.status_code, 200)
        data = res.data
        self.assertEqual(data["account"]["name"], "Bea Buyer")
        self.assertEqual(data["stats"]["listing_views"], 30)
        self.assertEqual(data["stats"]["unique_listings"], 4)
        self.assertEqual(data["stats"]["sessions"], 2)
        self.assertEqual(data["stats"]["active_days"], 1)
        self.assertEqual(len(data["daily"]), 30)
        self.assertEqual(sum(d["count"] for d in data["daily"]), 31)  # 30 views + 1 search
        self.assertEqual(data["interests"]["cities"][0]["label"], "Toronto")
        self.assertEqual({d["device"] for d in data["devices"]}, {"Mobile", "Desktop"})
        self.assertEqual(data["ips"][0]["ip"], "203.0.113.5")
        self.assertEqual(len(data["favorites"]), 1)
        self.assertEqual(data["saved_searches"][0]["name"], "Toronto condos")
        self.assertEqual(data["inquiries"][0]["message"], "Can I see it Saturday?")
        self.assertEqual(data["top_listings"][0]["views"] >= 7, True)

    def test_profile_404(self):
        self.assertEqual(self.client.get("/api/mls/studio/users/999999/").status_code, 404)

    def test_timeline_paginates_without_gaps(self):
        url = f"/api/mls/studio/users/{self.buyer.pk}/timeline/"
        seen = []
        before = None
        for _ in range(10):
            params = {"limit": 10}
            if before:
                params["before"] = before
            res = self.client.get(url, params)
            self.assertEqual(res.status_code, 200)
            seen.extend(res.data["results"])
            before = res.data["next_before"]
            if not before:
                break
        # 30 views + search + favourite + saved search + inquiry + signup
        self.assertEqual(len(seen), 35)
        self.assertEqual(seen[-1]["kind"], "signup")
        times = [row["at"] for row in seen]
        self.assertEqual(times, sorted(times, reverse=True))

    def test_timeline_survives_identical_timestamps(self):
        same = timezone.now() - timedelta(hours=1)
        ListingViewEvent.objects.filter(user=self.buyer).update(created_at=same)
        url = f"/api/mls/studio/users/{self.buyer.pk}/timeline/"
        seen, before = [], None
        for _ in range(10):
            params = {"limit": 10, "kind": "views"}
            if before:
                params["before"] = before
            res = self.client.get(url, params)
            seen.extend(res.data["results"])
            before = res.data["next_before"]
            if not before:
                break
        self.assertEqual(len(seen), 30)

    def test_timeline_kind_filter(self):
        res = self.client.get(f"/api/mls/studio/users/{self.buyer.pk}/timeline/", {"kind": "leads"})
        self.assertEqual([row["kind"] for row in res.data["results"]], ["inquiry"])
        res = self.client.get(f"/api/mls/studio/users/{self.buyer.pk}/timeline/", {"kind": "saves"})
        self.assertEqual(sorted(row["kind"] for row in res.data["results"]), ["favorite", "saved_search"])

    def test_old_activity_outside_window_is_excluded_from_stats(self):
        old = ListingViewEvent.objects.create(listing_key="OLD", session_key="s9", user=self.idle)
        ListingViewEvent.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=60))
        res = self.client.get(f"/api/mls/studio/users/{self.idle.pk}/", {"days": 30})
        self.assertEqual(res.data["stats"]["listing_views"], 0)
        self.assertIsNotNone(res.data["stats"]["last_seen_at"])


class UserAgentTests(TestCase):
    def test_describe(self):
        self.assertEqual(describe_user_agent(IPHONE), {"browser": "Safari", "os": "iPhone", "device": "Mobile"})
        self.assertEqual(describe_user_agent(WIN_CHROME), {"browser": "Chrome", "os": "Windows", "device": "Desktop"})
        self.assertEqual(describe_user_agent("")["device"], "Unknown")


class UserExportTests(TestCase):
    """CSV export of the directory, on the same data as UserTrackingTests."""

    setUpTestData = UserTrackingTests.__dict__["setUpTestData"]

    def setUp(self):
        # Exports need customers.export, which only the Owner holds by default.
        self.owner = make_staff("owner-export@example.com", "owner")
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    @staticmethod
    def _rows(res):
        import csv
        import io

        text = b"".join(res.streaming_content).decode("utf-8")
        assert text.startswith("\ufeff"), "export must start with a BOM for Excel"
        return list(csv.reader(io.StringIO(text[1:])))

    def test_non_staff_cannot_export(self):
        client = APIClient()
        client.force_authenticate(self.buyer)
        self.assertEqual(client.get("/api/mls/studio/users/export/").status_code, 403)

    def test_manager_and_support_read_the_directory_but_cannot_export(self):
        support = make_staff("support@example.com", "support")
        for user in (self.staff, support):
            client = APIClient()
            client.force_authenticate(user)
            self.assertEqual(client.get("/api/mls/studio/users/").status_code, 200)
            self.assertEqual(client.get(f"/api/mls/studio/users/{self.buyer.pk}/").status_code, 200)
            self.assertEqual(client.get("/api/mls/studio/users/export/").status_code, 403)
        denied = AuditLogEntry.objects.filter(action="access.denied", actor_id=support.pk).first()
        self.assertIsNotNone(denied)
        self.assertEqual(denied.metadata["required"], ["customers.export"])

    def test_export_is_audited(self):
        res = self.client.get("/api/mls/studio/users/export/", {"q": "idle"})
        self.assertEqual(res.status_code, 200)
        entry = AuditLogEntry.objects.get(action="customers.export")
        self.assertEqual((entry.actor_id, entry.module), (self.owner.pk, "customers"))
        self.assertEqual(entry.metadata["filters"]["q"], "idle")

    def test_exports_every_user_with_activity_columns(self):
        res = self.client.get("/api/mls/studio/users/export/", {"sort": "views"})
        self.assertEqual(res.status_code, 200)
        self.assertIn("attachment;", res["Content-Disposition"])
        self.assertTrue(res["Content-Type"].startswith("text/csv"))
        rows = self._rows(res)
        header, body = rows[0], rows[1:]
        self.assertEqual(header[0], "User ID")
        self.assertEqual(len(body), User.objects.count())
        buyer = dict(zip(header, body[0]))
        self.assertEqual(buyer["Email"], "buyer@example.com")
        self.assertEqual(buyer["Listing views (30 days)"], "30")
        self.assertEqual(buyer["Inquiries"], "1")

    def test_export_respects_search(self):
        rows = self._rows(self.client.get("/api/mls/studio/users/export/", {"q": "idle"}))
        self.assertEqual([r[4] for r in rows[1:]], ["idle@example.com"])

    def test_formula_cells_are_neutralised(self):
        User.objects.create_user(email="evil@example.com", password="x", first_name="=HYPERLINK(1)")
        rows = self._rows(self.client.get("/api/mls/studio/users/export/", {"q": "evil"}))
        header = rows[0]
        self.assertEqual(dict(zip(header, rows[1]))["First name"], "'=HYPERLINK(1)")
