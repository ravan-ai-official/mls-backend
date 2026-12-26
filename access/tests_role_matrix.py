"""Every Studio endpoint against every default role (RBAC end-to-end matrix).

``MATRIX`` lists each Studio API call as (method, url, required, body). For
each of the seven default roles, plus a plain customer and an anonymous
visitor, the request must be:

- allowed (any status but 401/403) when the role holds ``required``, and
- refused (403, or 401/403 for anonymous) otherwise.

Ids in URLs point at records that don't exist (999999), so an allowed write
answers 404 or 400 and changes nothing; the permission check runs before the
view looks anything up. Writes to collection URLs send an empty or invalid
body, which an allowed role sees as 400.

``required`` is one of:

- a permission code, e.g. ``"precon.view"``
- ``AnyOf(...)`` / ``AllOf(...)`` of codes
- ``OWNER``: only the Owner (role editing, account actions, ownership transfer)
- ``SIGNED_IN``: any signed-in account (``/api/access/me/``)

``RouteCoverageTests`` fails when a Studio route (``access.tests_coverage``)
or an ``/api/access/`` route is missing from the table, so a new endpoint
can't skip this test.

The walkthrough tests sign in for real (password -> JWT) per role, read
``/api/auth/profile/`` and make allowed and refused calls with the token,
with ``ACCESS_REQUIRE_MFA`` off (as in production) and on.
"""
from __future__ import annotations

from dataclasses import dataclass
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient

from access import services
from access.catalogue import ALL_PERMISSIONS, DEFAULT_ROLES
from access.testing import make_staff
from access.tests_coverage import guarded_views

User = get_user_model()

ROLES = tuple(r["key"] for r in DEFAULT_ROLES)
ROLE_PERMS = {
    r["key"]: (ALL_PERMISSIONS if r["is_owner"] else frozenset(r["permissions"])) for r in DEFAULT_ROLES
}
MISSING = 999999


@dataclass(frozen=True)
class AnyOf:
    codes: tuple

    def __init__(self, *codes):
        object.__setattr__(self, "codes", codes)


@dataclass(frozen=True)
class AllOf:
    codes: tuple

    def __init__(self, *codes):
        object.__setattr__(self, "codes", codes)


OWNER = "<owner>"
SIGNED_IN = "<signed-in>"


def holds(role: str | None, required) -> bool:
    """Should ``role`` (None = customer) pass ``required``?"""
    if required == SIGNED_IN:
        return True
    if role is None:
        return False
    if required == OWNER:
        return role == "owner"
    perms = ROLE_PERMS[role]
    if isinstance(required, AnyOf):
        return any(c in perms for c in required.codes)
    if isinstance(required, AllOf):
        return all(c in perms for c in required.codes)
    return required in perms


