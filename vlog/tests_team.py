"""Legacy /api/vlog/team/ endpoints: same rules as access staff management.

Before RBAC any staff user could grant staff ("admin") to anyone, themselves
included. These tests pin the fix.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from access.models import AuditLogEntry
from access.permissions import make_reauth_token, role_of
from access.testing import make_staff

User = get_user_model()
TEAM = "/api/vlog/team/"


def client_for(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


def role_key(user):
    role = role_of(User.objects.get(pk=user.pk))
    return role.key if role is not None else None


class TeamEndpointTests(TestCase):
    def setUp(self):
        self.owner = make_staff("team-owner@example.com", "owner")
        self.manager = make_staff("team-manager@example.com", "manager")
        self.marketing = make_staff("team-marketing@example.com", "marketing")
        self.customer = User.objects.create_user(email="team-customer@example.com", password="x", is_active=True)

    # -- reading -----------------------------------------------------------

    def test_list_needs_team_view_and_shows_roles(self):
        response = client_for(self.manager).get(TEAM)
        self.assertEqual(response.status_code, 200)
        roles = {row["email"]: (row["role"] or {}).get("key") for row in response.json()}
        self.assertEqual(roles["team-marketing@example.com"], "marketing")
        self.assertEqual(roles["team-owner@example.com"], "owner")
        self.assertNotIn("team-customer@example.com", roles)
        self.assertEqual(client_for(self.marketing).get(TEAM).status_code, 403)
        self.assertEqual(client_for(self.customer).get(TEAM).status_code, 403)

    # -- escalation ----------------------------------------------------------

    def test_manager_cannot_make_anyone_owner(self):
        manager = client_for(self.manager)
        response = manager.patch(f"{TEAM}{self.marketing.pk}/", {"role": "owner"}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertIn("Owner", response.json()["detail"])
        self.assertEqual(role_key(self.marketing), "marketing")
        response = manager.post(TEAM, {"email": self.customer.email, "role": "owner"}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(role_key(self.customer))
        self.assertFalse(User.objects.get(pk=self.customer.pk).is_superuser)

    def test_manager_cannot_hand_out_admin_or_manager(self):
        manager = client_for(self.manager)
        for role in ("admin", "manager", "staff"):
            response = manager.post(TEAM, {"email": self.customer.email, "role": role}, format="json")
            self.assertEqual(response.status_code, 403, role)
            response = manager.patch(f"{TEAM}{self.marketing.pk}/", {"role": role}, format="json")
            self.assertEqual(response.status_code, 403, role)
        self.assertIsNone(role_key(self.customer))
        self.assertEqual(role_key(self.marketing), "marketing")
        self.assertFalse(User.objects.get(pk=self.customer.pk).is_staff)

    def test_manager_cannot_change_or_remove_another_manager_or_the_owner(self):
        other = make_staff("team-manager2@example.com", "manager")
        manager = client_for(self.manager)
        self.assertEqual(manager.patch(f"{TEAM}{other.pk}/", {"role": "author"}, format="json").status_code, 403)
        self.assertEqual(manager.delete(f"{TEAM}{other.pk}/").status_code, 403)
        self.assertEqual(manager.delete(f"{TEAM}{self.owner.pk}/").status_code, 403)
        self.assertEqual(role_key(other), "manager")
        self.assertEqual(role_key(self.owner), "owner")

    def test_marketing_cannot_add_team_members_at_all(self):
        marketing = client_for(self.marketing)
        for role in ("author", "analyst", "admin"):
            response = marketing.post(TEAM, {"email": self.customer.email, "role": role}, format="json")
            self.assertEqual(response.status_code, 403, role)
        self.assertEqual(marketing.patch(f"{TEAM}{self.manager.pk}/", {"role": "author"}, format="json").status_code, 403)
        self.assertEqual(marketing.delete(f"{TEAM}{self.manager.pk}/").status_code, 403)
        self.assertIsNone(role_key(self.customer))

    def test_nobody_can_change_their_own_role(self):
        for user, wanted in (
            (self.marketing, "admin"),
            (self.marketing, "owner"),
            (self.manager, "owner"),
            (self.owner, "marketing"),
        ):
            client = client_for(user)
            response = client.patch(f"{TEAM}{user.pk}/", {"role": wanted}, format="json")
            self.assertEqual(response.status_code, 403, (user.email, wanted))
        self.assertEqual(client_for(self.manager).delete(f"{TEAM}{self.manager.pk}/").status_code, 403)
        self.assertEqual(role_key(self.marketing), "marketing")
        self.assertEqual(role_key(self.manager), "manager")
        self.assertEqual(role_key(self.owner), "owner")

    def test_legacy_staff_flag_without_a_role_cannot_grant_anything(self):
        # The old hole: any is_staff account could make anyone (itself included) admin.
        legacy = User.objects.create_user(email="team-legacy@example.com", password="x", is_active=True, is_staff=True)
        client = client_for(legacy)
        self.assertEqual(client.post(TEAM, {"email": legacy.email, "role": "admin"}, format="json").status_code, 403)
        self.assertEqual(client.post(TEAM, {"email": self.customer.email, "role": "admin"},
                                     format="json").status_code, 403)
        self.assertIsNone(role_key(legacy))
        self.assertIsNone(role_key(self.customer))

    # -- what is allowed -----------------------------------------------------

    def test_manager_adds_and_removes_a_marketing_member(self):
        manager = client_for(self.manager)
        response = manager.post(TEAM, {"email": self.customer.email, "role": "author"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["role"]["key"], "marketing")
        self.assertEqual(role_key(self.customer), "marketing")
        self.assertTrue(AuditLogEntry.objects.filter(action="staff.add", target_id=str(self.customer.pk)).exists())

        response = manager.patch(f"{TEAM}{self.customer.pk}/", {"role": "analyst"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(role_key(self.customer), "analyst")

        self.assertEqual(manager.delete(f"{TEAM}{self.customer.pk}/").status_code, 204)
        self.assertIsNone(role_key(self.customer))
        self.assertFalse(User.objects.get(pk=self.customer.pk).is_staff)
        self.assertTrue(AuditLogEntry.objects.filter(action="staff.remove", target_id=str(self.customer.pk)).exists())

    def test_owner_can_make_a_manager(self):
        response = client_for(self.owner).patch(f"{TEAM}{self.marketing.pk}/", {"role": "admin"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(role_key(self.marketing), "manager")

    def test_bad_requests(self):
        manager = client_for(self.manager)
        self.assertEqual(manager.post(TEAM, {"email": "nobody@example.com"}, format="json").status_code, 404)
        self.assertEqual(manager.post(TEAM, {"role": "author"}, format="json").status_code, 400)
        self.assertEqual(manager.post(TEAM, {"email": self.customer.email, "role": "wizard"},
                                      format="json").status_code, 400)
        self.assertEqual(manager.post(TEAM, {"email": self.marketing.email, "role": "author"},
                                      format="json").status_code, 400)  # already on the team
        self.assertEqual(manager.patch(f"{TEAM}{self.customer.pk}/", {"role": "author"},
                                       format="json").status_code, 400)  # not on the team
        self.assertEqual(manager.delete(f"{TEAM}{self.customer.pk}/").status_code, 400)
        self.assertEqual(manager.patch(f"{TEAM}999999/", {"role": "author"}, format="json").status_code, 404)


REAUTH_REQUIRED_BODY = {"detail": "Please confirm it's you to continue.", "code": "reauth_required"}


@override_settings(ACCESS_REQUIRE_REAUTH=True)
class TeamEndpointReauthTests(TestCase):
    """Role changes and removals need a fresh re-auth, like /api/access/staff/."""

    def setUp(self):
        self.owner = make_staff("reauth-owner@example.com", "owner")
        self.marketing = make_staff("reauth-marketing@example.com", "marketing")

    def test_role_change_and_removal_need_reauth(self):
        owner = client_for(self.owner)
        url = f"{TEAM}{self.marketing.pk}/"
        reauth = {"HTTP_X_REAUTH_TOKEN": make_reauth_token(self.owner)}

        # The same role again changes nothing, so needs no re-auth.
        self.assertEqual(owner.patch(url, {"role": "author"}, format="json").status_code, 200)
        response = owner.patch(url, {"role": "analyst"}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), REAUTH_REQUIRED_BODY)
        self.assertEqual(role_key(self.marketing), "marketing")
        others = {"HTTP_X_REAUTH_TOKEN": make_reauth_token(self.marketing)}
        self.assertEqual(owner.patch(url, {"role": "analyst"}, format="json", **others).status_code, 403)
        response = owner.patch(url, {"role": "analyst"}, format="json", **reauth)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(role_key(self.marketing), "analyst")

        response = owner.delete(url)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), REAUTH_REQUIRED_BODY)
        self.assertEqual(role_key(self.marketing), "analyst")
        self.assertEqual(owner.delete(url, **reauth).status_code, 204)
        self.assertIsNone(role_key(self.marketing))
