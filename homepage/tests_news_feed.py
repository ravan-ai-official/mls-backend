from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from access.testing import grant_role
from homepage.models import NewsArticle, NewsSource
from homepage.services import news


class PublicNewsTests(TestCase):
    def setUp(self):
        now = timezone.now()
        feed = NewsSource.objects.create(name="Feed", feed_url="https://example.com/feed")
        manual = NewsSource.objects.create(name="HomeAtlas", feed_url="manual://homeatlas", is_active=False)
        NewsArticle.objects.create(source=feed, title="With picture", url="https://example.com/a",
                                   image_url="https://example.com/a.jpg", published_at=now)
        NewsArticle.objects.create(source=feed, title="No picture", url="https://example.com/b",
                                   published_at=now + timedelta(minutes=1))
        NewsArticle.objects.create(source=feed, title="Hidden", url="https://example.com/c",
                                   image_url="https://example.com/c.jpg", published_at=now, is_hidden=True)
        NewsArticle.objects.create(source=manual, title="Hand entered", url="https://example.com/d",
                                   image_url="https://example.com/d.jpg", published_at=now + timedelta(minutes=2))

    def test_only_feed_stories_with_pictures_show(self):
        rows = APIClient().get("/api/home/news/?limit=10").json()["results"]
        self.assertEqual([row["title"] for row in rows], ["With picture"])

    def test_studio_cannot_add_news_by_hand(self):
        admin = get_user_model().objects.create_user(email="admin@example.com", password="x", is_active=True, is_staff=True)
        admin = grant_role(admin, "manager")
        client = APIClient()
        client.force_authenticate(admin)
        response = client.post("/api/home/studio/news/", {"title": "x", "url": "https://x.com"}, format="json")
        self.assertEqual(response.status_code, 405)
        story = NewsArticle.objects.get(title="With picture")
        response = client.patch(f"/api/home/studio/news/{story.pk}/", {"is_hidden": True}, format="json")
        self.assertEqual(response.status_code, 200)
        story.refresh_from_db()
        self.assertTrue(story.is_hidden)


class HiddenSourceTests(TestCase):
    """Studio → News: hide every story from one source, and show it again."""

    def setUp(self):
        now = timezone.now()
        self.kept = NewsSource.objects.create(name="Ratehub", feed_url="https://ratehub.example/feed")
        self.noisy = NewsSource.objects.create(name="Global News Money", feed_url="https://global.example/feed")
        NewsArticle.objects.create(source=self.kept, title="Kept story", url="https://ratehub.example/1",
                                   image_url="https://ratehub.example/1.jpg", published_at=now)
        for i in range(2):
            NewsArticle.objects.create(source=self.noisy, title=f"Noisy {i}", url=f"https://global.example/{i}",
                                       image_url=f"https://global.example/{i}.jpg",
                                       published_at=now + timedelta(minutes=i + 1))
        self.staff = APIClient()
        self.staff.force_authenticate(
            grant_role(get_user_model().objects.create_user(email="staff@example.com", password="x", is_active=True, is_staff=True))
        )

    def public_titles(self):
        return [row["title"] for row in APIClient().get("/api/home/news/?limit=10").json()["results"]]

    def test_hiding_a_source_hides_all_its_stories_and_showing_brings_them_back(self):
        self.assertEqual(len(self.public_titles()), 3)
        response = self.staff.patch(f"/api/home/studio/news-sources/{self.noisy.pk}/", {"is_hidden": True},
                                    format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["is_hidden"], True)
        self.assertEqual(response.json()["story_count"], 2)
        self.assertEqual(self.public_titles(), ["Kept story"])

        self.staff.patch(f"/api/home/studio/news-sources/{self.noisy.pk}/", {"is_hidden": False}, format="json")
        self.assertEqual(len(self.public_titles()), 3)

    def test_new_stories_from_a_hidden_source_stay_hidden(self):
        self.noisy.is_hidden = True
        self.noisy.save()
        NewsArticle.objects.create(source=self.noisy, title="Arrived later", url="https://global.example/new",
                                   image_url="https://global.example/new.jpg",
                                   published_at=timezone.now() + timedelta(hours=1))
        self.assertNotIn("Arrived later", self.public_titles())

    def test_studio_list_carries_sources_with_counts_and_each_storys_source(self):
        self.noisy.is_hidden = True
        self.noisy.save()
        body = self.staff.get("/api/home/studio/news/").json()
        sources = {row["name"]: row for row in body["sources"]}
        self.assertEqual(sources["Global News Money"]["story_count"], 2)
        self.assertTrue(sources["Global News Money"]["is_hidden"])
        self.assertFalse(sources["Ratehub"]["is_hidden"])
        noisy_story = next(row for row in body["results"] if row["title"] == "Noisy 0")
        self.assertEqual(noisy_story["source_id"], self.noisy.pk)
        self.assertTrue(noisy_story["source_hidden"])
        # Each story keeps its own flag; hiding the source does not rewrite it.
        self.assertFalse(noisy_story["is_hidden"])

    def test_only_staff_can_hide_a_source_and_it_takes_a_boolean(self):
        url = f"/api/home/studio/news-sources/{self.noisy.pk}/"
        self.assertIn(APIClient().patch(url, {"is_hidden": True}, format="json").status_code, (401, 403))
        self.assertEqual(self.staff.patch(url, {"is_hidden": "yes"}, format="json").status_code, 400)
        self.noisy.refresh_from_db()
        self.assertFalse(self.noisy.is_hidden)

    def test_the_public_payload_does_not_expose_studio_fields(self):
        row = APIClient().get("/api/home/news/?limit=1").json()["results"][0]
        self.assertNotIn("source_hidden", row)


class PageImageTests(TestCase):
    def test_reads_share_image_in_either_attribute_order(self):
        first = '<meta property="og:image" content="https://a.example/1.jpg">'
        second = '<meta content="https://a.example/2.jpg" name="twitter:image">'
        m1, m2 = news._META_IMAGE.search(first), news._META_IMAGE.search(second)
        self.assertEqual(m1.group(1) or m1.group(2), "https://a.example/1.jpg")
        self.assertEqual(m2.group(1) or m2.group(2), "https://a.example/2.jpg")