M = MISSING
# (method, url, required, body)
MATRIX = (
    # ---------------------------------------------------------------- access
    ("GET", "/api/access/me/", SIGNED_IN, None),
    ("GET", "/api/access/me/logins/", SIGNED_IN, None),
    ("GET", "/api/access/mfa/status/", SIGNED_IN, None),
    ("GET", "/api/access/catalogue/", "team.view", None),
    ("GET", "/api/access/roles/", "team.view", None),
    ("POST", "/api/access/roles/", OWNER, {}),
    ("GET", "/api/access/roles/analyst/", "team.view", None),
    ("PATCH", "/api/access/roles/no-such-role/", OWNER, {}),
    ("DELETE", "/api/access/roles/no-such-role/", OWNER, None),
    ("GET", "/api/access/staff/", "team.view", None),
    ("POST", "/api/access/staff/", "team.add", {}),
    ("GET", f"/api/access/staff/{M}/", "team.view", None),
    ("PATCH", f"/api/access/staff/{M}/", "team.edit", {}),
    ("DELETE", f"/api/access/staff/{M}/", "team.delete", None),
    ("GET", f"/api/access/staff/{M}/logins/", AnyOf("team.view", "audit.view"), None),
    ("POST", f"/api/access/accounts/{M}/suspend/", OWNER, {}),
    ("POST", f"/api/access/accounts/{M}/reinstate/", OWNER, {}),
    ("POST", f"/api/access/accounts/{M}/revoke-sessions/", OWNER, {}),
    ("POST", f"/api/access/accounts/{M}/reset-mfa/", OWNER, {}),
    ("GET", "/api/access/audit/", "audit.view", None),
    ("GET", "/api/access/audit/verify/", "audit.view", None),
    ("GET", "/api/access/audit/export.csv", "audit.export", None),
    ("GET", "/api/access/audit/export/", "audit.export", None),
    ("GET", "/api/access/overview/", AnyOf("audit.view", "team.view"), None),
    # ------------------------------------------------- dashboard & customers
    ("GET", "/api/mls/studio/activity/", "dashboard.view", None),
    ("GET", "/api/mls/studio/users/", "customers.view", None),
    ("GET", "/api/mls/studio/users/export/", "customers.export", None),
    ("GET", f"/api/mls/studio/users/{M}/", "customers.view", None),
    ("DELETE", f"/api/mls/studio/users/{M}/", "customers.permanent_delete", None),
    ("POST", f"/api/mls/studio/users/{M}/archive/", "customers.delete", {}),
    ("POST", f"/api/mls/studio/users/{M}/restore/", "customers.delete", {}),
    ("GET", f"/api/mls/studio/users/{M}/timeline/", "customers.view", None),
    ("GET", f"/api/mls/studio/users/{M}/delete-preview/", "customers.view", None),
    # ------------------------------------------------------ listings & pins
    ("GET", "/api/mls/studio/featured/", "listings.view", None),
    ("PATCH", "/api/mls/studio/featured/", "listings.edit", {"bogus": True}),
    ("GET", "/api/mls/studio/high-return/", "listings.view", None),
    ("PATCH", "/api/mls/studio/high-return/", "listings.edit", {"bogus": True}),
    ("GET", "/api/mls/studio/rail-pins/sold-below/", "listings.view", None),
    ("PATCH", "/api/mls/studio/rail-pins/sold-below/", "listings.edit", {"bogus": True}),
    ("POST", "/api/mls/properties/upload-pre-conn/", "listings.edit", {}),
    ("GET", "/api/mls/properties/", "integrations.view", None),
    # ------------------------------------------------------------ pre-con
    ("GET", "/api/mls/studio/precon/", "precon.view", None),
    ("POST", "/api/mls/studio/precon/", "precon.add", {"title": ""}),
    ("POST", "/api/mls/studio/precon/assets/", AnyOf("precon.add", "precon.edit"), {}),
    ("GET", f"/api/mls/studio/precon/{M}/", "precon.view", None),
    ("PATCH", f"/api/mls/studio/precon/{M}/", "precon.edit", {}),
    ("DELETE", f"/api/mls/studio/precon/{M}/", "precon.delete", None),
    ("GET", "/api/mls/studio/precon/source/", "precon.view", None),
    ("POST", "/api/mls/studio/precon/source/copy/", AnyOf("precon.add", "precon.edit"), {}),
    ("GET", f"/api/mls/studio/precon/source/{M}/", "precon.view", None),
    ("POST", "/api/mls/precon-properties/bulk-upload/",
     AllOf("precon.add", "precon.edit", "precon.publish", "precon.unpublish", "precon.archive"), {}),
    # ------------------------------------------- submissions / assignments
    ("GET", "/api/mls/studio/submissions/", "submissions.view", None),
    ("GET", f"/api/mls/studio/submissions/{M}/", "submissions.view", None),
    ("PATCH", f"/api/mls/studio/submissions/{M}/", "submissions.edit", {}),
    ("DELETE", f"/api/mls/studio/submissions/{M}/", "submissions.delete", None),
    ("POST", f"/api/mls/studio/submissions/{M}/decision/", "submissions.edit", {}),
    ("PATCH", f"/api/mls/studio/submissions/{M}/precon/", "submissions.edit", {}),
    ("PATCH", f"/api/mls/studio/submissions/{M}/feature/", "submissions.edit", {}),
    ("POST", f"/api/mls/studio/submissions/{M}/withdrawal/dismiss/", "submissions.edit", {}),
    ("POST", "/api/mls/estate-properties/", "submissions.add", {}),
    ("PUT", f"/api/mls/estate-properties/{M}/", "submissions.edit", {}),
    ("PATCH", f"/api/mls/estate-properties/{M}/", "submissions.edit", {}),
    ("DELETE", f"/api/mls/estate-properties/{M}/", "submissions.delete", None),
    ("POST", "/api/mls/estate-properties/media-upload/", AnyOf("submissions.add", "submissions.edit"), {}),
    ("GET", "/api/mls/estate-properties/media-assets/", AnyOf("submissions.add", "submissions.edit"), None),
    ("GET", "/api/mls/estate-properties/cloudinary-assets/", AnyOf("submissions.add", "submissions.edit"), None),
    # --------------------------------------------------------- site content
    ("GET", "/api/home/studio/content/homepage/", "site_content.view", None),
    ("PUT", "/api/home/studio/content/no-such-doc/", "site_content.edit", {}),
    ("POST", "/api/home/studio/content/no-such-doc/publish/", "site_content.publish", {}),
    ("POST", "/api/home/studio/content/no-such-doc/discard/", "site_content.edit", {}),
    ("GET", "/api/home/studio/content/homepage/revisions/", "site_content.view", None),
    ("POST", "/api/home/studio/content/no-such-doc/restore/", "site_content.edit", {}),
    # ------------------------------------------------------------- media
    ("POST", "/api/home/studio/media/", "media.add", {}),
    ("GET", "/api/home/studio/community-images/", "media.view", None),
    ("POST", "/api/home/studio/community-images/", "media.add", {}),
    ("PATCH", "/api/home/studio/community-images/no-such-city/", "media.edit", {}),
    ("DELETE", "/api/home/studio/community-images/no-such-city/", "media.delete", None),
    ("POST", "/api/home/studio/resources/upload/", "media.add", {}),
    ("POST", "/api/home/studio/resources/upload-ticket/", "media.add", {}),
    ("POST", "/api/vlog/uploads/", "media.add", {}),
    # ------------------------------------------------------- integrations
    ("GET", "/api/home/studio/integrations/", "integrations.view", None),
    ("PUT", "/api/home/studio/integrations/", "integrations.edit", {"values": {}}),
    # --------------------------------------------------------- promotions
    ("GET", "/api/home/studio/sponsored/", "promotions.view", None),
    ("PUT", "/api/home/studio/sponsored/", "promotions.edit", {"brokerages": "not-a-list"}),
    ("GET", "/api/home/studio/sponsored/brokerages/", "promotions.view", None),
    ("GET", "/api/home/studio/sponsored/agents/", "promotions.view", None),
    ("GET", "/api/home/studio/incentives/", "promotions.view", None),
    ("POST", "/api/home/studio/incentives/", "promotions.add", {}),
    ("PATCH", f"/api/home/studio/incentives/{M}/", "promotions.edit", {}),
    ("DELETE", f"/api/home/studio/incentives/{M}/", "promotions.delete", None),
    ("GET", "/api/home/studio/partners/", "promotions.view", None),
    ("POST", "/api/home/studio/partners/", "promotions.add", {}),
    ("PATCH", f"/api/home/studio/partners/{M}/", "promotions.edit", {}),
    ("DELETE", f"/api/home/studio/partners/{M}/", "promotions.delete", None),
    # ---------------------------------------------------------- resources
    ("GET", "/api/home/studio/resources/", "resources.view", None),
    ("POST", "/api/home/studio/resources/", "resources.add", {}),
    ("PATCH", f"/api/home/studio/resources/{M}/", "resources.edit", {}),
    ("DELETE", f"/api/home/studio/resources/{M}/", "resources.delete", None),
    # --------------------------------------------------------------- news
    ("GET", "/api/home/studio/news/", "news.view", None),
    ("POST", "/api/home/studio/news/", "news.add", {}),
    ("PATCH", f"/api/home/studio/news/{M}/", "news.edit", {}),
    ("PATCH", f"/api/home/studio/news-sources/{M}/", "news.edit", {}),
    # --------------------------------------------------------------- blog
    ("GET", "/api/vlog/manage/", "blog.view", None),
    ("POST", "/api/vlog/manage/", "blog.add", {}),
    ("GET", "/api/vlog/manage/no-such-post/", "blog.view", None),
    ("PUT", "/api/vlog/manage/no-such-post/", "blog.edit", {}),
    ("PATCH", "/api/vlog/manage/no-such-post/", "blog.edit", {}),
    ("DELETE", "/api/vlog/manage/no-such-post/", "blog.delete", None),
    ("POST", "/api/vlog/categories/", "blog.add", {}),
    ("PUT", "/api/vlog/categories/no-such-category/", "blog.edit", {}),
    ("PATCH", "/api/vlog/categories/no-such-category/", "blog.edit", {}),
    ("DELETE", "/api/vlog/categories/no-such-category/", "blog.delete", None),
    # ------------------------------------------------------- team (legacy)
    ("GET", "/api/vlog/team/", "team.view", None),
    ("POST", "/api/vlog/team/", "team.add", {}),
    ("PATCH", f"/api/vlog/team/{M}/", "team.edit", {}),
    ("DELETE", f"/api/vlog/team/{M}/", "team.delete", None),
)

