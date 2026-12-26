"""Studio: archiving an assignment, and deleting a member's account."""

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from access.testing import grant_role
from mls.models import AccountDeletionLog, ListingSubmission, UserFavorite
from mls.tests_withdrawal_request import make_submission

Status = ListingSubmission.Status


@override_settings(FRONTEND_URL="https://example.com")
class ArchiveAssignmentTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.owner = User.objects.create_user(email="owner@example.com", password="pw-123456789", is_active=True)
        self.staff = grant_role(
            User.objects.create_user(email="staff@example.com", password="pw-123456789", is_active=True),
            "manager",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.staff)

    def decide(self, submission, status, **body):
        return self.client.post(
            f"/api/mls/studio/submissions/{submission.pk}/decision/",
            {"status": status, **body},
            format="json",
        )

    def test_archive_takes_a_live_listing_off_the_site_and_keeps_it(self):
        submission = make_submission(self.owner)
        self.assertIn("archived", self.client.get(f"/api/mls/studio/submissions/{submission.pk}/").json()["allowed_decisions"])
        response = self.decide(submission, "archived", notify=True)
        self.assertEqual(response.status_code, 200, response.content)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.ARCHIVED)
        self.assertFalse(submission.is_public)
        # No owner email for an archive, even when notify is on.
        self.assertEqual(len(mail.outbox), 0)
        listing = self.client.get("/api/mls/studio/submissions/", {"queue": "archived"}).json()
        self.assertEqual([row["id"] for row in listing["results"]], [submission.pk])
        self.assertEqual(listing["counts"]["archived"], 1)
        self.assertEqual(listing["counts"]["approved"], 0)

    def test_archived_listing_can_be_restored(self):
        submission = make_submission(self.owner, status=Status.ARCHIVED)
        allowed = self.client.get(f"/api/mls/studio/submissions/{submission.pk}/").json()["allowed_decisions"]
        self.assertEqual(sorted(allowed), ["approved", "under_review"])
        self.assertEqual(self.decide(submission, "approved", notify=False).status_code, 200)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Status.APPROVED)


class StudioDeleteUserTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.member = User.objects.create_user(email="member@example.com", password="pw-123456789", is_active=True)
        # A Manager allowed to delete customer accounts: not a full admin, so
        # deletion_refusal still keeps team accounts out of reach.
        self.staff = grant_role(
            User.objects.create_user(email="staff@example.com", password="pw-123456789", is_active=True),
            "manager",
            granted=["customers.delete", "customers.permanent_delete"],
        )
        self.admin = User.objects.create_user(
            email="admin@example.com", password="pw-123456789", is_active=True, is_staff=True, is_superuser=True
        )
        self.author = User.objects.create_user(
            email="author@example.com", password="pw-123456789", is_active=True, can_author=True
        )
        self.client = APIClient()

    def delete(self, user, **body):
        return self.client.delete(f"/api/mls/studio/users/{user.pk}/", body, format="json")

    def test_staff_delete_a_member_and_their_listings_move_to_them(self):
        UserFavorite.objects.create(user=self.member, property_key="X1")
        submission = make_submission(self.member)
        self.client.force_authenticate(self.staff)
        response = self.delete(self.member)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["listings_moved"], 1)
        self.assertFalse(get_user_model().objects.filter(pk=self.member.pk).exists())
        self.assertFalse(UserFavorite.objects.exists())
        submission.refresh_from_db()
        self.assertEqual(submission.submitted_by, self.staff)
        log = AccountDeletionLog.objects.get()
        self.assertEqual(
            (log.deleted_email, log.deleted_role, log.deleted_by, log.listings_moved, log.moved_to),
            ("member@example.com", "member", self.staff, 1, self.staff),
        )

    def test_admin_deletes_a_team_account_after_typing_their_email(self):
        submission = make_submission(self.author)
        self.client.force_authenticate(self.admin)
        refused = self.delete(self.author, transfer_to=self.staff.pk)
        self.assertEqual(refused.status_code, 400)
        response = self.delete(self.author, transfer_to=self.staff.pk, confirm_email="AUTHOR@example.com")
        self.assertEqual(response.status_code, 200)
        submission.refresh_from_db()
        self.assertEqual(submission.submitted_by, self.staff)
        self.assertEqual(AccountDeletionLog.objects.get().deleted_role, "author")

    def test_admin_can_delete_staff_and_another_admin(self):
        other_admin = get_user_model().objects.create_user(
            email="a2@example.com", password="pw-123456789", is_active=True, is_staff=True, is_superuser=True
        )
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.delete(self.staff, confirm_email="staff@example.com").status_code, 200)
        self.assertEqual(self.delete(other_admin, confirm_email="a2@example.com").status_code, 200)

    def test_listings_only_move_to_an_active_team_member(self):
        make_submission(self.member)
        other_member = get_user_model().objects.create_user(email="o@example.com", password="pw-123456789", is_active=True)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.delete(self.member, transfer_to=other_member.pk).status_code, 400)
        self.assertTrue(get_user_model().objects.filter(pk=self.member.pk).exists())

    def test_staff_cannot_delete_team_accounts_and_nobody_deletes_themselves(self):
        self.client.force_authenticate(self.staff)
        self.assertEqual(self.delete(self.author, confirm_email="author@example.com").status_code, 403)
        self.assertEqual(self.delete(self.staff).status_code, 400)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.delete(self.admin, confirm_email="admin@example.com").status_code, 400)
        self.assertTrue(get_user_model().objects.filter(pk=self.author.pk).exists())
        self.assertFalse(AccountDeletionLog.objects.exists())

    def test_the_last_admin_always_stays(self):
        from mls.views_user_activity import deletion_refusal

        lone = get_user_model().objects.create_user(
            email="lone@example.com", password="pw-123456789", is_active=True, is_staff=True, is_superuser=True
        )
        # A switched-off admin acting on the only active one.
        self.admin.is_active = False
        self.admin.save(update_fields=["is_active"])
        self.assertEqual(
            deletion_refusal(self.admin, lone),
            "This is the only admin account. Make someone else an admin first.",
        )
        self.admin.is_active = True
        self.admin.save(update_fields=["is_active"])
        self.assertIsNone(deletion_refusal(self.admin, lone))

    def test_preview_says_what_will_happen(self):
        make_submission(self.author)
        self.client.force_authenticate(self.admin)
        body = self.client.get(f"/api/mls/studio/users/{self.author.pk}/delete-preview/").json()
        self.assertTrue(body["can_delete"])
        self.assertTrue(body["is_team"])
        self.assertEqual(body["listings"], 1)
        self.assertEqual(body["default_recipient"], self.admin.pk)
        self.assertNotIn(self.author.pk, [r["id"] for r in body["recipients"]])
        self.client.force_authenticate(self.staff)
        body = self.client.get(f"/api/mls/studio/users/{self.author.pk}/delete-preview/").json()
        self.assertFalse(body["can_delete"])
        self.assertEqual(body["reason"], "Only a full admin can delete a team account.")

    def test_members_cannot_delete_accounts(self):
        self.client.force_authenticate(self.member)
        other = get_user_model().objects.create_user(email="o@example.com", password="pw-123456789", is_active=True)
        self.assertEqual(self.delete(other).status_code, 403)
        self.assertTrue(get_user_model().objects.filter(pk=other.pk).exists())
