"""Assignment sales flow: emails, admin actions, seller file control, copy to draft,
restore dates, the pre-con "See all" count, and submit rules."""

import shutil
import tempfile
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from access.testing import grant_role
from mls.admin import ListingSubmissionAdmin
from mls.models import Content, ListingSubmission, ListingSubmissionMedia, PreComProperty, PropertyInquiry
from mls.services.inquiry_notifications import _admin_change_url, send_inquiry_email_to_realtor
from mls.services.saved_search_alerts import _fresh_non_mls_ids
from mls.services.unified_listings import filter_assignment_queryset
from mls.tests_withdrawal_request import make_submission

Status = ListingSubmission.Status

_MEDIA = tempfile.mkdtemp(prefix="submission-gaps-")
FILE_STORAGE = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


def clear_runtime_email_settings():
    """Connections saved by migrations would override the test's email settings."""
    from homepage import runtime_config
    from homepage.models import IntegrationSettings

    IntegrationSettings.objects.all().delete()
    runtime_config.invalidate()


def make_user(email, **extra):
    return get_user_model().objects.create_user(email=email, password="pw-123456789", is_active=True, **extra)


@override_settings(
    REALTOR_INBOX_EMAIL="team@example.com",
    PUBLIC_BACKEND_URL="https://api.example.com/",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class InquiryEmailTests(TestCase):
    def setUp(self):
        clear_runtime_email_settings()

    def test_admin_link_is_a_full_url(self):
        self.assertEqual(_admin_change_url(12), "https://api.example.com/admin/mls/propertyinquiry/12/change/")

    def test_the_team_email_is_actually_sent(self):
        inquiry = PropertyInquiry.objects.create(
            first_name="Pat", email="pat@example.com", intent="buy", message="Is it still available?"
        )
        send_inquiry_email_to_realtor(inquiry)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["team@example.com"])
        self.assertIn(f"https://api.example.com/admin/mls/propertyinquiry/{inquiry.pk}/change/", mail.outbox[0].body)
        inquiry.refresh_from_db()
        self.assertIsNotNone(inquiry.email_sent_at)
        self.assertEqual(inquiry.last_error or "", "")


