"""Studio import from the client's WordPress site, against a saved sample of
three real projects (no live calls)."""

import json
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from access.testing import grant_role, make_staff
from mls.models import ContentMeta, PreComProperty
from mls.serializers_studio import StudioPreconWriteSerializer
from mls.services import precon_wp_source as source
from mls.views_studio import save_precon

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "precon_wp_source"
POSTS = json.loads((FIXTURES / "properties.json").read_text(encoding="utf-8"))
MEDIA = json.loads((FIXTURES / "media.json").read_text(encoding="utf-8"))
BASE = "https://whitesmoke-walrus-553332.hostingersite.com/wp-json/wp/v2"


class FakeResponse:
    def __init__(self, data=None, status=200, headers=None, body=b""):
        self._data, self.status_code = data, status
        self.headers = headers or {}
        self._body = body

    def json(self):
        return self._data

    def iter_content(self, size):
        for start in range(0, len(self._body), size):
            yield self._body[start:start + size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def fake_get(url, params=None, **kwargs):
    params = params or {}
    if url == f"{BASE}/property":
        return FakeResponse(POSTS, headers={"X-WP-TotalPages": "1"})
    if url == f"{BASE}/media":
        wanted = {int(i) for i in str(params.get("include", "")).split(",") if i}
        return FakeResponse([m for m in MEDIA if m["id"] in wanted])
    if url.startswith("https://whitesmoke-walrus-553332.hostingersite.com/wp-content/"):
        return FakeResponse(headers={"Content-Type": "image/jpeg"}, body=b"\xff\xd8jpeg")
    return FakeResponse(status=404)


def post(wp_id):
    return next(p for p in POSTS if p["id"] == wp_id)


@override_settings(PRECON_WP_SOURCE_URL=BASE)
class MappingTests(SimpleTestCase):
    databases = []

    def test_freehold_towns_project(self):
        project = source.map_post(post(3193))
        self.assertEqual(project["title"], "Bridgelands, Woodbridge")
        self.assertEqual(project["builder"], "Arista Homes")
        self.assertEqual(project["city"], "Woodbridge")
        self.assertEqual(project["latitude"], "43.8630620")
        first = project["types"][0]["record"]
        self.assertEqual(first["name"], "Urban Towns")
        self.assertEqual(first["starting_price"], "779990")
        self.assertEqual((first["area_min"], first["area_max"]), ("1495", "1995"))
        self.assertEqual((first["bathrooms_min"], first["bathrooms_max"]), ("1.5", "2.5"))
        self.assertEqual(first["ownership"], "Freehold")
        self.assertEqual(first["signing_amount"], "20000")
        # "Contact us" placeholders are dropped, not imported as values.
        self.assertNotIn("parking", first)
        self.assertNotIn("incentives", first)
        self.assertIn("Premium Kitchen Package", first["notes"])
        self.assertEqual(project["types"][0]["deposits"][0], {"milestone": "With Signing", "amount": "20000"})
        self.assertIn("Lawford Park", project["amenities"])

    def test_percentage_deposits_and_condo_ownership(self):
        condo = source.map_post(post(2387))
        self.assertEqual(condo["city"], "Guelph")
        self.assertEqual(condo["types"][0]["record"]["ownership"], "Condominium")
        self.assertEqual(condo["types"][0]["deposits"][0]["percentage"], "5")
        towns = source.map_post(post(85539))
        balance = [row for row in towns["types"][0]["deposits"] if "Balance" in row["milestone"]]
        self.assertTrue(balance)
        self.assertEqual(balance[0]["percentage"], "2.5")

    def test_builder_and_placeholders(self):
        self.assertEqual(source._builder(["post-1", "tag-builder-remington-homes"]), "Remington Homes")
        self.assertEqual(source._value("Contact us"), "")
        self.assertEqual(source._value("St. David&#8217;s"), "St. David’s")


@override_settings(PRECON_WP_SOURCE_URL=BASE, PRECON_WP_SOURCE_CACHE_SECONDS=60)
@mock.patch("mls.services.precon_wp_source.requests.get", side_effect=fake_get)
class SourceApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = grant_role(
            get_user_model().objects.create_user(
                email="studio-import@example.com", password="safe-password-123", is_staff=True, is_active=True
            ),
            "manager",
        )
        cls.member = get_user_model().objects.create_user(
            email="member-import@example.com", password="safe-password-123", is_active=True
        )

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.client.force_authenticate(self.staff)

    def test_staff_only(self, _get):
        other = APIClient()
        other.force_authenticate(self.member)
        self.assertEqual(other.get("/api/mls/studio/precon/source/").status_code, 403)

    def test_marketing_cannot_import_and_analyst_only_reads(self, _get):
        copy = {"urls": ["https://whitesmoke-walrus-553332.hostingersite.com/a.jpg"]}
        marketing = APIClient()
        marketing.force_authenticate(make_staff("mkt-import@example.com", "marketing"))
        self.assertEqual(marketing.get("/api/mls/studio/precon/source/").status_code, 403)
        self.assertEqual(marketing.post("/api/mls/studio/precon/source/copy/", copy, format="json").status_code, 403)
        analyst = APIClient()
        analyst.force_authenticate(make_staff("analyst-import@example.com", "analyst"))
        self.assertEqual(analyst.get("/api/mls/studio/precon/source/").status_code, 200)
        self.assertEqual(analyst.post("/api/mls/studio/precon/source/copy/", copy, format="json").status_code, 403)

    def test_list(self, _get):
        body = self.client.get("/api/mls/studio/precon/source/").json()
        self.assertEqual(body["count"], 3)
        row = next(r for r in body["results"] if r["wp_id"] == 3193)
        self.assertEqual(row["home_type_count"], len(source.map_post(post(3193))["types"]))
        self.assertTrue(row["image_url"].startswith("https://whitesmoke-walrus-553332.hostingersite.com/"))
        self.assertIsNone(row["imported_id"])

    def test_list_is_cached(self, get):
        self.client.get("/api/mls/studio/precon/source/")
        calls = get.call_count
        self.client.get("/api/mls/studio/precon/source/")
        self.assertEqual(get.call_count - calls, 1)  # media for covers only; posts cached

    def test_unreachable_site_is_502(self, get):
        get.side_effect = source.requests.ConnectionError()
        response = self.client.get("/api/mls/studio/precon/source/")
        self.assertEqual(response.status_code, 502)
        self.assertIn("could not be reached", response.json()["detail"])

    def test_detail_payload_saves_as_a_valid_project(self, _get):
        response = self.client.get("/api/mls/studio/precon/source/3193/")
        self.assertEqual(response.status_code, 200)
        payload = response.json()["payload"]
        self.assertEqual(payload["status"], "draft")
        self.assertEqual(payload["meta"]["source_wp_id"], "3193")
        # Floor plans arrive as labelled documents tied to their home type.
        self.assertFalse([a for a in payload["attachments"] if "Floor Plans" in a["title"]])
        documents = json.loads(payload["meta"]["documents_json"])
        self.assertTrue(documents)
        types = json.loads(payload["meta"]["home_collections_json"])
        names = {t["name"] for t in types}
        self.assertTrue(all(d["group"] == "plans" and d["home_type"] in names for d in documents))
        self.assertNotIn("http", payload["meta"]["home_collections_json"])
        self.assertEqual(payload["meta"]["province"], "Ontario")
        self.assertEqual(payload["meta"]["last_updated"], "2026-11-24")
        self.assertTrue(payload["meta"]["closing_min"])

        serializer = StudioPreconWriteSerializer(data=payload)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        project = save_precon(None, serializer.validated_data)
        self.assertEqual(project.price, Decimal("779990"))
        self.assertIn(",townhouse,", project.home_types)
        self.assertIn(",freehold_townhouse,", project.home_types)
        self.assertEqual(project.occupancy_year, 2028)

        # Re-opening it now points at the project, so Studio updates it instead.
        cache.clear()
        again = self.client.get("/api/mls/studio/precon/source/3193/").json()
        self.assertEqual(again["imported_id"], project.pk)
        listed = self.client.get("/api/mls/studio/precon/source/").json()["results"]
        self.assertEqual(next(r for r in listed if r["wp_id"] == 3193)["imported_id"], project.pk)

    def test_public_api_never_shows_floor_plans(self, _get):
        payload = self.client.get("/api/mls/studio/precon/source/3193/").json()["payload"]
        serializer = StudioPreconWriteSerializer(data={**payload, "status": "publish"})
        self.assertTrue(serializer.is_valid(), serializer.errors)
        project = save_precon(None, serializer.validated_data)
        body = APIClient().get(f"/api/mls/precon-properties/{project.pk}/").json()
        titles = [a["title"] for a in body.get("attachments") or []]
        self.assertFalse(any("Floor Plans" in t for t in titles))
        self.assertTrue(body["has_floor_plan"])
        # Listed without their links; the links never reach the public API.
        self.assertNotIn("documents_json", body["meta"])
        self.assertTrue(body["documents"])
        self.assertTrue(all(set(d) == {"index", "group", "label", "home_type", "kind"} for d in body["documents"]))
        self.assertNotIn("wp-content", json.dumps(body["documents"]))

    def test_every_sample_project_validates(self, _get):
        for wp_id in (3193, 2387, 85539):
            with self.subTest(wp_id=wp_id):
                payload = self.client.get(f"/api/mls/studio/precon/source/{wp_id}/").json()["payload"]
                serializer = StudioPreconWriteSerializer(data=payload)
                self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_missing_project_is_404(self, _get):
        self.assertEqual(self.client.get("/api/mls/studio/precon/source/1/").status_code, 404)

    def test_copy_only_from_the_source_host(self, _get):
        with mock.patch("mls.views_precon_source.precon_asset_storage_configured", return_value=True):
            response = self.client.post(
                "/api/mls/studio/precon/source/copy/", {"urls": ["https://evil.example/x.jpg"]}, format="json"
            )
        self.assertEqual(response.status_code, 400)

    def test_copy_stores_files(self, _get):
        url = MEDIA[0]["source_url"]
        with mock.patch("mls.views_precon_source.precon_asset_storage_configured", return_value=True), mock.patch(
            "mls.services.precon_wp_source.upload_precon_asset", return_value="https://storage.example/x.jpg"
        ) as upload:
            response = self.client.post("/api/mls/studio/precon/source/copy/", {"urls": [url]}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["files"][url], {"url": "https://storage.example/x.jpg", "mime_type": "image/jpeg"})
        self.assertEqual(upload.call_args.kwargs["folder"], "precon/imported")
        self.assertEqual(response.json()["skipped"], {})

    @override_settings(PRECON_IMPORT_MAX_UPLOAD_MB=1)
    def test_copy_skips_files_it_cannot_take_and_keeps_the_rest(self, _get):
        small = MEDIA[0]["source_url"]
        host = "https://whitesmoke-walrus-553332.hostingersite.com/wp-content/uploads/"
        declared, streamed, page = host + "declared.pdf", host + "streamed.pdf", host + "page.html"

        def get(url, params=None, **kwargs):
            if url == declared:
                return FakeResponse(headers={"Content-Type": "application/pdf", "Content-Length": str(5 * 1024 * 1024)})
            if url == streamed:
                return FakeResponse(headers={"Content-Type": "application/pdf"}, body=b"x" * (2 * 1024 * 1024))
            if url == page:
                return FakeResponse(headers={"Content-Type": "text/html"}, body=b"<html>")
            return fake_get(url, params, **kwargs)

        with mock.patch("mls.views_precon_source.precon_asset_storage_configured", return_value=True), mock.patch(
            "mls.services.precon_wp_source.requests.get", side_effect=get
        ), mock.patch(
            "mls.services.precon_wp_source.upload_precon_asset", return_value="https://storage.example/x.jpg"
        ) as upload:
            response = self.client.post(
                "/api/mls/studio/precon/source/copy/", {"urls": [declared, small, streamed, page]}, format="json"
            )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(list(body["files"]), [small])
        self.assertEqual(set(body["skipped"]), {declared, streamed, page})
        self.assertIn("larger than 1 MB", body["skipped"][declared])
        self.assertIn("larger than 1 MB", body["skipped"][streamed])
        self.assertEqual(upload.call_count, 1)

    def test_copy_skips_a_file_storage_refuses(self, _get):
        from mls.services.precon_assets import PreconAssetStorageError

        url = MEDIA[0]["source_url"]
        with mock.patch("mls.views_precon_source.precon_asset_storage_configured", return_value=True), mock.patch(
            "mls.services.precon_wp_source.upload_precon_asset", side_effect=PreconAssetStorageError("no")
        ):
            response = self.client.post("/api/mls/studio/precon/source/copy/", {"urls": [url]}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"files": {}, "skipped": {url: "our storage did not accept it"}})


