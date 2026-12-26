"""Studio -> Users: archive (reversible) versus permanently delete."""

from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient

from access.models import AuditLogEntry
from access.testing import grant_role
from mls.models import AccountDeletionLog, ListingSubmission, SavedSearch, UserFavorite
from mls.services.unified_listings import public_assignments_queryset
from mls.tests_withdrawal_request import make_submission

User = get_user_model()
PASSWORD = "pw-123456789"
ARCHIVED_MESSAGE = "This account has been archived. Contact us to restore it."


def _user(email, **fields):
    return User.objects.create_user(email=email, password=PASSWORD, is_active=True, **fields)


class UserArchiveTests(TestCase):
    def setUp(self):
        self.owner = _user("owner@example.com", is_staff=True, is_superuser=True)
        self.member = _user("member@example.com")
        self.manager = grant_role(_user("manager@example.com"), "manager")
        self.support = grant_role(_user("support@example.com"), "support")
        self.client = APIClient()

    # helpers ---------------------------------------------------------------

    def as_user(self, user):
        self.client.force_authenticate(user)
        return self.client

    def archive(self, user, actor=None):
        return self.as_user(actor or self.owner).post(f"/api/mls/studio/users/{user.pk}/archive/", {}, format="json")

    def restore(self, user, actor=None):
        return self.as_user(actor or self.owner).post(f"/api/mls/studio/users/{user.pk}/restore/", {}, format="json")

    def login(self, email="member@example.com"):
        return APIClient().post("/api/auth/login/", {"email": email, "password": PASSWORD}, format="json")

    # round trip ------------------------------------------------------------

    def test_archive_then_restore_round_trip(self):
        UserFavorite.objects.create(user=self.member, property_key="X1")
        response = self.archive(self.member)
        self.assertEqual(response.status_code, 200, response.content)
        self.member.refresh_from_db()
        self.assertIsNotNone(self.member.archived_at)
        self.assertEqual(self.member.archived_by, self.owner)
        self.assertIsNotNone(self.member.tokens_valid_after)
        # Nothing erased.
        self.assertTrue(UserFavorite.objects.filter(user=self.member).exists())
        self.assertTrue(AuditLogEntry.objects.filter(action="customers.archive", target_id=str(self.member.pk)).exists())
        # Twice is refused.
        self.assertEqual(self.archive(self.member).status_code, 400)

        response = self.restore(self.member)
        self.assertEqual(response.status_code, 200, response.content)
        self.member.refresh_from_db()
        self.assertIsNone(self.member.archived_at)
        self.assertIsNone(self.member.archived_by)
        self.assertTrue(AuditLogEntry.objects.filter(action="customers.restore", target_id=str(self.member.pk)).exists())
        self.assertEqual(self.restore(self.member).status_code, 400)
        self.assertEqual(self.login().status_code, 200)

    # sign-in and tokens ----------------------------------------------------

    def test_archived_account_cannot_sign_in_and_its_tokens_are_refused(self):
        signed_in = self.login()
        self.assertEqual(signed_in.status_code, 200)
        access = signed_in.json()["access"]
        self.assertEqual(self.archive(self.member).status_code, 200)

        refused = self.login()
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json()["detail"], ARCHIVED_MESSAGE)
        self.assertEqual(refused.json()["code"], "account_archived")

        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        profile = api.get("/api/auth/profile/")
        self.assertEqual(profile.status_code, 401)
        self.assertEqual(profile.json()["code"], "account_archived")

        refresh = APIClient().post("/api/auth/token/refresh/", {"refresh": signed_in.json()["refresh"]}, format="json")
        self.assertIn(refresh.status_code, (401, 404))

    def test_every_token_route_refuses_an_archived_account(self):
        # Google, Facebook, email links and two-step verification all issue
        # tokens through get_tokens_for_user / _staff_mfa_challenge.
        from accounts.archive import archive_account
        from accounts.views import get_tokens_for_user, refuse_suspended

        archive_account(self.member, actor=self.owner)
        with self.assertRaises(PermissionDenied):
            get_tokens_for_user(self.member, method="google")
        with self.assertRaises(PermissionDenied):
            refuse_suspended(self.member, method="facebook")

    def test_archived_account_with_pending_deletion_is_not_restored_by_sign_in(self):
        from django.utils import timezone

        from accounts.deletion import purge_due_accounts

        self.member.deletion_scheduled_at = timezone.now() - timezone.timedelta(days=60)
        self.member.is_active = False
        self.member.save(update_fields=["deletion_scheduled_at", "is_active"])
        self.archive(self.member)
        self.assertEqual(self.login().status_code, 403)
        self.member.refresh_from_db()
        self.assertIsNotNone(self.member.deletion_scheduled_at)
        # ...and archiving keeps it from being purged.
        purge_due_accounts()
        self.assertTrue(User.objects.filter(pk=self.member.pk).exists())

    def test_archived_staff_lose_studio_permissions(self):
        from access.permissions import clear_cache, effective_permissions

        self.assertTrue(effective_permissions(self.manager))
        self.archive(self.manager)
        self.manager.refresh_from_db()
        clear_cache(self.manager)
        self.assertEqual(effective_permissions(self.manager), frozenset())

    # listings --------------------------------------------------------------

    def test_listings_are_hidden_while_archived_and_return_on_restore(self):
        # Coordinates set, so the detail view starts no background geocode.
        listing = make_submission(self.member, asking_price=650000, latitude=43.8, longitude=-79.5)
        public = APIClient()
        detail_url = f"/api/mls/listing-submissions/public/{listing.pk}/"

        def visible():
            return (
                public.get(detail_url).status_code == 200,
                listing.pk in [row["id"] for row in public.get("/api/mls/listing-submissions/public/").json()["results"]],
                public_assignments_queryset().filter(pk=listing.pk).exists(),
            )

        self.assertEqual(visible(), (True, True, True))
        self.archive(self.member)
        self.assertEqual(visible(), (False, False, False))
        listing.refresh_from_db()
        self.assertEqual(listing.status, ListingSubmission.Status.APPROVED)  # status untouched
        self.restore(self.member)
        self.assertEqual(visible(), (True, True, True))

    # alerts ----------------------------------------------------------------

    @override_settings(DEFAULT_FROM_EMAIL="noreply@example.com", FRONTEND_URL="https://example.com")
    def test_saved_search_alerts_skip_archived_accounts(self):
        from mls.services import saved_search_alerts

        SavedSearch.objects.create(user=self.member, name="Vaughan", alert_cadence=SavedSearch.ALERT_DAILY)
        match = [{"id": "1", "listing_key": "N1", "address": "1 Main St", "price": 1}]
        self.archive(self.member)
        with mock.patch.object(saved_search_alerts, "find_new_matches", return_value=match) as finder:
            report = saved_search_alerts.send_saved_search_alerts()
        self.assertEqual(report["checked"], 0)
        finder.assert_not_called()
        self.assertEqual(len(mail.outbox), 0)

    # permissions -----------------------------------------------------------

    def test_manager_and_support_cannot_archive_or_restore(self):
        for actor in (self.manager, self.support):
            self.assertEqual(self.archive(self.member, actor).status_code, 403)
        self.member.refresh_from_db()
        self.assertIsNone(self.member.archived_at)
        self.archive(self.member)
        for actor in (self.manager, self.support):
            self.assertEqual(self.restore(self.member, actor).status_code, 403)

    def test_permanent_delete_needs_its_own_permission(self):
        # customers.delete (archive) is not enough to erase.
        deleter = grant_role(_user("deleter@example.com"), "manager", granted=["customers.delete"])
        response = self.as_user(deleter).delete(f"/api/mls/studio/users/{self.member.pk}/", {}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertTrue(User.objects.filter(pk=self.member.pk).exists())
        self.assertEqual(self.archive(self.member, deleter).status_code, 200)

    @override_settings(ACCESS_REQUIRE_REAUTH=True, ACCESS_REQUIRE_MFA=False)
    def test_permanent_delete_needs_reauth(self):
        response = self.as_user(self.owner).delete(f"/api/mls/studio/users/{self.member.pk}/", {}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "reauth_required")
        self.assertTrue(User.objects.filter(pk=self.member.pk).exists())

        from access.permissions import make_reauth_token

        response = self.as_user(self.owner).delete(
            f"/api/mls/studio/users/{self.member.pk}/", {}, format="json",
            HTTP_X_REAUTH_TOKEN=make_reauth_token(self.owner),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(User.objects.filter(pk=self.member.pk).exists())

    # refusals --------------------------------------------------------------

    def test_nobody_archives_themselves(self):
        response = self.archive(self.owner, self.owner)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "You can't archive your own account.")

    def test_the_last_owner_is_never_archived(self):
        other = _user("other-owner@example.com", is_staff=True, is_superuser=True)
        # The only other admin is switched off: `other` is the last active one.
        self.owner.is_active = False
        self.owner.save(update_fields=["is_active"])
        from mls.views_user_activity import account_action_refusal

        self.assertEqual(
            account_action_refusal(self.owner, other, "archive"),
            "This is the only admin account. Make someone else an admin first.",
        )
        self.owner.is_active = True
        self.owner.save(update_fields=["is_active"])
        self.assertIsNone(account_action_refusal(self.owner, other, "archive"))

    def test_only_the_owner_archives_team_accounts(self):
        author = _user("author@example.com", can_author=True)
        deleter = grant_role(_user("deleter@example.com"), "manager", granted=["customers.delete"])
        response = self.archive(author, deleter)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "Only the Owner can archive a team account.")
        self.assertEqual(self.archive(author).status_code, 200)

    # delete an archived account --------------------------------------------

    def test_permanently_delete_an_archived_account(self):
        listing = make_submission(self.member)
        self.archive(self.member)
        response = self.as_user(self.owner).delete(f"/api/mls/studio/users/{self.member.pk}/", {}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(User.objects.filter(pk=self.member.pk).exists())
        listing.refresh_from_db()
        self.assertEqual(listing.submitted_by, self.owner)
        self.assertEqual(AccountDeletionLog.objects.get().deleted_email, "member@example.com")
        entry = AuditLogEntry.objects.get(action="customers.delete")
        self.assertTrue(entry.metadata["was_archived"])

    # preview and list ------------------------------------------------------

    def test_preview_reports_each_option(self):
        body = self.as_user(self.owner).get(f"/api/mls/studio/users/{self.member.pk}/delete-preview/").json()
        self.assertEqual(
            (body["archived"], body["can_archive"], body["can_restore"], body["can_permanently_delete"]),
            (False, True, False, True),
        )
        body = self.as_user(self.manager).get(f"/api/mls/studio/users/{self.member.pk}/delete-preview/").json()
        self.assertFalse(body["can_archive"])
        self.assertFalse(body["can_permanently_delete"])
        self.assertTrue(body["archive_reason"])
        self.assertTrue(body["permanent_delete_reason"])

        self.archive(self.member)
        body = self.as_user(self.owner).get(f"/api/mls/studio/users/{self.member.pk}/delete-preview/").json()
        self.assertEqual(
            (body["archived"], body["can_archive"], body["can_restore"], body["can_permanently_delete"]),
            (True, False, True, True),
        )
        self.assertTrue(body["archived_at"])

    def test_directory_hides_archived_by_default_and_filters_them(self):
        self.archive(self.member)
        client = self.as_user(self.owner)
        active = client.get("/api/mls/studio/users/").json()
        self.assertNotIn(self.member.pk, [row["id"] for row in active["results"]])
        self.assertEqual(active["summary"]["archived"], 1)
        archived = client.get("/api/mls/studio/users/", {"status": "archived"}).json()
        self.assertEqual([row["id"] for row in archived["results"]], [self.member.pk])
        self.assertTrue(archived["results"][0]["archived_at"])
        profile = client.get(f"/api/mls/studio/users/{self.member.pk}/").json()
        self.assertTrue(profile["account"]["archived_at"])

    def test_export_has_archived_on_column(self):
        self.archive(self.member)
        response = self.as_user(self.owner).get("/api/mls/studio/users/export/", {"status": "archived"})
        self.assertEqual(response.status_code, 200)
        content = b"".join(response.streaming_content).decode("utf-8-sig")
        header, *rows = [line for line in content.splitlines() if line]
        self.assertIn("Archived on", header.split(","))
        self.assertEqual(len(rows), 1)
        self.assertIn("member@example.com", rows[0])
