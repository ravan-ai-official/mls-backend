"""Studio roles on the mls Studio and admin endpoints (RBAC phase 1).

End to end through the URLs: each role reaches what its permissions allow and
gets 403 (audited) everywhere else; customers never get in.
"""
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from access.models import AuditLogEntry
from access.testing import grant_role, make_staff
from mls.models import Content, EstateProperty, ListingSubmission
from mls.tests_withdrawal_request import make_submission

Status = ListingSubmission.Status
API = "/api/mls"
MISSING = 999999

# Every mls Studio / admin route, with a method that changes or reads it.
STUDIO_REQUESTS = [
    ("get", f"{API}/studio/activity/"),
    ("get", f"{API}/studio/users/"),
    ("get", f"{API}/studio/users/export/"),
    ("get", f"{API}/studio/users/{MISSING}/"),
    ("delete", f"{API}/studio/users/{MISSING}/"),
    ("get", f"{API}/studio/users/{MISSING}/timeline/"),
    ("get", f"{API}/studio/users/{MISSING}/delete-preview/"),
    ("get", f"{API}/studio/featured/"),
    ("patch", f"{API}/studio/featured/"),
    ("get", f"{API}/studio/high-return/"),
    ("patch", f"{API}/studio/high-return/"),
    ("get", f"{API}/studio/precon/"),
    ("post", f"{API}/studio/precon/"),
    ("post", f"{API}/studio/precon/assets/"),
    ("get", f"{API}/studio/precon/{MISSING}/"),
    ("patch", f"{API}/studio/precon/{MISSING}/"),
    ("delete", f"{API}/studio/precon/{MISSING}/"),
    ("get", f"{API}/studio/precon/source/"),
    ("post", f"{API}/studio/precon/source/copy/"),
    ("get", f"{API}/studio/precon/source/{MISSING}/"),
    ("get", f"{API}/studio/submissions/"),
    ("get", f"{API}/studio/submissions/{MISSING}/"),
    ("patch", f"{API}/studio/submissions/{MISSING}/"),
    ("delete", f"{API}/studio/submissions/{MISSING}/"),
    ("post", f"{API}/studio/submissions/{MISSING}/decision/"),
    ("patch", f"{API}/studio/submissions/{MISSING}/precon/"),
    ("patch", f"{API}/studio/submissions/{MISSING}/feature/"),
    ("post", f"{API}/studio/submissions/{MISSING}/withdrawal/dismiss/"),
    ("post", f"{API}/precon-properties/bulk-upload/"),
    ("post", f"{API}/properties/upload-pre-conn/"),
    ("get", f"{API}/properties/"),
    ("post", f"{API}/estate-properties/"),
    ("patch", f"{API}/estate-properties/{MISSING}/"),
    ("delete", f"{API}/estate-properties/{MISSING}/"),
    ("post", f"{API}/estate-properties/media-upload/"),
    ("get", f"{API}/estate-properties/media-assets/"),
]


def _project(status=Content.DRAFT, title="Harbour Tower"):
    content = Content.objects.create(
        wp_id=Content.objects.count() + 91_000,
        content_type=Content.PROPERTY,
        title=title,
        slug=f"harbour-{Content.objects.count()}",
        status=status,
    )
    # A post_save signal creates the PreComProperty row.
    return content.property