# Public reads on routes the coverage walk counts as Studio/admin routes:
# anyone, signed in or not, may GET them.
PUBLIC_READS = (
    "/api/vlog/categories/",
    "/api/vlog/categories/no-such-category/",
)


def _no_network(*args, **kwargs):
    raise OSError("Network access is blocked in the role matrix test.")


class _MatrixBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        services.ensure_default_roles()
        cls.users = {role: make_staff(f"{role}@matrix.test", role) for role in ROLES}
        cls.customer = User.objects.create_user(email="customer@matrix.test", password="pw-123456789", is_active=True)

    def setUp(self):
        # Studio views that call outside services (WordPress, DDF) must not
        # reach the network; a refused connection is an allowed-but-failed call.
        for target in ("socket.socket.connect", "socket.create_connection"):
            patcher = mock.patch(target, _no_network)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def client_for(user=None, token=None):
        client = APIClient()
        # A view that fails after the permission check (e.g. a missing
        # unmanaged table under SQLite) answers 500: still "allowed".
        client.raise_request_exception = False
        if token:
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        elif user is not None:
            client.force_authenticate(user)
        return client

    @staticmethod
    def send(client, method, url, body):
        fn = getattr(client, method.lower())
        if body is None:
            return fn(url)
        return fn(url, body, format="json")


