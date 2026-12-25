"""Studio roles on the homepage Studio endpoints (RBAC phase 1, view sweep B2)."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from access.models import AuditLogEntry
from access.testing import grant_role, make_staff
from homepage.models import BuyerIncentive, NewsArticle, NewsSource, Partner, Resource

User = get_user_model()

# One GET per Studio screen in the homepage app.
STUDIO_GETS = (
    "/api/home/studio/content/homepage/",
    "/api/home/studio/content/homepage/revisions/",
    "/api/home/studio/integrations/",
    "/api/home/studio/incentives/",
    "/api/home/studio/partners/",
    "/api/home/studio/community-images/",
    "/api/home/studio/resources/",
    "/api/home/studio/news/",
    "/api/home/studio/sponsored/brokerages/",
    "/api/home/studio/sponsored/agents/",
    "/api/mls/studio/rail-pins/sold-below/",
)


def client_for(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


class StudioAccessFixtures(TestCase):
    def setUp(self):
        source = NewsSource.objects.create(name="Feed", feed_url="https://feed.example/rss")
        self.source = source
        self.story = NewsArticle.objects.create(
            source=source, title="Story", url="https://feed.example/1", published_at=timezone.now()
        )
        self.resource = Resource.objects.create(title="Guide", slug="guide-access", kind="link", link_url="/sell")
        self.incentive = BuyerIncentive.objects.create(title="Rebate", icon="savings", amount_text="$1", description="x")


class CustomerTests(StudioAccessFixtures):
    def test_customers_get_403_on_every_studio_screen(self):
        customer = User.objects.create_user(email="customer@example.com", password="x", is_active=True)
        client = client_for(customer)
        for url in STUDIO_GETS:
            self.assertEqual(client.get(url).status_code, 403, url)
        self.assertEqual(client.patch(f"/api/home/studio/news/{self.story.pk}/", {"is_hidden": True},
                                      format="json").status_code, 403)
        self.assertEqual(client.post("/api/home/studio/resources/upload-ticket/").status_code, 403)
        self.story.refresh_from_db()
        self.assertFalse(self.story.is_hidden)

    def test_old_flags_alone_no_longer_open_the_studio(self):
        # is_staff / can_author without a StaffProfile (a role) is not Studio access.
        legacy = User.objects.create_user(email="legacy@example.com", password="x", is_active=True,
                                          is_staff=True, can_author=True)
        client = client_for(legacy)
        for url in ("/api/home/studio/content/homepage/", "/api/home/studio/news/", "/api/home/studio/integrations/"):
            self.assertEqual(client.get(url).status_code, 403, url)

    def test_anonymous_is_refused(self):
        for url in STUDIO_GETS:
            self.assertIn(APIClient().get(url).status_code, (401, 403), url)


class AnalystTests(StudioAccessFixtures):
    def setUp(self):
        super().setUp()
        self.client = client_for(make_staff("analyst@example.com", "analyst"))

    def test_analyst_reads_news_resources_and_promotions(self):
        for url in ("/api/home/studio/news/", "/api/home/studio/resources/", "/api/home/studio/incentives/",
                    "/api/home/studio/partners/", "/api/mls/studio/rail-pins/sold-below/"):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_analyst_cannot_write(self):
        self.assertEqual(self.client.patch(f"/api/home/studio/news/{self.story.pk}/", {"is_hidden": True},
                                           format="json").status_code, 403)
        self.assertEqual(self.client.patch(f"/api/home/studio/news-sources/{self.source.pk}/", {"is_hidden": True},
                                           format="json").status_code, 403)
        self.assertEqual(self.client.post("/api/home/studio/resources/",
                                          {"title": "New", "kind": "link", "link_url": "/buy"},
                                          format="json").status_code, 403)
        self.assertEqual(self.client.delete(f"/api/home/studio/resources/{self.resource.pk}/").status_code, 403)
        self.assertEqual(self.client.post("/api/home/studio/incentives/",
                                          {"title": "x", "icon": "savings", "amount_text": "$1", "description": "x"},
                                          format="json").status_code, 403)
        self.assertEqual(self.client.put("/api/home/studio/sponsored/", {}, format="json").status_code, 403)
        self.story.refresh_from_db()
        self.source.refresh_from_db()
        self.assertFalse(self.story.is_hidden)
        self.assertFalse(self.source.is_hidden)
        self.assertTrue(Resource.objects.filter(pk=self.resource.pk).exists())

    def test_analyst_has_no_site_content_or_media(self):
        self.assertEqual(self.client.get("/api/home/studio/content/homepage/").status_code, 403)
        self.assertEqual(self.client.get("/api/home/studio/community-images/").status_code, 403)
        self.assertEqual(self.client.post("/api/home/studio/resources/upload-ticket/").status_code, 403)

    def test_denials_are_audited(self):
        self.client.patch(f"/api/home/studio/news/{self.story.pk}/", {"is_hidden": True}, format="json")
        entry = AuditLogEntry.objects.filter(action="access.denied", outcome="denied").order_by("-id").first()
        self.assertIsNotNone(entry)
        self.assertEqual(entry.module, "news")


class DeveloperTests(TestCase):
    def setUp(self):
        self.client = client_for(make_staff("developer@example.com", "developer"))

    def test_developer_gets_integrations_but_not_site_content(self):
        self.assertEqual(self.client.get("/api/home/studio/content/homepage/").status_code, 403)
        self.assertEqual(self.client.post("/api/home/studio/content/homepage/publish/", {}, format="json").status_code, 403)
        self.assertEqual(self.client.get("/api/home/studio/integrations/").status_code, 200)
        self.assertEqual(self.client.put("/api/home/studio/integrations/", {"values": {}}, format="json").status_code, 200)

    def test_manager_reads_integrations_but_cannot_change_them(self):
        manager = client_for(make_staff("manager-int@example.com", "manager"))
        self.assertEqual(manager.get("/api/home/studio/integrations/").status_code, 200)
        self.assertEqual(manager.put("/api/home/studio/integrations/", {"values": {}}, format="json").status_code, 403)


class SiteContentTests(TestCase):
    def test_publish_needs_site_content_publish(self):
        editor = make_staff("site-editor@example.com", "marketing")
        editor = grant_role(editor, "marketing", revoked=["site_content.publish"])
        client = client_for(editor)
        draft = client.get("/api/home/studio/content/homepage/")
        self.assertEqual(draft.status_code, 200)
        response = client.post(
            "/api/home/studio/content/homepage/publish/",
            {"expected_updated_at": draft.json()["updated_at"]},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("publish", response.json()["detail"])

    def test_marketing_can_publish(self):
        client = client_for(make_staff("site-marketing@example.com", "marketing"))
        draft = client.get("/api/home/studio/content/homepage/").json()
        response = client.post(
            "/api/home/studio/content/homepage/publish/",
            {"expected_updated_at": draft["updated_at"]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)


class StateChangeTests(StudioAccessFixtures):
    """Body-driven state changes need publish / unpublish on top of edit."""

    def test_hiding_news_needs_unpublish_and_showing_needs_publish(self):
        user = grant_role(make_staff("news-mod@example.com", "marketing"), "marketing", revoked=["news.unpublish"])
        client = client_for(user)
        self.assertEqual(client.patch(f"/api/home/studio/news/{self.story.pk}/", {"is_hidden": True},
                                      format="json").status_code, 403)
        self.assertEqual(client.patch(f"/api/home/studio/news-sources/{self.source.pk}/", {"is_hidden": True},
                                      format="json").status_code, 403)
        self.story.is_hidden = True
        self.story.save(update_fields=["is_hidden"])
        response = client.patch(f"/api/home/studio/news/{self.story.pk}/", {"is_hidden": False}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.story.refresh_from_db()
        self.assertFalse(self.story.is_hidden)

    def test_resource_is_active_toggle_needs_publish_or_unpublish(self):
        user = grant_role(make_staff("res-editor@example.com", "marketing"), "marketing",
                          revoked=["resources.unpublish", "resources.publish"])
        client = client_for(user)
        url = f"/api/home/studio/resources/{self.resource.pk}/"
        self.assertEqual(client.patch(url, {"is_active": False}, format="json").status_code, 403)
        # Editing without changing the state needs only resources.edit.
        ok = client.patch(url, {"title": "Renamed", "is_active": True}, format="json")
        self.assertEqual(ok.status_code, 200, ok.content)
        # Creating a live resource is publishing it; a hidden draft is fine.
        live = client.post("/api/home/studio/resources/", {"title": "Live", "kind": "link", "link_url": "/buy"},
                           format="json")
        self.assertEqual(live.status_code, 403)
        hidden = client.post(
            "/api/home/studio/resources/",
            {"title": "Hidden", "kind": "link", "link_url": "/buy", "is_active": False},
            format="json",
        )
        self.assertEqual(hidden.status_code, 201, hidden.content)
        self.resource.refresh_from_db()
        self.assertTrue(self.resource.is_active)
        self.assertEqual(self.resource.title, "Renamed")

    def test_marketing_cannot_delete_promotions_but_manager_can(self):
        partner = Partner.objects.create(name="Lender")
        marketing = client_for(make_staff("promo-marketing@example.com", "marketing"))
        self.assertEqual(marketing.patch(f"/api/home/studio/incentives/{self.incentive.pk}/", {"is_active": False},
                                         format="json").status_code, 200)
        self.assertEqual(marketing.delete(f"/api/home/studio/partners/{partner.pk}/").status_code, 403)
        manager = client_for(make_staff("promo-manager@example.com", "manager"))
        self.assertEqual(manager.delete(f"/api/home/studio/partners/{partner.pk}/").status_code, 204)
