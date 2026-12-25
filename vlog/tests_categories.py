from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from access.testing import grant_role
from vlog.models import VlogCategory, VlogPost


class CategoryRenameTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_user(
            email="editor@example.com", password="x", is_active=True, is_staff=True
        )
        self.admin = grant_role(self.admin, "manager")
        self.client = APIClient()
        self.client.force_authenticate(self.admin)
        self.category = VlogCategory.objects.create(name="Real Estat Tips")
        VlogPost.objects.create(title="One", content="x", category=self.category)

    def test_renaming_fixes_the_slug_and_keeps_the_old_one(self):
        response = self.client.patch(
            "/api/vlog/categories/real-estat-tips/", {"name": "Real Estate Tips"}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.category.refresh_from_db()
        self.assertEqual(self.category.name, "Real Estate Tips")
        self.assertEqual(self.category.slug, "real-estate-tips")
        self.assertEqual(self.category.previous_slugs, ["real-estat-tips"])

    def test_posts_show_the_new_name(self):
        self.client.patch("/api/vlog/categories/real-estat-tips/", {"name": "Real Estate Tips"}, format="json")
        post = VlogPost.objects.get(title="One")
        self.assertEqual(post.category.name, "Real Estate Tips")

    def test_list_carries_post_counts_and_previous_slugs(self):
        self.client.patch("/api/vlog/categories/real-estat-tips/", {"name": "Real Estate Tips"}, format="json")
        rows = APIClient().get("/api/vlog/categories/").json()
        rows = rows.get("results", rows) if isinstance(rows, dict) else rows
        row = next(r for r in rows if r["id"] == self.category.id)
        self.assertEqual(row["post_count"], 1)
        self.assertEqual(row["previous_slugs"], ["real-estat-tips"])

    def test_duplicate_names_are_refused(self):
        VlogCategory.objects.create(name="Buying")
        response = self.client.patch(
            "/api/vlog/categories/real-estat-tips/", {"name": "buying"}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_renaming_back_releases_the_slug(self):
        self.client.patch("/api/vlog/categories/real-estat-tips/", {"name": "Real Estate Tips"}, format="json")
        self.client.patch("/api/vlog/categories/real-estate-tips/", {"name": "Real Estat Tips"}, format="json")
        self.category.refresh_from_db()
        self.assertEqual(self.category.slug, "real-estat-tips")
        self.assertEqual(self.category.previous_slugs, ["real-estate-tips"])

    def test_anonymous_cannot_rename(self):
        response = APIClient().patch("/api/vlog/categories/real-estat-tips/", {"name": "X"}, format="json")
        self.assertIn(response.status_code, (401, 403))