@override_settings(
    REALTOR_INBOX_EMAIL="team@example.com", FRONTEND_URL="https://example.com", MEDIA_ROOT=_MEDIA, STORAGES=FILE_STORAGE
)
@mock.patch("mls.services.lead_ghl.push_lead_to_ghl")
class SellerSubmitTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(_MEDIA, ignore_errors=True)

    def setUp(self):
        clear_runtime_email_settings()
        self.owner = make_user("owner@example.com", phone_verified=True)
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def draft(self, status=Status.DRAFT, **extra):
        values = dict(ownership_confirmed=True, consent_to_advertise=True, asking_price=Decimal("899000"))
        values.update(extra)
        submission = make_submission(self.owner, status=status, **values)
        ListingSubmissionMedia.objects.create(
            submission=submission, media_type="photo", file=ContentFile(b"jpg", name="front.jpg")
        )
        return submission

    def submit(self, submission):
        return self.client.post(f"/api/mls/listing-submissions/{submission.pk}/submit/")

    def test_submit_emails_the_team_and_the_seller(self, _ghl):
        submission = self.draft()
        response = self.submit(submission)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([m.to for m in mail.outbox], [["team@example.com"], ["ana@example.com"]])
        team, seller = mail.outbox
        self.assertIn("New listing", team.subject)
        for text in ("Line 5", "1 Main St", "$899,000", "Owner", f"https://example.com/studio/assignments/{submission.pk}"):
            self.assertIn(text, team.body)
        self.assertIn("We received your listing", seller.subject)
        self.assertIn("What happens next", seller.body)
        submission.refresh_from_db()
        self.assertIsNotNone(submission.status_changed_at)

    def test_resubmitting_after_changes_goes_back_to_submitted_and_tells_the_team(self, _ghl):
        submission = self.draft(status=Status.NEEDS_CHANGES, review_note="Add a photo.")
        self.assertEqual(self.submit(submission).status_code, 200)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.SUBMITTED)
        self.assertIn("Resubmitted", mail.outbox[0].subject)
        self.assertIn("resubmitted", mail.outbox[0].body)

    def test_a_failed_email_never_fails_the_submit(self, _ghl):
        submission = self.draft()
        with mock.patch("mls.services.submission_notifications.send_mail", side_effect=RuntimeError("smtp down")):
            response = self.submit(submission)
        self.assertEqual(response.status_code, 200)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.SUBMITTED)

    def test_consent_to_advertise_is_required_for_an_assignment(self, _ghl):
        submission = self.draft(consent_to_advertise=False)
        response = self.submit(submission)
        self.assertEqual(response.status_code, 400)
        self.assertIn("consent to advertise", response.json()["detail"])
        self.assertIn("consent_to_advertise", response.json())
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.DRAFT)
        self.assertEqual(len(mail.outbox), 0)

    # ---- removing files --------------------------------------------------

    def test_owner_removes_a_file_and_the_stored_object(self, _ghl):
        submission = self.draft()
        media = submission.media.get()
        name = media.file.name
        self.assertTrue(default_storage.exists(name))
        response = self.client.delete(f"/api/mls/listing-submissions/{submission.pk}/media/{media.pk}/")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(ListingSubmissionMedia.objects.filter(pk=media.pk).exists())
        self.assertFalse(default_storage.exists(name))
        # The one-photo rule still applies at submit.
        response = self.submit(submission)
        self.assertEqual(response.status_code, 400)
        self.assertIn("photos", response.json())

    def test_only_the_owner_and_only_while_editable(self, _ghl):
        submission = self.draft()
        media = submission.media.get()
        url = f"/api/mls/listing-submissions/{submission.pk}/media/{media.pk}/"
        stranger = APIClient()
        stranger.force_authenticate(make_user("other@example.com"))
        self.assertEqual(stranger.delete(url).status_code, 404)
        ListingSubmission.objects.filter(pk=submission.pk).update(status=Status.SUBMITTED)
        self.assertEqual(self.client.delete(url).status_code, 400)
        self.assertTrue(ListingSubmissionMedia.objects.filter(pk=media.pk).exists())

    # ---- copy to a new draft --------------------------------------------

    def test_rejected_listing_copies_to_a_new_draft_with_its_own_files(self, _ghl):
        source = self.draft(status=Status.REJECTED, review_note="Wrong project.")
        response = self.client.post(f"/api/mls/listing-submissions/{source.pk}/copy/")
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertNotEqual(body["id"], source.pk)
        self.assertEqual(body["status"], Status.DRAFT)
        copy = ListingSubmission.objects.get(pk=body["id"])
        self.assertEqual(copy.submitted_by, self.owner)
        self.assertEqual((copy.project_name, copy.address_line_1, copy.asking_price), ("Line 5", "1 Main St", Decimal("899000")))
        self.assertEqual(copy.review_note, "")
        self.assertFalse(copy.publication_consent)
        source_file = source.media.get().file.name
        copy_file = copy.media.get().file.name
        self.assertNotEqual(source_file, copy_file)
        # Deleting the original's file leaves the copy's.
        source.media.get().file.delete(save=False)
        self.assertTrue(default_storage.exists(copy_file))

    def test_withdrawn_copies_but_live_listings_do_not(self, _ghl):
        withdrawn = self.draft(status=Status.WITHDRAWN)
        self.assertEqual(self.client.post(f"/api/mls/listing-submissions/{withdrawn.pk}/copy/").status_code, 201)
        live = self.draft(status=Status.APPROVED)
        self.assertEqual(self.client.post(f"/api/mls/listing-submissions/{live.pk}/copy/").status_code, 400)
        stranger = APIClient()
        stranger.force_authenticate(make_user("other@example.com"))
        self.assertEqual(stranger.post(f"/api/mls/listing-submissions/{withdrawn.pk}/copy/").status_code, 404)