@override_settings(PRECON_AUTO_GEOCODE=False)
class StudioRoleAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.customer = User.objects.create_user(email="customer@example.com", password="pw-123456789", is_active=True)
        cls.analyst = make_staff("analyst@example.com", "analyst")
        cls.marketing = make_staff("marketing@example.com", "marketing")
        cls.listing_data = make_staff("data@example.com", "listing_data")
        cls.support = make_staff("support@example.com", "support")
        cls.developer = make_staff("dev@example.com", "developer")
        cls.manager = make_staff("manager@example.com", "manager")
        cls.owner = make_staff("owner@example.com", "owner")

    def as_user(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def denials(self, user):
        return AuditLogEntry.objects.filter(action="access.denied", actor_id=user.pk, outcome="denied")

    # ------------------------------------------------------------ customers

    def test_customers_and_visitors_are_refused_everywhere(self):
        client = self.as_user(self.customer)
        anonymous = APIClient()
        for method, url in STUDIO_REQUESTS:
            with self.subTest(method=method, url=url):
                self.assertEqual(getattr(client, method)(url, {}, format="json").status_code, 403)
                self.assertEqual(getattr(anonymous, method)(url, {}, format="json").status_code, 401)

    # -------------------------------------------------------------- analyst

    def test_analyst_reads_studio_lists_but_cannot_write(self):
        project = _project()
        submission = make_submission(self.customer, status=Status.SUBMITTED)
        client = self.as_user(self.analyst)
        for url in (
            f"{API}/studio/precon/",
            f"{API}/studio/precon/{project.pk}/",
            f"{API}/studio/submissions/",
            f"{API}/studio/submissions/{submission.pk}/",
            f"{API}/studio/activity/",
            f"{API}/studio/featured/",
        ):
            self.assertEqual(client.get(url).status_code, 200, url)

        writes = [
            client.post(f"{API}/studio/precon/", {"title": "Nope"}, format="json"),
            client.patch(f"{API}/studio/precon/{project.pk}/", {"title": "Renamed"}, format="json"),
            client.delete(f"{API}/studio/precon/{project.pk}/"),
            client.patch(f"{API}/studio/submissions/{submission.pk}/", {"city": "Toronto"}, format="json"),
            client.post(f"{API}/studio/submissions/{submission.pk}/decision/", {"status": "approved"}, format="json"),
        ]
        self.assertEqual([r.status_code for r in writes], [403] * len(writes))
        self.assertEqual(Content.objects.get(pk=project.content_id).title, "Harbour Tower")
        submission.refresh_from_db()
        self.assertEqual((submission.status, submission.city), (Status.SUBMITTED, "Vaughan"))
        # Customer accounts are not an analyst's business.
        self.assertEqual(client.get(f"{API}/studio/users/").status_code, 403)
        self.assertGreaterEqual(self.denials(self.analyst).count(), len(writes) + 1)

    # ------------------------------------------------------------ marketing

    def test_marketing_cannot_touch_precon(self):
        project = _project()
        client = self.as_user(self.marketing)
        responses = [
            client.get(f"{API}/studio/precon/"),
            client.post(f"{API}/studio/precon/", {"title": "Nope"}, format="json"),
            client.patch(f"{API}/studio/precon/{project.pk}/", {"title": "Renamed"}, format="json"),
            client.post(f"{API}/studio/precon/assets/", {}, format="multipart"),
            client.post(f"{API}/precon-properties/bulk-upload/", {}, format="multipart"),
        ]
        self.assertEqual([r.status_code for r in responses], [403] * len(responses))
        self.assertEqual(Content.objects.get(pk=project.content_id).title, "Harbour Tower")
        entry = self.denials(self.marketing).filter(metadata__path=f"{API}/studio/precon/{project.pk}/").get()
        self.assertEqual((entry.module, entry.metadata["required"]), ("precon", ["precon.edit"]))

    # --------------------------------------------------------- listing data

    def test_listing_data_approves_submissions_but_cannot_export_customers(self):
        submission = make_submission(self.customer, status=Status.SUBMITTED)
        client = self.as_user(self.listing_data)
        response = client.post(
            f"{API}/studio/submissions/{submission.pk}/decision/", {"status": "approved", "notify": False}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.APPROVED)
        self.assertEqual(client.get(f"{API}/studio/users/export/").status_code, 403)
        self.assertEqual(client.get(f"{API}/studio/users/").status_code, 403)
        # Listing data has no submissions.delete.
        self.assertEqual(client.delete(f"{API}/studio/submissions/{submission.pk}/").status_code, 403)
        self.assertTrue(ListingSubmission.objects.filter(pk=submission.pk).exists())

    def test_bulk_upload_needs_every_non_destructive_precon_permission(self):
        self.assertEqual(
            self.as_user(self.analyst).post(f"{API}/precon-properties/bulk-upload/", {}, format="multipart").status_code,
            403,
        )
        no_archive = grant_role(make_staff("no-archive@example.com", "listing_data"), "listing_data", revoked=["precon.archive"])
        self.assertEqual(
            self.as_user(no_archive).post(f"{API}/precon-properties/bulk-upload/", {}, format="multipart").status_code,
            403,
        )
        # Past the permission check: no file sent.
        self.assertEqual(
            self.as_user(self.listing_data).post(f"{API}/precon-properties/bulk-upload/", {}, format="multipart").status_code,
            400,
        )

    # ------------------------------------------------------ state changes

    def test_publishing_a_project_needs_precon_publish(self):
        project = _project(status=Content.DRAFT)
        no_publish = grant_role(make_staff("no-publish@example.com", "manager"), "manager", revoked=["precon.publish"])
        url = f"{API}/studio/precon/{project.pk}/"
        refused = self.as_user(no_publish).patch(url, {"status": "publish"}, format="json")
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(Content.objects.get(pk=project.content_id).status, Content.DRAFT)
        entry = self.denials(no_publish).get()
        self.assertEqual(entry.metadata["required"], ["precon.publish"])
        # Other edits still work for them.
        self.assertEqual(self.as_user(no_publish).patch(url, {"title": "Renamed"}, format="json").status_code, 200)
        allowed = self.as_user(self.manager).patch(url, {"status": "publish"}, format="json")
        self.assertEqual(allowed.status_code, 200, allowed.content)
        self.assertEqual(Content.objects.get(pk=project.content_id).status, Content.PUBLISH)

    def test_estate_listing_writes_use_the_submissions_module(self):
        estate = EstateProperty.objects.create(listing_key="estate-rbac-1", property_title="Estate", publish_status="draft")
        url = f"{API}/estate-properties/{estate.pk}/"
        # Reads stay public.
        self.assertEqual(APIClient().get(url).status_code, 200)
        self.assertEqual(self.as_user(self.analyst).patch(url, {"property_title": "X"}, format="json").status_code, 403)
        # Listing data edits but has no submissions.add.
        data = self.as_user(self.listing_data)
        self.assertEqual(
            data.post(f"{API}/estate-properties/", {"listing_key": "estate-rbac-2"}, format="json").status_code, 403
        )
        no_publish = grant_role(make_staff("estate-np@example.com", "manager"), "manager", revoked=["submissions.publish"])
        self.assertEqual(self.as_user(no_publish).patch(url, {"publish_status": "publish"}, format="json").status_code, 403)
        estate.refresh_from_db()
        self.assertEqual(estate.publish_status, "draft")
        self.assertEqual(data.patch(url, {"publish_status": "publish"}, format="json").status_code, 200)
        estate.refresh_from_db()
        self.assertEqual(estate.publish_status, "publish")

    # ------------------------------------------------------------ customers

    def test_only_holders_of_customers_delete_can_erase_an_account(self):
        target = get_user_model().objects.create_user(email="target@example.com", password="pw-123456789", is_active=True)
        url = f"{API}/studio/users/{target.pk}/"
        preview = self.as_user(self.manager).get(f"{url}delete-preview/").json()
        self.assertFalse(preview["can_delete"])
        self.assertEqual(preview["reason"], "You don't have permission to delete Customer accounts.")
        self.assertEqual(self.as_user(self.manager).delete(url).status_code, 403)
        self.assertEqual(self.as_user(self.support).delete(url).status_code, 403)
        self.assertTrue(get_user_model().objects.filter(pk=target.pk).exists())

        self.assertTrue(self.as_user(self.owner).get(f"{url}delete-preview/").json()["can_delete"])
        self.assertEqual(self.as_user(self.owner).delete(url).status_code, 200)
        self.assertFalse(get_user_model().objects.filter(pk=target.pk).exists())
        entry = AuditLogEntry.objects.get(action="customers.delete")
        self.assertEqual((entry.actor_id, entry.target_id, entry.target_repr), (self.owner.pk, str(target.pk), "target@example.com"))

    def test_support_reads_customers_but_not_listing_tools(self):
        client = self.as_user(self.support)
        self.assertEqual(client.get(f"{API}/studio/users/").status_code, 200)
        self.assertEqual(client.get(f"{API}/studio/users/{self.customer.pk}/timeline/").status_code, 200)
        self.assertEqual(client.get(f"{API}/studio/users/export/").status_code, 403)
        self.assertEqual(client.get(f"{API}/studio/submissions/").status_code, 403)
        self.assertEqual(client.get(f"{API}/studio/featured/").status_code, 403)

    # --------------------------------------------------------- integrations

    def test_raw_ddf_pull_is_for_integrations(self):
        url = f"{API}/properties/"
        self.assertEqual(self.as_user(self.analyst).get(url).status_code, 403)
        self.assertEqual(self.as_user(self.listing_data).get(url).status_code, 403)
        upstream = mock.Mock(status_code=200)
        upstream.json.return_value = {"value": []}
        with mock.patch("mls.views.get_access_token", return_value="token"), mock.patch(
            "mls.views.requests.get", return_value=upstream
        ):
            for user in (self.developer, self.manager):
                self.assertEqual(self.as_user(user).get(url).status_code, 200, user.email)