class RoleMatrixTests(_MatrixBase):
    def assert_matrix(self, label, client, role):
        failures = []
        for method, url, required, body in MATRIX:
            allowed = holds(role, required)
            status = self.send(client, method, url, body).status_code
            if allowed and status in (401, 403):
                failures.append(f"{label}: {method} {url} should be allowed ({required}) but got {status}")
            elif not allowed and status != 403:
                failures.append(f"{label}: {method} {url} should be refused ({required}) but got {status}")
        self.assertEqual(failures, [], "\n" + "\n".join(failures))

    def test_each_default_role(self):
        for role in ROLES:
            with self.subTest(role=role):
                self.assert_matrix(role, self.client_for(self.users[role]), role)

    def test_customer_is_refused_everywhere_but_their_own_account(self):
        self.assert_matrix("customer", self.client_for(self.customer), None)

    def test_old_is_staff_flag_alone_is_a_customer(self):
        legacy = User.objects.create_user(
            email="legacy@matrix.test", password="pw-123456789", is_active=True, is_staff=True, can_author=True,
        )
        self.assert_matrix("is_staff without a role", self.client_for(legacy), None)

    def test_anonymous_gets_401_or_403_everywhere(self):
        client = self.client_for()
        failures = []
        for method, url, _required, body in MATRIX:
            status = self.send(client, method, url, body).status_code
            if status not in (401, 403):
                failures.append(f"anonymous: {method} {url} -> {status}")
        self.assertEqual(failures, [], "\n" + "\n".join(failures))

    def test_public_reads_stay_public(self):
        for url in PUBLIC_READS:
            self.assertNotIn(self.client_for().get(url).status_code, (401, 403), url)

    def test_suspended_member_gets_nothing(self):
        owner = make_staff("owner2@matrix.test", "owner")
        for role in ("owner", "manager", "analyst"):
            with self.subTest(role=role):
                user = make_staff(f"suspended-{role}@matrix.test", role)
                services.suspend_account(user, reason="matrix", actor=owner)
                user = User.objects.get(pk=user.pk)
                client = self.client_for(user)
                for method, url, required, body in MATRIX:
                    if required == SIGNED_IN:
                        continue
                    status = self.send(client, method, url, body).status_code
                    self.assertIn(status, (401, 403), f"suspended {role}: {method} {url} -> {status}")

    def test_suspended_member_token_is_refused(self):
        user = make_staff("suspended-token@matrix.test", "manager")
        token = _sign_in(self, user.email)
        User.objects.filter(pk=user.pk).update(suspended_at=timezone.now())
        client = self.client_for(token=token)
        self.assertEqual(client.get("/api/home/studio/news/").status_code, 401)
        self.assertEqual(client.get("/api/auth/profile/").status_code, 401)

    def test_per_person_overrides_change_the_answer(self):
        owner = self.users["owner"]
        analyst = make_staff("override@matrix.test", "analyst")
        analyst = User.objects.get(pk=analyst.pk)
        services.update_staff(analyst, granted=["blog.add"], revoked=["precon.view"], actor=owner)
        client = self.client_for(User.objects.get(pk=analyst.pk))
        self.assertEqual(client.get("/api/mls/studio/precon/").status_code, 403)
        self.assertNotIn(client.post("/api/vlog/manage/", {}, format="json").status_code, (401, 403))
        self.assertEqual(client.get("/api/vlog/manage/").status_code, 200)


