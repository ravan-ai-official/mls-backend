"""Owner withdrawal archives the listing at once (nothing deleted); staff confirm or restore it."""

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from access.testing import grant_role
from mls.models import ListingSubmission

Status = ListingSubmission.Status


def make_submission(owner, status=Status.APPROVED, **extra):
    return ListingSubmission.objects.create(
        submitted_by=owner,
        submitter_type="owner",
        purpose="assignment",
        status=status,
        address_line_1="1 Main St",
        city="Vaughan",
        property_type="Detached home",
        project_name="Line 5",
        contact_name="Ana Lee",
        contact_email="ana@example.com",
        contact_phone="4165550100",
        publication_consent=True,
        submitted_at=timezone.now(),
        **extra,
    )


@override_settings(REALTOR_INBOX_EMAIL="team@example.com", FRONTEND_URL="https://example.com")
@mock.patch("mls.services.lead_ghl.push_lead_to_ghl")
class WithdrawalRequestTests(TestCase):
    def setUp(self):
        # Connections saved by migrations (lead inbox, From address) would
        # override this test's own email settings on every request.
        from homepage import runtime_config
        from homepage.models import IntegrationSettings

        IntegrationSettings.objects.all().delete()
        runtime_config.invalidate()
        User = get_user_model()
        self.owner = User.objects.create_user(email="owner@example.com", password="pw-123456789", is_active=True)
        self.staff = grant_role(
            User.objects.create_user(email="staff@example.com", password="pw-123456789", is_active=True, is_staff=True),
            "manager",
        )
        self.client = APIClient()

    def withdraw(self, submission, **body):
        self.client.force_authenticate(self.owner)
        return self.client.post(f"/api/mls/listing-submissions/{submission.pk}/withdraw/", body, format="json")

    def test_live_listing_is_archived_at_once_and_everyone_is_told(self, ghl):
        published = timezone.now() - timedelta(days=30)
        submission = make_submission(self.owner, reviewed_at=published)
        response = self.withdraw(submission, reason="Sold it privately")
        self.assertEqual(response.status_code, 200)
        submission.refresh_from_db()
        # Off the site straight away, nothing deleted, the old status kept.
        self.assertEqual(submission.status, Status.ARCHIVED)
        self.assertFalse(submission.is_public)
        self.assertTrue(submission.archived_for_withdrawal)
        self.assertEqual(submission.status_before_archive, Status.APPROVED)
        self.assertEqual(submission.reviewed_at, published)
        self.assertIsNotNone(submission.status_changed_at)
        self.assertIsNotNone(submission.withdrawal_requested_at)
        self.assertEqual(submission.withdrawal_reason, "Sold it privately")
        body = response.json()
        self.assertIsNotNone(body["withdrawal_requested_at"])
        self.assertTrue(body["archived_for_withdrawal"])
        self.assertEqual(self.client.get(f"/api/mls/listing-submissions/public/{submission.pk}/").status_code, 404)
        # The team is told, and the owner gets a confirmation.
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[0].to, ["team@example.com"])
        self.assertEqual(mail.outbox[1].to, ["ana@example.com"])
        self.assertIn("received your withdrawal request", mail.outbox[1].subject)
        self.assertIn("off our site right away", mail.outbox[1].body)
        self.assertNotIn("24 hours", mail.outbox[1].body)
        self.assertIn("Sold it privately", mail.outbox[0].body)
        self.assertIn("archived", mail.outbox[0].body)
        self.assertIn("/studio/assignments/", mail.outbox[0].body)
        self.assertTrue(ghl.called)

    def test_under_review_listing_is_archived_too(self, ghl):
        submission = make_submission(self.owner, status=Status.UNDER_REVIEW)
        self.withdraw(submission)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.ARCHIVED)
        self.assertEqual(submission.status_before_archive, Status.UNDER_REVIEW)

    def test_asking_twice_sends_one_request(self, ghl):
        submission = make_submission(self.owner)
        self.withdraw(submission)
        self.withdraw(submission)
        self.assertEqual(len(mail.outbox), 2)

    def test_draft_is_withdrawn_at_once_without_a_request(self, ghl):
        submission = make_submission(self.owner, status=Status.DRAFT)
        self.withdraw(submission)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.WITHDRAWN)
        self.assertIsNone(submission.withdrawal_requested_at)
        self.assertEqual(len(mail.outbox), 0)

    def test_archived_listing_cannot_be_withdrawn(self, ghl):
        # Already off the site, and the Studio would never act on the request.
        submission = make_submission(self.owner, status=Status.ARCHIVED)
        response = self.withdraw(submission, reason="Please remove")
        self.assertEqual(response.status_code, 400)
        submission.refresh_from_db()
        self.assertIsNone(submission.withdrawal_requested_at)
        self.assertEqual(len(mail.outbox), 0)

    def test_staff_confirm_or_restore_from_the_archived_and_withdrawals_queues(self, ghl):
        submission = make_submission(self.owner)
        other = make_submission(self.owner)
        self.withdraw(submission)
        self.client.force_authenticate(self.staff)

        queue = self.client.get("/api/mls/studio/submissions/", {"queue": "withdrawals"}).json()
        self.assertEqual(queue["counts"]["withdrawals"], 1)
        self.assertEqual(queue["counts"]["archived"], 1)
        self.assertEqual([row["id"] for row in queue["results"]], [submission.pk])
        self.assertTrue(queue["results"][0]["archived_for_withdrawal"])
        archived = self.client.get("/api/mls/studio/submissions/", {"queue": "archived"}).json()
        self.assertEqual([row["id"] for row in archived["results"]], [submission.pk])
        detail = self.client.get(f"/api/mls/studio/submissions/{submission.pk}/").json()
        # Confirm the withdrawal, or put back the status it had.
        self.assertEqual(sorted(detail["allowed_decisions"]), [Status.APPROVED, Status.WITHDRAWN])
        # No request, no Withdraw decision.
        other_detail = self.client.get(f"/api/mls/studio/submissions/{other.pk}/").json()
        self.assertNotIn(Status.WITHDRAWN, other_detail["allowed_decisions"])

        mail.outbox.clear()
        done = self.client.post(f"/api/mls/studio/submissions/{submission.pk}/decision/", {"status": "withdrawn"}, format="json")
        self.assertEqual(done.status_code, 200)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.WITHDRAWN)
        # The owner hears it is done; the row is kept.
        self.assertEqual(mail.outbox[0].to, ["ana@example.com"])
        self.assertTrue(ListingSubmission.objects.filter(pk=submission.pk).exists())
        refused = self.client.post(f"/api/mls/studio/submissions/{other.pk}/decision/", {"status": "withdrawn"}, format="json")
        self.assertEqual(refused.status_code, 409)

        self.client.force_authenticate(self.owner)
        self.withdraw(other)
        self.client.force_authenticate(self.staff)
        self.client.post(f"/api/mls/studio/submissions/{other.pk}/withdrawal/dismiss/")
        other.refresh_from_db()
        self.assertIsNone(other.withdrawal_requested_at)
        self.assertEqual(other.status, Status.APPROVED)
        self.assertFalse(other.archived_for_withdrawal)
        self.assertEqual(other.status_before_archive, "")

    def test_staff_restore_keeps_the_original_publish_date(self, ghl):
        published = timezone.now() - timedelta(days=30)
        submission = make_submission(self.owner, reviewed_at=published)
        self.withdraw(submission)
        mail.outbox.clear()
        response = self.decide(submission, status="approved", notify=False)
        self.assertEqual(response.status_code, 200, response.content)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.APPROVED)
        self.assertEqual(submission.reviewed_at, published)
        self.assertIsNone(submission.withdrawal_requested_at)
        # The owner always hears what became of the request.
        self.assertEqual(mail.outbox[0].to, ["ana@example.com"])
        self.assertIn("restored", mail.outbox[0].subject)

    def test_restore_goes_back_to_the_previous_status_only(self, ghl):
        submission = make_submission(self.owner, status=Status.NEEDS_CHANGES, review_note="Add a photo.")
        self.withdraw(submission)
        self.client.force_authenticate(self.staff)
        detail = self.client.get(f"/api/mls/studio/submissions/{submission.pk}/").json()
        self.assertEqual(sorted(detail["allowed_decisions"]), [Status.NEEDS_CHANGES, Status.WITHDRAWN])
        self.assertEqual(self.decide(submission, status="approved").status_code, 409)
        # No new note needed: the seller's note is put back with the status.
        self.assertEqual(self.decide(submission, status="needs_changes").status_code, 200)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.NEEDS_CHANGES)
        self.assertEqual(submission.review_note, "Add a photo.")

    # ---- gaps closed: approve/resubmit blocked, owner always told, cancel ----

    def decide(self, submission, **body):
        self.client.force_authenticate(self.staff)
        return self.client.post(f"/api/mls/studio/submissions/{submission.pk}/decision/", body, format="json")

    def legacy_request(self, status=Status.APPROVED, **extra):
        """A request made before withdrawals archived at once: the listing is still up."""
        return make_submission(self.owner, status=status, withdrawal_requested_at=timezone.now(), **extra)

    def test_pending_request_blocks_approval(self, ghl):
        submission = self.legacy_request(status=Status.UNDER_REVIEW)
        self.client.force_authenticate(self.staff)
        detail = self.client.get(f"/api/mls/studio/submissions/{submission.pk}/").json()
        self.assertNotIn(Status.APPROVED, detail["allowed_decisions"])
        response = self.decide(submission, status="approved")
        self.assertEqual(response.status_code, 409)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.UNDER_REVIEW)

    def test_pending_request_blocks_resubmitting(self, ghl):
        submission = self.legacy_request(status=Status.NEEDS_CHANGES, ownership_confirmed=True, consent_to_advertise=True)
        self.owner.phone_verified = True
        self.owner.save(update_fields=["phone_verified"])
        self.client.force_authenticate(self.owner)
        response = self.client.post(f"/api/mls/listing-submissions/{submission.pk}/submit/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("withdraw", response.json()["detail"])

    def test_deactivating_always_emails_the_owner(self, ghl):
        submission = make_submission(self.owner)
        self.withdraw(submission)
        mail.outbox.clear()
        self.decide(submission, status="withdrawn", notify=False)
        self.assertEqual([m.to for m in mail.outbox], [["ana@example.com"]])

    def test_archiving_a_pending_request_tells_the_owner_and_settles_it(self, ghl):
        submission = self.legacy_request()
        response = self.decide(submission, status="archived")
        self.assertEqual(response.status_code, 200)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.ARCHIVED)
        self.assertIsNone(submission.withdrawal_requested_at)
        self.assertEqual(mail.outbox[0].to, ["ana@example.com"])
        self.assertIn("taken off the site", mail.outbox[0].subject)

    def test_legacy_request_is_archived_when_asked_again(self, ghl):
        submission = self.legacy_request()
        self.withdraw(submission)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.ARCHIVED)
        self.assertEqual(submission.status_before_archive, Status.APPROVED)

    def test_dismissing_a_legacy_request_tells_the_owner(self, ghl):
        submission = self.legacy_request()
        self.client.force_authenticate(self.staff)
        self.client.post(f"/api/mls/studio/submissions/{submission.pk}/withdrawal/dismiss/")
        self.assertEqual(mail.outbox[0].to, ["ana@example.com"])
        self.assertIn("staying up", mail.outbox[0].subject)

    def test_owner_can_cancel_a_pending_request(self, ghl):
        published = timezone.now() - timedelta(days=30)
        submission = make_submission(self.owner, reviewed_at=published)
        self.withdraw(submission, reason="Sold")
        mail.outbox.clear()
        response = self.client.post(f"/api/mls/listing-submissions/{submission.pk}/withdraw/cancel/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["withdrawal_requested_at"])
        submission.refresh_from_db()
        self.assertIsNone(submission.withdrawal_requested_at)
        self.assertEqual(submission.withdrawal_reason, "")
        # Back as it was, and not "newly listed": the publish date is kept.
        self.assertEqual(submission.status, Status.APPROVED)
        self.assertEqual(submission.reviewed_at, published)
        self.assertFalse(submission.archived_for_withdrawal)
        self.assertTrue(submission.is_public)
        # The team hears it, so nobody deactivates the listing anyway.
        self.assertEqual(mail.outbox[0].to, ["team@example.com"])
        self.assertIn("back to approved", mail.outbox[0].body)
        # Nothing pending: cancelling again sends nothing.
        mail.outbox.clear()
        self.client.post(f"/api/mls/listing-submissions/{submission.pk}/withdraw/cancel/")
        self.assertEqual(len(mail.outbox), 0)
