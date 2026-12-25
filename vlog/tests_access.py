"""Studio roles on the Blog Studio endpoints (RBAC phase 1, view sweep B2)."""

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from access.testing import grant_role, make_staff
from vlog.models import VlogCategory, VlogPost

User = get_user_model()
MANAGE = "/api/vlog/manage/"


def client_for(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


def post_body(**extra):
    return {"title": "Spring market", "content": "<p>Prices are up.</p>", **extra}


class BlogRoleTests(TestCase):
    def setUp(self):
        self.draft = VlogPost.objects.create(title="Draft one", content="x", status=VlogPost.DRAFT)
        self.category = VlogCategory.objects.create(name="Buying")

    def test_analyst_reads_the_queue_but_cannot_write(self):
        client = client_for(make_staff("blog-analyst@example.com", "analyst"))
        listed = client.get(MANAGE)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(client.get(f"{MANAGE}{self.draft.slug}/").status_code, 200)
        self.assertEqual(client.post(MANAGE, post_body(), format="json").status_code, 403)
        self.assertEqual(client.patch(f"{MANAGE}{self.draft.slug}/", {"title": "x"}, format="json").status_code, 403)
        self.assertEqual(client.delete(f"{MANAGE}{self.draft.slug}/").status_code, 403)
        self.assertEqual(client.post("/api/vlog/categories/", {"name": "Selling"}, format="json").status_code, 403)
        self.assertTrue(VlogPost.objects.filter(pk=self.draft.pk, title="Draft one").exists())

    def test_marketing_publishes_but_cannot_delete(self):
        client = client_for(make_staff("blog-marketing@example.com", "marketing"))
        created = client.post(MANAGE, post_body(status=VlogPost.PUBLISHED), format="json")
        self.assertEqual(created.status_code, 201, created.content)
        self.assertEqual(VlogPost.objects.get(title="Spring market").status, VlogPost.PUBLISHED)

        published = client.patch(f"{MANAGE}{self.draft.slug}/", {"status": VlogPost.PUBLISHED}, format="json")
        self.assertEqual(published.status_code, 200, published.content)
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, VlogPost.PUBLISHED)

        self.assertEqual(client.delete(f"{MANAGE}{self.draft.slug}/").status_code, 403)
        self.assertEqual(client.delete(f"/api/vlog/categories/{self.category.slug}/").status_code, 403)
        self.assertTrue(VlogPost.objects.filter(pk=self.draft.pk).exists())
        self.assertTrue(VlogCategory.objects.filter(pk=self.category.pk).exists())

    def test_manager_can_delete(self):
        client = client_for(make_staff("blog-manager@example.com", "manager"))
        self.assertEqual(client.delete(f"{MANAGE}{self.draft.slug}/").status_code, 204)
        self.assertFalse(VlogPost.objects.filter(pk=self.draft.pk).exists())

    def test_publishing_needs_blog_publish(self):
        writer = grant_role(make_staff("blog-writer@example.com", "marketing"), "marketing",
                            revoked=["blog.publish", "blog.unpublish"])
        client = client_for(writer)
        self.assertEqual(client.post(MANAGE, post_body(status=VlogPost.PUBLISHED), format="json").status_code, 403)
        self.assertFalse(VlogPost.objects.filter(title="Spring market").exists())
        self.assertEqual(client.post(MANAGE, post_body(), format="json").status_code, 201)
        self.assertEqual(
            client.patch(f"{MANAGE}{self.draft.slug}/", {"status": VlogPost.PUBLISHED}, format="json").status_code, 403
        )
        edited = client.patch(f"{MANAGE}{self.draft.slug}/", {"title": "Draft renamed"}, format="json")
        self.assertEqual(edited.status_code, 200, edited.content)
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, VlogPost.DRAFT)

    def test_unpublishing_needs_blog_unpublish(self):
        live = VlogPost.objects.create(title="Live one", content="x", status=VlogPost.PUBLISHED)
        writer = grant_role(make_staff("blog-unpub@example.com", "marketing"), "marketing",
                            revoked=["blog.unpublish"])
        client = client_for(writer)
        self.assertEqual(
            client.patch(f"{MANAGE}{live.slug}/", {"status": VlogPost.DRAFT}, format="json").status_code, 403
        )
        live.refresh_from_db()
        self.assertEqual(live.status, VlogPost.PUBLISHED)

    def test_customers_and_legacy_flags_get_403(self):
        customer = client_for(User.objects.create_user(email="blog-customer@example.com", password="x",
                                                       is_active=True))
        legacy = client_for(User.objects.create_user(email="blog-legacy@example.com", password="x",
                                                     is_active=True, can_author=True, is_staff=True))
        for client in (customer, legacy):
            self.assertEqual(client.get(MANAGE).status_code, 403)
            self.assertEqual(client.post(MANAGE, post_body(), format="json").status_code, 403)
            self.assertEqual(client.get("/api/vlog/team/").status_code, 403)
            image = SimpleUploadedFile("a.png", b"\x89PNG\r\n", content_type="image/png")
            self.assertEqual(client.post("/api/vlog/uploads/", {"file": image}, format="multipart").status_code, 403)

    def test_public_blog_stays_public(self):
        live = VlogPost.objects.create(title="Public post", content="x", status=VlogPost.PUBLISHED)
        anonymous = APIClient()
        self.assertEqual(anonymous.get("/api/vlog/").status_code, 200)
        self.assertEqual(anonymous.get(f"/api/vlog/{live.slug}/").status_code, 200)
        self.assertEqual(anonymous.get(f"/api/vlog/{self.draft.slug}/").status_code, 404)
        self.assertEqual(anonymous.get("/api/vlog/categories/").status_code, 200)
        self.assertEqual(anonymous.get(f"/api/vlog/categories/{self.category.slug}/").status_code, 200)
        self.assertIn(anonymous.get(MANAGE).status_code, (401, 403))

    def test_image_upload_needs_media_add(self):
        analyst = client_for(make_staff("upload-analyst@example.com", "analyst"))
        image = SimpleUploadedFile("a.png", b"\x89PNG\r\n", content_type="image/png")
        self.assertEqual(analyst.post("/api/vlog/uploads/", {"file": image}, format="multipart").status_code, 403)
        marketing = client_for(make_staff("upload-marketing@example.com", "marketing"))
        # Past the permission check: a broken image is refused by validation (400), not 403.
        image = SimpleUploadedFile("a.png", b"not an image", content_type="image/png")
        self.assertEqual(marketing.post("/api/vlog/uploads/", {"file": image}, format="multipart").status_code, 400)