class OwnerOnlyPowerTests(_MatrixBase):
    """Role editing and ownership transfer, with real bodies."""

    def test_only_the_owner_edits_roles(self):
        body = {"name": "Matrix role", "permissions": ["blog.view"]}
        for role in ROLES:
            with self.subTest(role=role):
                status = self.client_for(self.users[role]).post("/api/access/roles/", body, format="json").status_code
                if role == "owner":
                    self.assertEqual(status, 201)
                else:
                    self.assertEqual(status, 403)
        patch = {"permissions": ["blog.view", "news.view"]}
        for role in ROLES:
            with self.subTest(role=role, action="patch"):
                status = self.client_for(self.users[role]).patch(
                    "/api/access/roles/analyst/", patch, format="json"
                ).status_code
                self.assertEqual(status, 200 if role == "owner" else 403)

    def test_only_the_owner_transfers_ownership(self):
        target = make_staff("heir@matrix.test", "analyst")
        url = f"/api/access/staff/{target.pk}/"
        for role in ROLES:
            if role == "owner":
                continue
            with self.subTest(role=role):
                status = self.client_for(self.users[role]).patch(url, {"role": "owner"}, format="json").status_code
                self.assertEqual(status, 403)
                self.assertEqual(services.staff_profile(User.objects.get(pk=target.pk)).role.key, "analyst")
        response = self.client_for(self.users["owner"]).patch(url, {"role": "owner"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(services.staff_profile(User.objects.get(pk=target.pk)).role.key, "owner")

    def test_manager_runs_the_team_but_not_owners_managers_or_overrides(self):
        manager = self.client_for(self.users["manager"])
        analyst = make_staff("team-a@matrix.test", "analyst")
        self.assertEqual(
            manager.patch(f"/api/access/staff/{analyst.pk}/", {"role": "marketing"}, format="json").status_code, 200
        )
        self.assertEqual(
            manager.patch(f"/api/access/staff/{analyst.pk}/", {"role": "manager"}, format="json").status_code, 403
        )
        self.assertEqual(
            manager.patch(f"/api/access/staff/{analyst.pk}/", {"granted": ["audit.view"]}, format="json").status_code,
            403,
        )
        other_manager = make_staff("team-m@matrix.test", "manager")
        self.assertEqual(
            manager.patch(f"/api/access/staff/{other_manager.pk}/", {"role": "analyst"}, format="json").status_code,
            403,
        )
        self.assertEqual(manager.delete(f"/api/access/staff/{self.users['owner'].pk}/").status_code, 403)
        self.assertEqual(
            manager.patch(f"/api/access/staff/{self.users['manager'].pk}/", {"role": "analyst"},
                          format="json").status_code,
            403,
        )

    def test_view_only_integrations_hide_secret_values(self):
        from homepage.runtime_config import save_values

        save_values({"sendgridApiKey": "SG.secret-value", "siteUrl": "https://example.test"})

        def field(role, key):
            body = self.client_for(self.users[role]).get("/api/home/studio/integrations/").json()
            return next(f for f in body["fields"] if f["key"] == key)

        self.assertEqual(field("manager", "sendgridApiKey")["value"], "")
        self.assertEqual(field("manager", "sendgridApiKey")["status"], "console")
        self.assertEqual(field("manager", "siteUrl")["value"], "https://example.test")
        self.assertEqual(field("developer", "sendgridApiKey")["value"], "SG.secret-value")
        self.assertEqual(field("owner", "sendgridApiKey")["value"], "SG.secret-value")


class BodyGatedActionTests(_MatrixBase):
    """Actions decided by the request body (publish via PATCH), on real records."""

    def test_blog_publish_needs_blog_publish(self):
        from vlog.models import VlogPost

        for role in ROLES:
            perms = ROLE_PERMS[role]
            if "blog.add" not in perms:
                continue
            with self.subTest(role=role):
                client = self.client_for(self.users[role])
                created = client.post(
                    "/api/vlog/manage/", {"title": f"Draft by {role}", "content": "<p>x</p>"}, format="json"
                )
                self.assertEqual(created.status_code, 201, created.content)
                slug = created.json()["slug"]
                response = client.patch(f"/api/vlog/manage/{slug}/", {"status": VlogPost.PUBLISHED}, format="json")
                self.assertEqual(response.status_code, 200 if "blog.publish" in perms else 403, role)

    def test_precon_publish_and_archive_need_their_codes(self):
        owner = self.client_for(self.users["owner"])
        created = owner.post("/api/mls/studio/precon/", {"title": "Matrix Towers"}, format="json")
        self.assertEqual(created.status_code, 201, created.content)
        pk = created.json()["id"]
        for role in ROLES:
            perms = ROLE_PERMS[role]
            if "precon.edit" not in perms:
                continue
            with self.subTest(role=role):
                client = self.client_for(self.users[role])
                publish = client.patch(f"/api/mls/studio/precon/{pk}/", {"status": "publish"}, format="json")
                self.assertEqual(publish.status_code, 200 if "precon.publish" in perms else 403, publish.content)
                archive = client.patch(f"/api/mls/studio/precon/{pk}/", {"status": "archived"}, format="json")
                self.assertEqual(archive.status_code, 200 if "precon.archive" in perms else 403, archive.content)
                # Put it back for the next role.
                owner.patch(f"/api/mls/studio/precon/{pk}/", {"status": "draft"}, format="json")


# ---------------------------------------------------------------- walkthrough

def _sign_in(test, email, password="pw-123456789"):
    response = APIClient().post("/api/auth/login/", {"email": email, "password": password}, format="json")
    test.assertEqual(response.status_code, 200, response.content)
    body = response.json()
    test.assertIn("access", body, body)
    return body["access"]


# One allowed and one refused call per role, beyond the matrix: what a
# person in that job would actually try.
WALKTHROUGH = {
    "owner": (["/api/access/audit/", "/api/access/roles/", "/api/home/studio/integrations/"], []),
    "manager": (["/api/access/staff/", "/api/vlog/manage/", "/api/mls/studio/users/"],
                ["/api/access/audit/", "/api/mls/studio/users/export/"]),
    "marketing": (["/api/home/studio/content/homepage/", "/api/vlog/manage/", "/api/home/studio/news/"],
                  ["/api/mls/studio/precon/", "/api/access/staff/", "/api/mls/studio/users/"]),
    "listing_data": (["/api/mls/studio/precon/", "/api/mls/studio/submissions/", "/api/mls/studio/featured/"],
                     ["/api/vlog/manage/", "/api/home/studio/content/homepage/"]),
    "support": (["/api/mls/studio/users/", "/api/mls/studio/activity/"],
                ["/api/mls/studio/users/export/", "/api/mls/studio/precon/", "/api/vlog/manage/"]),
    "analyst": (["/api/mls/studio/precon/", "/api/vlog/manage/", "/api/mls/studio/submissions/"],
                ["/api/home/studio/content/homepage/", "/api/mls/studio/users/", "/api/access/staff/"]),
    "developer": (["/api/home/studio/integrations/", "/api/access/audit/"],
                  ["/api/access/audit/export/", "/api/access/staff/", "/api/vlog/manage/"]),
}


class SignInWalkthroughTests(_MatrixBase):
    """Password sign-in per role, then the profile and real calls with the JWT."""

    def test_every_role_signs_in_and_sees_its_own_permissions(self):
        for role in ROLES:
            with self.subTest(role=role):
                token = _sign_in(self, f"{role}@matrix.test")
                client = self.client_for(token=token)
                profile = client.get("/api/auth/profile/").json()
                self.assertTrue(profile["can_use_studio"])
                self.assertEqual(profile["studio_role"]["key"], role)
                self.assertEqual(profile["is_owner"], role == "owner")
                self.assertFalse(profile["is_suspended"])
                self.assertEqual(set(profile["studio_permissions"]), set(ROLE_PERMS[role]))
                me = client.get("/api/access/me/").json()
                self.assertEqual(set(me["permissions"]), set(ROLE_PERMS[role]))
                allowed, refused = WALKTHROUGH[role]
                for url in allowed:
                    self.assertEqual(client.get(url).status_code, 200, f"{role} {url}")
                for url in refused:
                    self.assertEqual(client.get(url).status_code, 403, f"{role} {url}")
                # A sample write, refused or allowed by the same rule.
                status = client.post("/api/home/studio/resources/", {}, format="json").status_code
                if "resources.add" in ROLE_PERMS[role]:
                    self.assertEqual(status, 400, role)
                else:
                    self.assertEqual(status, 403, role)

    def test_customer_profile_has_no_studio(self):
        token = _sign_in(self, "customer@matrix.test")
        client = self.client_for(token=token)
        profile = client.get("/api/auth/profile/").json()
        self.assertFalse(profile["can_use_studio"])
        self.assertEqual(profile["studio_permissions"], [])
        self.assertIsNone(profile["studio_role"])
        self.assertEqual(client.get("/api/mls/studio/precon/").status_code, 403)

    def test_full_matrix_with_real_tokens(self):
        for role in ("manager", "analyst"):
            with self.subTest(role=role):
                client = self.client_for(token=_sign_in(self, f"{role}@matrix.test"))
                RoleMatrixTests.assert_matrix(self, role, client, role)


@override_settings(ACCESS_REQUIRE_MFA=True)
class MfaOnWalkthroughTests(_MatrixBase):
    """With two-step verification required, a token without it opens nothing."""

    def test_password_sign_in_returns_a_challenge_not_tokens(self):
        response = APIClient().post(
            "/api/auth/login/", {"email": "manager@matrix.test", "password": "pw-123456789"}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.get("mfa_required"))
        self.assertNotIn("access", body)

    def test_token_without_mfa_is_refused_and_with_mfa_follows_the_role(self):
        from access.tokens import issue_tokens

        user = self.users["listing_data"]
        plain = self.client_for(token=issue_tokens(user, mfa=False)["access"])
        response = plain.get("/api/mls/studio/precon/")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "mfa_required")

        verified = self.client_for(token=issue_tokens(user, mfa=True)["access"])
        self.assertEqual(verified.get("/api/mls/studio/precon/").status_code, 200)
        self.assertEqual(verified.get("/api/vlog/manage/").status_code, 403)

    def test_customers_are_unaffected(self):
        from access.tokens import issue_tokens

        client = self.client_for(token=issue_tokens(self.customer, mfa=False)["access"])
        self.assertEqual(client.get("/api/auth/profile/").status_code, 200)
        self.assertEqual(client.get("/api/mls/studio/precon/").status_code, 403)


class RouteCoverageTests(TestCase):
    """The table names every Studio route, so none skips the matrix."""

    def test_every_studio_route_is_in_the_matrix(self):
        covered = {resolve(url.split("?")[0]).route for _m, url, _r, _b in MATRIX}
        covered |= {resolve(url).route for url in PUBLIC_READS}
        routes = {route for route, *_ in guarded_views()}
        from access.tests_coverage import iter_routes

        routes |= {
            route for route, _pattern in iter_routes()
            if route.startswith("api/access/") and not route.startswith("api/access/mfa/")
            and route != "api/access/reauth/"
        }
        missing = sorted(r for r in routes if r not in covered)
        self.assertEqual(missing, [], "Studio routes missing from MATRIX:\n  " + "\n  ".join(missing))

    def test_matrix_names_real_codes(self):
        for method, url, required, _body in MATRIX:
            codes = required.codes if isinstance(required, (AnyOf, AllOf)) else (required,)
            for code in codes:
                if code in (OWNER, SIGNED_IN):
                    continue
                self.assertIn(code, ALL_PERMISSIONS, f"{method} {url}")