class ImportedLookupTests(TestCase):
    def test_imported_projects_maps_wp_ids(self):
        project = save_precon(None, {"title": "Imported", "meta": {"source_wp_id": "42"}})
        ContentMeta.objects.create(content=project.content, key="unrelated", value="x")
        self.assertEqual(source.imported_projects(), {42: project.pk})
        self.assertTrue(PreComProperty.objects.filter(pk=project.pk).exists())


class PerTypeFloorPlanTests(TestCase):
    """Each home type's floor plan is released on its own, still gated."""

    @classmethod
    def setUpTestData(cls):
        cls.project = save_precon(
            None,
            {
                "title": "Typed Plans",
                "status": "publish",
                "attachments": [
                    {"url": "https://storage.googleapis.com/b/cover.jpg", "title": "Cover", "mime_type": "image/jpeg"},
                    {"url": "https://storage.googleapis.com/b/towns.pdf", "title": "Urban Towns Floor Plans", "mime_type": "application/pdf"},
                    {"url": "https://storage.googleapis.com/b/singles.pdf", "title": "Singles Floor Plans", "mime_type": "application/pdf"},
                ],
                "meta": {
                    "home_collections_json": json.dumps(
                        [{"name": "Urban Towns", "floor_plan": "Urban Towns Floor Plans"},
                         {"name": "Singles", "floor_plan": "Singles Floor Plans"}]
                    )
                },
            },
        )
        cls.user = get_user_model().objects.create_user(
            email="buyer-plans@example.com", password="safe-password-123", is_active=True
        )
        cls.user.phone_verified = True
        cls.user.save(update_fields=["phone_verified"])

    def test_resolver_picks_the_type(self):
        from mls.serializers_precon import resolve_precon_document_url

        content = self.project.content
        self.assertEqual(resolve_precon_document_url(content, "floor_plan", "Singles"), "https://storage.googleapis.com/b/singles.pdf")
        self.assertEqual(resolve_precon_document_url(content, "floor_plan", "singles"), "https://storage.googleapis.com/b/singles.pdf")
        # The plan's stored title works too (the type may have been renamed).
        self.assertEqual(
            resolve_precon_document_url(content, "floor_plan", "Singles Floor Plans"), "https://storage.googleapis.com/b/singles.pdf"
        )
        # Never a non-floor-plan file, even by exact title.
        self.assertEqual(resolve_precon_document_url(content, "floor_plan", "Cover"), "https://storage.googleapis.com/b/towns.pdf")
        # Unknown type → the project's general floor plan (first "floor" file).
        self.assertEqual(resolve_precon_document_url(content, "floor_plan", "Nope"), "https://storage.googleapis.com/b/towns.pdf")

    @override_settings(ESTATE_DOCUMENT_ALLOWED_HOSTS=["storage.googleapis.com"])
    def test_intent_and_proxy_carry_the_type(self):
        client = APIClient()
        client.force_authenticate(self.user)
        response = client.post(
            f"/api/mls/precon-properties/{self.project.pk}/document-intent/",
            {"type": "floor_plan", "home_type": "Singles"},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        access = response.json()["access_url"]
        self.assertNotIn("singles.pdf", access)  # proxied, never the raw URL
        token = access.split("token=", 1)[1]
        upstream = mock.MagicMock(status_code=200, headers={"Content-Type": "application/pdf"})
        upstream.iter_content.return_value = [b"%PDF"]
        with mock.patch("mls.views_precon.requests.get", return_value=upstream) as get:
            APIClient().get("/api/mls/precon-properties/document-proxy/", {"token": token})
        self.assertEqual(get.call_args.args[0], "https://storage.googleapis.com/b/singles.pdf")

    def test_public_page_hides_every_plan(self):
        body = APIClient().get(f"/api/mls/precon-properties/{self.project.pk}/").json()
        self.assertEqual([a["title"] for a in body["attachments"]], ["Cover"])
        self.assertTrue(body["has_floor_plan"])


class LabelledDocumentTests(TestCase):
    """Section 09 of the client's form: labelled files, each released on its own."""

    @classmethod
    def setUpTestData(cls):
        cls.project = save_precon(
            None,
            {
                "title": "Labelled Docs",
                "status": "publish",
                "meta": {
                    "documents_json": json.dumps([
                        {"group": "plans", "label": "Townhome price list", "home_type": "Townhomes",
                         "url": "https://storage.googleapis.com/b/price.pdf", "mime_type": "application/pdf"},
                        {"group": "finishes", "label": "Site plan", "url": "https://storage.googleapis.com/b/site.png",
                         "mime_type": "image/png"},
                    ]),
                },
            },
        )
        cls.user = get_user_model().objects.create_user(
            email="buyer-docs@example.com", password="safe-password-123", is_active=True
        )
        cls.user.phone_verified = True
        cls.user.save(update_fields=["phone_verified"])

    def test_listed_without_links(self):
        body = APIClient().get(f"/api/mls/precon-properties/{self.project.pk}/").json()
        self.assertEqual(
            body["documents"],
            [
                {"index": 0, "group": "plans", "label": "Townhome price list", "home_type": "Townhomes", "kind": "pdf"},
                {"index": 1, "group": "finishes", "label": "Site plan", "home_type": "", "kind": "image"},
            ],
        )
        self.assertNotIn("documents_json", body["meta"])
        self.assertNotIn("storage.googleapis.com", json.dumps(body["meta"]))
        # The sidebar's "Price list" button finds it by its label.
        self.assertTrue(body["has_price_list"])

    @override_settings(ESTATE_DOCUMENT_ALLOWED_HOSTS=["storage.googleapis.com"])
    def test_each_document_is_released_on_its_own(self):
        client = APIClient()
        client.force_authenticate(self.user)
        url = f"/api/mls/precon-properties/{self.project.pk}/document-intent/"
        response = client.post(url, {"type": "document", "index": 1}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        token = response.json()["access_url"].split("token=", 1)[1]
        upstream = mock.MagicMock(status_code=200, headers={"Content-Type": "image/png"})
        upstream.iter_content.return_value = [b"png"]
        with mock.patch("mls.views_precon.requests.get", return_value=upstream) as get:
            APIClient().get("/api/mls/precon-properties/document-proxy/", {"token": token})
        self.assertEqual(get.call_args.args[0], "https://storage.googleapis.com/b/site.png")

        self.assertEqual(client.post(url, {"type": "document", "index": 5}, format="json").status_code, 404)
        self.assertEqual(client.post(url, {"type": "document", "index": "x"}, format="json").status_code, 400)

    def test_needs_a_verified_phone(self):
        client = APIClient()
        other = get_user_model().objects.create_user(email="nophone@example.com", password="safe-password-123", is_active=True)
        client.force_authenticate(other)
        response = client.post(
            f"/api/mls/precon-properties/{self.project.pk}/document-intent/", {"type": "document", "index": 0}, format="json"
        )
        self.assertEqual(response.status_code, 403)