@override_settings(FRONTEND_URL="https://example.com")
class StudioRulesTests(TestCase):
    def setUp(self):
        self.owner = make_user("owner@example.com")
        self.staff = grant_role(make_user("staff@example.com"), "manager")
        self.client = APIClient()
        self.client.force_authenticate(self.staff)

    def decide(self, submission, status, **body):
        return self.client.post(
            f"/api/mls/studio/submissions/{submission.pk}/decision/", {"status": status, **body}, format="json"
        )

    def test_needs_changes_cannot_be_approved(self):
        submission = make_submission(self.owner, status=Status.NEEDS_CHANGES)
        allowed = self.client.get(f"/api/mls/studio/submissions/{submission.pk}/").json()["allowed_decisions"]
        self.assertNotIn(Status.APPROVED, allowed)
        self.assertEqual(self.decide(submission, "approved").status_code, 409)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.NEEDS_CHANGES)

    def test_archive_and_restore_keep_the_publish_date(self):
        published = timezone.now() - timedelta(days=40)
        submission = make_submission(self.owner, reviewed_at=published, asking_price=Decimal("700000"))
        self.assertEqual(self.decide(submission, "archived").status_code, 200)
        submission.refresh_from_db()
        self.assertEqual(submission.reviewed_at, published)
        self.assertEqual(submission.status_before_archive, Status.APPROVED)
        since = timezone.now()
        self.assertEqual(self.decide(submission, "approved", notify=False).status_code, 200)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.APPROVED)
        self.assertEqual(submission.reviewed_at, published)
        self.assertGreaterEqual(submission.status_changed_at, since)
        # Not new to saved-search alerts either.
        self.assertEqual(_fresh_non_mls_ids("assignment", [submission.pk], since), set())

    def test_first_approval_still_stamps_the_publish_date(self):
        submission = make_submission(self.owner, status=Status.SUBMITTED)
        self.assertEqual(self.decide(submission, "approved", notify=False).status_code, 200)
        submission.refresh_from_db()
        self.assertIsNotNone(submission.reviewed_at)


@override_settings(FRONTEND_URL="https://example.com", EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
@mock.patch("mls.services.submission_transitions.ensure_assignment_coordinates")
class AdminBulkActionTests(TestCase):
    def setUp(self):
        self.owner = make_user("owner@example.com")
        self.model_admin = ListingSubmissionAdmin(ListingSubmission, admin.site)

    def run_action(self, action, user, *submissions):
        request = RequestFactory().post("/admin/mls/listingsubmission/")
        request.user = user
        with mock.patch.object(self.model_admin, "message_user") as message:
            getattr(self.model_admin, action)(request, ListingSubmission.objects.filter(pk__in=[s.pk for s in submissions]))
        return [call.args[1] for call in message.call_args_list]

    def test_approve_runs_the_studio_path_and_skips_what_the_rules_refuse(self, geocode):
        staff = grant_role(make_user("staff@example.com", is_staff=True), "manager")
        ready = make_submission(self.owner, status=Status.UNDER_REVIEW)
        waiting = make_submission(self.owner, status=Status.NEEDS_CHANGES)
        messages = self.run_action("approve", staff, ready, waiting)
        ready.refresh_from_db()
        waiting.refresh_from_db()
        self.assertEqual(ready.status, Status.APPROVED)
        self.assertEqual(ready.reviewed_by, staff)
        self.assertIsNotNone(ready.reviewed_at)
        self.assertEqual(waiting.status, Status.NEEDS_CHANGES)
        self.assertTrue(geocode.called)
        # The seller hears it, as from the Studio.
        self.assertEqual([m.to for m in mail.outbox], [["ana@example.com"]])
        self.assertTrue(any(text.startswith("1 submission(s) moved") for text in messages), messages)
        self.assertTrue(any(text.startswith("1 skipped") for text in messages), messages)

    def test_studio_permissions_are_checked(self, _geocode):
        # Can edit, can't publish.
        editor = grant_role(make_user("editor@example.com", is_staff=True), "manager", revoked=["submissions.publish"])
        submission = make_submission(self.owner, status=Status.UNDER_REVIEW)
        messages = self.run_action("approve", editor, submission)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.UNDER_REVIEW)
        self.assertTrue(any("role can't" in text for text in messages), messages)
        # No submissions access at all: nothing happens.
        outsider = make_user("outsider@example.com", is_staff=True)
        messages = self.run_action("mark_under_review", outsider, make_submission(self.owner, status=Status.SUBMITTED))
        self.assertEqual(ListingSubmission.objects.filter(status=Status.UNDER_REVIEW).count(), 1)
        self.assertTrue(any("permission" in text for text in messages), messages)

    def test_note_required_moves_are_skipped(self, _geocode):
        staff = grant_role(make_user("staff@example.com", is_staff=True), "manager")
        submission = make_submission(self.owner, status=Status.SUBMITTED)
        messages = self.run_action("reject", staff, submission)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.SUBMITTED)
        self.assertTrue(any("skipped" in text for text in messages), messages)


@override_settings(
    REALTOR_INBOX_EMAIL="team@example.com",
    FRONTEND_URL="https://example.com",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class ArchivedSellerEmailTests(TestCase):
    """An archived account gets no seller-facing email; the team still hears."""

    def setUp(self):
        clear_runtime_email_settings()
        self.owner = make_user("owner@example.com")

    def test_archived_submitter_gets_no_seller_email_but_the_team_does(self):
        from accounts.archive import archive_account
        from mls.services import submission_notifications as notes

        submission = make_submission(self.owner, status=Status.APPROVED)
        archive_account(self.owner)
        with self.assertLogs("mls.services.submission_notifications", level="INFO") as logs:
            self.assertFalse(notes.send_submission_decision_email(submission))
            self.assertFalse(notes.send_owner_withdrawal_email(submission, "confirmed"))
            self.assertFalse(notes.send_submission_received_email(submission))
        self.assertEqual(sum("account is archived" in line for line in logs.output), 3, logs.output)
        self.assertTrue(notes.notify_new_submission(submission))
        self.assertEqual([m.to for m in mail.outbox], [["team@example.com"]])

    def test_archived_account_owning_the_contact_email_is_skipped_too(self):
        from accounts.archive import archive_account, restore_account
        from mls.services import submission_notifications as notes

        contact = make_user("ana@example.com")
        submission = make_submission(self.owner, status=Status.APPROVED)
        archive_account(contact)
        self.assertFalse(notes.send_submission_decision_email(submission))
        self.assertEqual(mail.outbox, [])
        restore_account(contact)
        self.assertTrue(notes.send_submission_decision_email(submission))
        self.assertEqual([m.to for m in mail.outbox], [["ana@example.com"]])


class ProjectAssignmentCountTests(TestCase):
    def setUp(self):
        content = Content.objects.create(
            wp_id=880101, content_type=Content.PROPERTY, title="Line 5 Condos", slug="line-5-condos",
            status=Content.PUBLISH, published_at=timezone.now(),
        )
        self.project, _ = PreComProperty.objects.update_or_create(content=content, defaults={"address": "1 Main St"})
        owner = make_user("owner@example.com")
        priced = dict(asking_price=Decimal("800000"), precon_property=self.project)
        make_submission(owner, **priced)  # no photo: the /assignments grid still lists it
        make_submission(owner, **priced)
        make_submission(owner, precon_property=self.project)  # no price: not public
        make_submission(owner, status=Status.ARCHIVED, **priced)
        make_submission(owner, asking_price=Decimal("800000"))  # another project

    def test_see_all_count_matches_the_assignments_page(self):
        response = APIClient().get(
            "/api/mls/listing-submissions/public/", {"purpose": "assignment", "precon_property": self.project.pk}
        )
        page_count = filter_assignment_queryset({"precon_property": str(self.project.pk)}).count()
        self.assertEqual(page_count, 2)
        self.assertEqual(response.json()["count"], page_count)
