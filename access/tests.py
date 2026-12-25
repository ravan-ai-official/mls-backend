"""Tests for Studio RBAC: catalogue, permissions, audit log, auth and /api/access/."""
from __future__ import annotations

import importlib
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock, skipUnless

from django.apps import apps as django_apps
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core import mail
from django.db import DatabaseError, connection, transaction
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from access import services
from access.audit import (
    compute_hash,
    diff,
    record,
    redact,
    verify_chain,
    verify_entries,
)
from access.authentication import token_revoked
from access.catalogue import (
    ALL_PERMISSIONS,
    DEFAULT_ROLES,
    MODULES,
    validate_permissions,
)
from access.models import AppendOnlyError, AuditLogEntry, Role, StaffProfile
from access.permissions import (
    IsOwner,
    ModulePermission,
    StudioMember,
    check,
    effective_permissions,
    is_owner,
    require,
    role_of,
    user_has,
)

User = get_user_model()
PASSWORD = "pw-Strong-12345"


def make_user(email, *, role=None, superuser=False, **extra):
    extra.setdefault("is_active", True)
    user = User.objects.create_user(email=email, password=PASSWORD, is_superuser=superuser, **extra)
    if role is not None:
        services.add_staff(user, role)
    return User.objects.get(pk=user.pk)


def bearer(user, age_seconds=0):
    token = AccessToken.for_user(user)
    if age_seconds:
        token.set_iat(at_time=timezone.now() - timedelta(seconds=age_seconds))
    return f"Bearer {token}"


def api(user=None, age_seconds=0):
    client = APIClient()
    if user is not None:
        client.credentials(HTTP_AUTHORIZATION=bearer(user, age_seconds))
    return client


def entries(**filters):
    return list(AuditLogEntry.objects.filter(**filters).order_by("id"))


class RolesMixin:
    @classmethod
    def setUpTestData(cls):
        services.ensure_default_roles()


# ===========================================================================
# Catalogue
# ===========================================================================

class CatalogueTests(SimpleTestCase):
    def test_modules_and_codes(self):
        keys = [m["key"] for m in MODULES]
        self.assertEqual(keys[0], "dashboard")
        self.assertNotIn("roles", keys)
        self.assertIn("precon.permanent_delete", ALL_PERMISSIONS)
        self.assertIn("listings.publish", ALL_PERMISSIONS)
        self.assertNotIn("listings.add", ALL_PERMISSIONS)
        self.assertNotIn("news.export", ALL_PERMISSIONS)
        self.assertEqual(
            next(m for m in MODULES if m["key"] == "media")["actions"],
            ["view", "add", "edit", "delete", "permanent_delete"],
        )

    def test_validate_permissions(self):
        self.assertEqual(
            validate_permissions(["team.view", "audit.view", "team.view"]),
            ["audit.view", "team.view"],
        )
        with self.assertRaises(ValueError) as ctx:
            validate_permissions(["team.view", "listings.add", "nope.x"])
        self.assertIn("listings.add", str(ctx.exception))
        self.assertIn("nope.x", str(ctx.exception))
        with self.assertRaises(ValueError):
            validate_permissions("team.view")

    def test_default_roles(self):
        roles = {r["key"]: r for r in DEFAULT_ROLES}
        self.assertEqual(
            [r["key"] for r in DEFAULT_ROLES],
            ["owner", "manager", "marketing", "listing_data", "support", "analyst", "developer"],
        )
        self.assertTrue(roles["owner"]["is_owner"])
        self.assertEqual(roles["owner"]["permissions"], [])
        manager = set(roles["manager"]["permissions"])
        for code in manager:
            module, action = code.split(".")
            self.assertNotIn(action, ("export", "permanent_delete"))
            self.assertNotIn(module, ("audit", "security", "backups"))
        self.assertIn("team.add", manager)
        self.assertIn("precon.delete", manager)
        self.assertNotIn("listings.delete", manager)
        self.assertFalse(any(c.endswith(".delete") for c in roles["marketing"]["permissions"]))
        self.assertEqual(
            sorted(roles["developer"]["permissions"]),
            ["audit.view", "dashboard.view", "integrations.edit", "integrations.view"],
        )
        self.assertEqual(
            sorted(roles["support"]["permissions"]),
            ["customers.view", "dashboard.view", "enquiries.edit", "enquiries.view"],
        )
        for role in DEFAULT_ROLES:
            self.assertTrue(set(role["permissions"]) <= ALL_PERMISSIONS, role["key"])


# ===========================================================================
# effective_permissions & friends
# ===========================================================================

class EffectivePermissionsTests(RolesMixin, TestCase):
    def test_role_union_granted_minus_revoked(self):
        user = make_user("m@example.com", role="marketing")
        profile = user.staff_access
        profile.granted = ["audit.view", "blog.delete"]
        profile.revoked = ["blog.publish"]
        profile.save()
        user = User.objects.get(pk=user.pk)
        perms = effective_permissions(user)
        self.assertIn("audit.view", perms)
        self.assertIn("blog.delete", perms)
        self.assertNotIn("blog.publish", perms)
        self.assertIn("blog.edit", perms)
        self.assertTrue(user_has(user, "audit.view"))
        self.assertIs(user._access_perms, perms)

    def test_unknown_granted_codes_are_ignored(self):
        user = make_user("x@example.com", role="analyst")
        StaffProfile.objects.filter(user=user).update(granted=["made.up"])
        user = User.objects.get(pk=user.pk)
        self.assertNotIn("made.up", effective_permissions(user))

    def test_owner_and_superuser_get_everything(self):
        owner = make_user("o@example.com", role="owner")
        self.assertEqual(effective_permissions(owner), ALL_PERMISSIONS)
        self.assertTrue(owner.is_superuser)
        self.assertTrue(is_owner(owner))
        superuser = make_user("su@example.com", superuser=True)
        self.assertEqual(effective_permissions(superuser), ALL_PERMISSIONS)
        # The post_save hook puts a superuser on the team as Owner.
        self.assertEqual(role_of(superuser).key, "owner")

    def test_suspended_inactive_and_customers_get_nothing(self):
        owner = make_user("o@example.com", role="owner")
        User.objects.filter(pk=owner.pk).update(suspended_at=timezone.now())
        owner = User.objects.get(pk=owner.pk)
        self.assertEqual(effective_permissions(owner), frozenset())
        self.assertFalse(is_owner(owner))
        self.assertFalse(owner.can_use_studio)
        manager = make_user("m@example.com", role="manager")
        User.objects.filter(pk=manager.pk).update(is_active=False)
        self.assertEqual(effective_permissions(User.objects.get(pk=manager.pk)), frozenset())
        customer = make_user("c@example.com")
        self.assertEqual(effective_permissions(customer), frozenset())
        self.assertFalse(customer.can_use_studio)
        self.assertIsNone(role_of(customer))
        from django.contrib.auth.models import AnonymousUser

        self.assertEqual(effective_permissions(AnonymousUser()), frozenset())

    def test_profile_keeps_is_staff_in_step(self):
        user = make_user("s@example.com", can_author=True)
        self.assertFalse(user.is_staff)
        self.assertFalse(user.can_use_studio)
        services.add_staff(user, "support")
        user = User.objects.get(pk=user.pk)
        self.assertTrue(user.is_staff)
        self.assertTrue(user.can_use_studio)
        services.remove_staff(user)
        user = User.objects.get(pk=user.pk)
        self.assertFalse(user.is_staff)
        self.assertFalse(user.can_author)
        self.assertIsNotNone(user.tokens_valid_after)
        self.assertFalse(user.can_use_studio)

    def test_deleting_a_profile_directly_clears_is_staff(self):
        user = make_user("d@example.com", role="analyst")
        user.staff_access.delete()
        self.assertFalse(User.objects.get(pk=user.pk).is_staff)


# ===========================================================================
# Permission classes and check()
# ===========================================================================

class _PreconView(APIView):
    permission_classes = [ModulePermission]
    access_module = "precon"
    access_actions = {"POST": "publish"}

    def get(self, request):
        return Response({"ok": True})

    def post(self, request):
        return Response({"ok": True})

    def delete(self, request):
        return Response({"ok": True})


class _CustomRequiredView(APIView):
    permission_classes = [ModulePermission]

    def get_required_permissions(self, request):
        return ["audit.view", "team.view"]

    def get(self, request):
        return Response({"ok": True})


class _RequireView(APIView):
    permission_classes = [require("audit.view")]

    def get(self, request):
        return Response({"ok": True})


class _RequireAnyView(APIView):
    permission_classes = [require("audit.view", "team.view", any_of=True)]

    def get(self, request):
        return Response({"ok": True})


class _OwnerView(APIView):
    permission_classes = [IsOwner]

    def get(self, request):
        return Response({"ok": True})


class _MemberView(APIView):
    permission_classes = [StudioMember]

    def get(self, request):
        return Response({"ok": True})


class PermissionClassTests(RolesMixin, TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.analyst = make_user("analyst@example.com", role="analyst")
        self.data = make_user("data@example.com", role="listing_data")
        self.manager = make_user("manager@example.com", role="manager")
        self.developer = make_user("dev@example.com", role="developer")
        self.owner = make_user("owner@example.com", role="owner")
        self.customer = make_user("customer@example.com")

    def call(self, view, method, user=None):
        request = getattr(self.factory, method)("/api/test/")
        if user is not None:
            force_authenticate(request, user=User.objects.get(pk=user.pk))
        return view.as_view()(request)

    def test_module_permission_maps_methods(self):
        self.assertEqual(self.call(_PreconView, "get", self.analyst).status_code, 200)
        self.assertEqual(self.call(_PreconView, "post", self.analyst).status_code, 403)
        self.assertEqual(self.call(_PreconView, "post", self.data).status_code, 200)
        # listing_data has no precon.delete; the manager has.
        self.assertEqual(self.call(_PreconView, "delete", self.data).status_code, 403)
        self.assertEqual(self.call(_PreconView, "delete", self.manager).status_code, 200)
        self.assertEqual(self.call(_PreconView, "delete", self.owner).status_code, 200)
        self.assertEqual(self.call(_PreconView, "get", self.customer).status_code, 403)

    def test_denials_are_audited(self):
        response = self.call(_PreconView, "post", self.analyst)
        self.assertEqual(
            str(response.data["detail"]),
            "You don't have permission to publish Pre-construction projects & builders.",
        )
        [entry] = entries(action="access.denied")
        self.assertEqual(entry.outcome, "denied")
        self.assertEqual(entry.module, "precon")
        self.assertEqual(entry.actor_id, self.analyst.pk)
        self.assertEqual(entry.actor_role, "analyst")
        self.assertEqual(entry.metadata["required"], ["precon.publish"])
        self.assertEqual(entry.metadata["view"], "_PreconView")

    def test_unauthenticated_is_401_and_not_audited(self):
        self.assertEqual(self.call(_PreconView, "get").status_code, 401)
        self.assertEqual(self.call(_RequireView, "get").status_code, 401)
        self.assertFalse(entries(action="access.denied"))

    def test_get_required_permissions_wins(self):
        self.assertEqual(self.call(_CustomRequiredView, "get", self.developer).status_code, 403)
        self.assertEqual(self.call(_CustomRequiredView, "get", self.owner).status_code, 200)

    def test_require_all_and_any(self):
        self.assertEqual(self.call(_RequireView, "get", self.developer).status_code, 200)
        self.assertEqual(self.call(_RequireView, "get", self.manager).status_code, 403)
        self.assertEqual(self.call(_RequireAnyView, "get", self.manager).status_code, 200)
        self.assertEqual(self.call(_RequireAnyView, "get", self.developer).status_code, 200)
        self.assertEqual(self.call(_RequireAnyView, "get", self.analyst).status_code, 403)
        self.assertEqual(require("audit.view").__name__, "require(audit.view)")
        with self.assertRaises(Exception):
            require("listings.add")

    def test_is_owner_and_studio_member(self):
        self.assertEqual(self.call(_OwnerView, "get", self.owner).status_code, 200)
        self.assertEqual(self.call(_OwnerView, "get", self.manager).status_code, 403)
        self.assertEqual(self.call(_MemberView, "get", self.analyst).status_code, 200)
        self.assertEqual(self.call(_MemberView, "get", self.customer).status_code, 403)
        self.assertEqual(len(entries(action="access.denied")), 2)

    def test_check_raises_and_records(self):
        request = self.factory.patch("/api/mls/studio/thing/1/")
        request.user = User.objects.get(pk=self.analyst.pk)
        check(request, "precon.view")  # allowed: no exception, no entry
        self.assertFalse(entries(action="access.denied"))
        with self.assertRaises(PermissionDenied) as ctx:
            check(request, "precon.publish")
        self.assertIn("publish Pre-construction", str(ctx.exception.detail))
        [entry] = entries(action="access.denied")
        self.assertEqual(entry.metadata["required"], ["precon.publish"])
        self.assertEqual(entry.metadata["path"], "/api/mls/studio/thing/1/")
        self.assertTrue(request._audit_recorded)
        self.assertTrue(request._audit_denied)


# ===========================================================================
# Audit log
# ===========================================================================

class AuditLogTests(RolesMixin, TestCase):
    def test_hash_chain_and_verify(self):
        first = record(action="test.one", metadata={"n": 1})
        second = record(action="test.two", changes={"a": {"from": 1, "to": 2}})
        self.assertEqual(first.prev_hash, "")
        self.assertEqual(second.prev_hash, first.hash)
        self.assertEqual(len(first.hash), 64)
        result = verify_chain()
        self.assertEqual(result, {"ok": True, "checked": 2, "first_broken_id": None})
        self.assertEqual(verify_chain(limit=1), {"ok": True, "checked": 1, "first_broken_id": None})

    def test_stored_values_hash_the_same_after_a_round_trip(self):
        user = make_user("hash@example.com", role="manager")
        rf = RequestFactory()
        request = rf.post("/api/x/", HTTP_X_FORWARDED_FOR="203.0.113.9, 10.0.0.1",
                          HTTP_USER_AGENT="UA " + "x" * 400)
        request.user = user
        record(request, action="test.rt", target=user,
               metadata={"f": 1.5, "big": 1e16, "nan": float("nan"), "nul": "a\x00b",
                         "when": timezone.now(), "nested": {"set": {3, 1, 2}}})
        entry = AuditLogEntry.objects.get(action="test.rt")
        self.assertEqual(entry.ip, "203.0.113.9")
        self.assertEqual(len(entry.user_agent), 255)
        self.assertEqual(entry.target_type, "accounts.user")
        self.assertEqual(entry.target_id, str(user.pk))
        self.assertEqual(entry.target_repr, "hash@example.com")
        self.assertEqual(entry.actor_role, "manager")
        self.assertTrue(verify_chain()["ok"])

    def test_verify_detects_tampering_in_memory(self):
        rows = []
        prev = ""
        for i in range(3):
            fields = {
                "id": i + 1, "created_at": timezone.now(), "actor_id": 1, "actor_email": "a@b.c",
                "actor_role": "owner", "action": f"t.{i}", "module": "", "target_type": "",
                "target_id": "", "target_repr": "", "changes": {}, "metadata": {"i": i},
                "ip": None, "user_agent": "", "outcome": "success", "prev_hash": prev,
            }
            fields["hash"] = compute_hash(fields)
            prev = fields["hash"]
            rows.append(fields)
        self.assertTrue(verify_entries(rows)["ok"])
        rows[1]["metadata"] = {"i": 99}
        self.assertEqual(verify_entries(rows), {"ok": False, "checked": 2, "first_broken_id": 2})
        rows[1]["metadata"] = {"i": 1}
        del rows[1]  # a removed row breaks the link
        self.assertEqual(verify_entries(rows)["first_broken_id"], 3)

    def test_model_guards(self):
        entry = record(action="test.guard")
        entry.action = "changed"
        with self.assertRaises(AppendOnlyError):
            entry.save()
        with self.assertRaises(AppendOnlyError):
            entry.delete()
        with self.assertRaises(AppendOnlyError):
            AuditLogEntry.objects.all().delete()
        with self.assertRaises(AppendOnlyError):
            AuditLogEntry.objects.filter(pk=entry.pk).update(action="x")
        self.assertEqual(AuditLogEntry.objects.get(pk=entry.pk).action, "test.guard")

    @skipUnless(connection.vendor == "postgresql", "Postgres trigger")
    def test_trigger_blocks_update_and_delete(self):
        entry = record(action="test.trigger")
        for sql in (
            "UPDATE access_auditlogentry SET action = 'x' WHERE id = %s",
            "DELETE FROM access_auditlogentry WHERE id = %s",
        ):
            with self.assertRaises(DatabaseError) as ctx:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute(sql, [entry.pk])
            self.assertIn("append-only", str(ctx.exception))
        self.assertTrue(AuditLogEntry.objects.filter(pk=entry.pk, action="test.trigger").exists())

    @skipUnless(connection.vendor == "postgresql", "Postgres trigger")
    def test_verify_chain_detects_a_tampered_row(self):
        record(action="test.a")
        second = record(action="test.b", target_repr="original")
        record(action="test.c")
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE access_auditlogentry DISABLE TRIGGER access_auditlogentry_append_only")
            cursor.execute("UPDATE access_auditlogentry SET target_repr = 'tampered' WHERE id = %s", [second.pk])
            cursor.execute("ALTER TABLE access_auditlogentry ENABLE TRIGGER access_auditlogentry_append_only")
        result = verify_chain()
        self.assertFalse(result["ok"])
        self.assertEqual(result["first_broken_id"], second.pk)

    def test_record_never_raises(self):
        with mock.patch("access.audit._append", side_effect=RuntimeError("db down")):
            with self.assertLogs("access.audit", level="ERROR"):
                self.assertIsNone(record(action="test.fail"))

    def test_redact(self):
        data = {
            "email": "a@b.c",
            "password": "secret!",
            "new_password": "x",
            "Access_Token": "t",
            "otp": "123456",
            "api_KEY": "k",
            "nested": {"client_secret": "s", "ok": "y" * 600, "list": list(range(80))},
            "deep": {"a": {"b": {"c": {"d": {"e": 1}}}}},
        }
        out = redact(data)
        self.assertEqual(out["email"], "a@b.c")
        for key in ("password", "new_password", "Access_Token", "otp", "api_KEY"):
            self.assertEqual(out[key], "[redacted]")
        self.assertEqual(out["nested"]["client_secret"], "[redacted]")
        self.assertEqual(len(out["nested"]["ok"]), 501)
        self.assertEqual(len(out["nested"]["list"]), 50)
        self.assertEqual(out["deep"]["a"]["b"]["c"], "[nested]")

    def test_diff(self):
        self.assertEqual(
            diff({"a": 1, "b": 2, "c": [1]}, {"a": 1, "b": 3, "d": "x", "c": [1]}),
            {"b": {"from": 2, "to": 3}, "d": {"from": None, "to": "x"}},
        )
        when = timezone.now()
        self.assertEqual(diff({"t": None}, {"t": when})["t"]["to"], when.isoformat())


# ===========================================================================
# Authentication, sign-in and refresh
# ===========================================================================

class AuthenticationTests(RolesMixin, TestCase):
    def setUp(self):
        self.user = make_user("member@example.com", role="manager")

    def test_valid_token(self):
        response = api(self.user).get("/api/access/me/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["role"], {"key": "manager", "name": "Manager / Administrator"})

    def test_suspended_user_token_refused(self):
        client = api(self.user)
        User.objects.filter(pk=self.user.pk).update(suspended_at=timezone.now())
        response = client.get("/api/access/me/")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "account_suspended")

    def test_revoked_token_refused(self):
        client = api(self.user, age_seconds=30)
        User.objects.filter(pk=self.user.pk).update(tokens_valid_after=timezone.now() - timedelta(seconds=5))
        response = client.get("/api/access/me/")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "token_revoked")
        # A token issued after the cut-off works.
        self.assertEqual(api(self.user).get("/api/access/me/").status_code, 200)

    def test_inactive_user_token_refused(self):
        client = api(self.user)
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(client.get("/api/access/me/").status_code, 401)

    def test_token_revoked_compares_whole_seconds(self):
        cutoff = datetime(2026, 1, 1, 12, 0, 0, 700000, tzinfo=dt_timezone.utc)
        user = User(email="t@example.com", tokens_valid_after=cutoff)
        second = int(cutoff.timestamp())
        self.assertTrue(token_revoked(user, second - 1))
        self.assertFalse(token_revoked(user, second))
        self.assertFalse(token_revoked(user, second + 1))
        self.assertTrue(token_revoked(user, None))
        self.assertFalse(token_revoked(User(email="u@example.com"), None))

    def test_refresh_checks_account_state(self):
        refresh = RefreshToken.for_user(self.user)
        response = APIClient().post("/api/auth/token/refresh/", {"refresh": str(refresh)}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertIn("access", response.json())

        old = RefreshToken.for_user(self.user)
        old.set_iat(at_time=timezone.now() - timedelta(seconds=60))
        User.objects.filter(pk=self.user.pk).update(tokens_valid_after=timezone.now() - timedelta(seconds=5))
        response = APIClient().post("/api/auth/token/refresh/", {"refresh": str(old)}, format="json")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "token_revoked")

        fresh = RefreshToken.for_user(self.user)
        services.suspend_account(User.objects.get(pk=self.user.pk), reason="test")
        response = APIClient().post("/api/auth/token/refresh/", {"refresh": str(fresh)}, format="json")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "account_suspended")

    def test_refresh_for_a_deleted_user_is_401(self):
        customer = make_user("gone@example.com")
        refresh = str(RefreshToken.for_user(customer))
        customer.delete()
        response = APIClient().post("/api/auth/token/refresh/", {"refresh": refresh}, format="json")
        self.assertEqual(response.status_code, 401)

    def test_suspended_user_cannot_sign_in(self):
        User.objects.filter(pk=self.user.pk).update(suspended_at=timezone.now(), suspension_reason="x")
        response = APIClient().post(
            "/api/auth/login/", {"email": "member@example.com", "password": PASSWORD}, format="json"
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"], "This account is suspended.")
        [entry] = entries(action="auth.login_failed")
        self.assertEqual(entry.metadata["reason"], "suspended")
        self.assertIsNone(entry.actor_id)
        self.assertFalse(entries(action="auth.login"))

    def test_staff_sign_in_is_audited_and_customer_sign_in_is_not(self):
        response = APIClient().post(
            "/api/auth/login/", {"email": "member@example.com", "password": PASSWORD},
            format="json", HTTP_USER_AGENT="TestAgent/1.0", REMOTE_ADDR="198.51.100.7",
        )
        self.assertEqual(response.status_code, 200)
        [entry] = entries(action="auth.login")
        self.assertEqual(entry.actor_id, self.user.pk)
        self.assertEqual(entry.outcome, "success")
        self.assertEqual(entry.user_agent, "TestAgent/1.0")
        self.assertEqual(entry.ip, "198.51.100.7")
        body = response.json()["user"]
        self.assertEqual(body["studio_role"], {"key": "manager", "name": "Manager / Administrator"})
        self.assertIn("team.add", body["studio_permissions"])
        self.assertFalse(body["is_owner"])
        self.assertFalse(body["is_suspended"])
        self.assertTrue(body["can_use_studio"])

        make_user("shopper@example.com")
        response = APIClient().post(
            "/api/auth/login/", {"email": "shopper@example.com", "password": PASSWORD}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(entries(action="auth.login")), 1)
        user = response.json()["user"]
        self.assertEqual((user["studio_role"], user["studio_permissions"], user["is_owner"]), (None, [], False))

    def test_failed_staff_sign_in_is_audited(self):
        response = APIClient().post(
            "/api/auth/login/", {"email": "MEMBER@example.com", "password": "wrong"}, format="json"
        )
        self.assertEqual(response.status_code, 401)
        [entry] = entries(action="auth.login_failed")
        self.assertEqual(entry.outcome, "failed")
        self.assertIsNone(entry.actor_id)
        self.assertEqual(entry.actor_email, "")
        self.assertEqual(entry.metadata["email"], "member@example.com")
        make_user("shopper@example.com")
        APIClient().post("/api/auth/login/", {"email": "shopper@example.com", "password": "bad"}, format="json")
        APIClient().post("/api/auth/login/", {"email": "nobody@example.com", "password": "bad"}, format="json")
        self.assertEqual(len(entries(action="auth.login_failed")), 1)

    def test_profile_fields(self):
        owner = make_user("boss@example.com", role="owner")
        body = api(owner).get("/api/auth/profile/").json()
        self.assertEqual(body["studio_role"]["key"], "owner")
        self.assertEqual(len(body["studio_permissions"]), len(ALL_PERMISSIONS))
        self.assertTrue(body["is_owner"])

    def test_django_admin_is_owner_only(self):
        rf = RequestFactory()
        owner = make_user("o@example.com", role="owner")
        manager = User.objects.get(pk=self.user.pk)
        for user, allowed in ((owner, True), (manager, False)):
            request = rf.get("/admin/")
            request.user = user
            self.assertEqual(admin.site.has_permission(request), allowed)
        User.objects.filter(pk=owner.pk).update(suspended_at=timezone.now())
        request = rf.get("/admin/")
        request.user = User.objects.get(pk=owner.pk)
        self.assertFalse(admin.site.has_permission(request))


# ===========================================================================
# /api/access/ endpoints
# ===========================================================================

@override_settings(FRONTEND_URL="https://example.com")
class AccessApiTests(RolesMixin, TestCase):
    def setUp(self):
        self.owner = make_user("owner@example.com", role="owner", first_name="Olive")
        self.manager = make_user("manager@example.com", role="manager")
        self.manager2 = make_user("manager2@example.com", role="manager")
        self.marketing = make_user("marketing@example.com", role="marketing")
        self.analyst = make_user("analyst@example.com", role="analyst")
        self.developer = make_user("dev@example.com", role="developer")
        self.customer = make_user("customer@example.com")

    # --- me & catalogue ---------------------------------------------------

    def test_me(self):
        body = api(self.marketing).get("/api/access/me/").json()
        self.assertEqual(body["role"], {"key": "marketing", "name": "Marketing Manager"})
        self.assertFalse(body["is_owner"])
        self.assertFalse(body["suspended"])
        self.assertEqual(body["permissions"], sorted(body["permissions"]))
        body = api(self.customer).get("/api/access/me/").json()
        self.assertEqual(body, {"role": None, "is_owner": False, "permissions": [], "suspended": False})
        self.assertEqual(APIClient().get("/api/access/me/").status_code, 401)

    def test_catalogue(self):
        response = api(self.manager).get("/api/access/catalogue/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["modules"], MODULES)
        self.assertEqual(response.json()["actions"][0]["key"], "view")
        self.assertEqual(api(self.owner).get("/api/access/catalogue/").status_code, 200)
        self.assertEqual(api(self.marketing).get("/api/access/catalogue/").status_code, 403)

    # --- roles ------------------------------------------------------------

    def test_list_roles(self):
        response = api(self.manager).get("/api/access/roles/")
        self.assertEqual(response.status_code, 200)
        roles = {r["key"]: r for r in response.json()["results"]}
        self.assertEqual(list(roles)[:7], [r["key"] for r in DEFAULT_ROLES])
        self.assertEqual(roles["owner"]["permissions"], sorted(ALL_PERMISSIONS))
        self.assertEqual(roles["manager"]["member_count"], 2)
        self.assertTrue(roles["manager"]["is_system"])
        self.assertEqual(api(self.analyst).get("/api/access/roles/").status_code, 403)

    def test_create_update_delete_role(self):
        client = api(self.owner)
        response = client.post(
            "/api/access/roles/",
            {"name": "Content Editor", "description": "Edits", "permissions": ["blog.edit", "blog.view"]},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["key"], "content-editor")
        self.assertFalse(response.json()["is_system"])
        again = client.post("/api/access/roles/", {"name": "Content Editor", "permissions": []}, format="json")
        self.assertEqual(again.json()["key"], "content-editor-2")
        [created, _] = entries(action="role.create")
        self.assertEqual(created.changes["permissions"]["to"], ["blog.edit", "blog.view"])
        # Only role.create, no generic api.post on top.
        self.assertFalse(entries(action="api.post"))

        bad = client.post("/api/access/roles/", {"name": "X", "permissions": ["blog.fly"]}, format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertIn("blog.fly", bad.json()["detail"])
        self.assertEqual(client.post("/api/access/roles/", {"permissions": []}, format="json").status_code, 400)
        self.assertEqual(
            api(self.manager).post("/api/access/roles/", {"name": "Y", "permissions": []}, format="json").status_code,
            403,
        )

        response = client.patch(
            "/api/access/roles/content-editor/", {"permissions": ["blog.view"]}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["permissions"], ["blog.view"])
        [update] = entries(action="role.update")
        self.assertEqual(update.changes["permissions"], {"from": ["blog.edit", "blog.view"], "to": ["blog.view"]})
        self.assertEqual(
            client.patch("/api/access/roles/owner/", {"permissions": ["blog.view"]}, format="json").status_code, 400
        )
        self.assertEqual(
            api(self.manager).patch("/api/access/roles/content-editor/", {"name": "Z"}, format="json").status_code,
            403,
        )
        self.assertEqual(client.patch("/api/access/roles/missing/", {"name": "Z"}, format="json").status_code, 404)

        self.assertEqual(client.delete("/api/access/roles/manager/").status_code, 400)
        services.add_staff(make_user("ed@example.com"), "content-editor")
        self.assertEqual(client.delete("/api/access/roles/content-editor/").status_code, 400)
        self.assertEqual(api(self.manager).delete("/api/access/roles/content-editor-2/").status_code, 403)
        response = client.delete("/api/access/roles/content-editor-2/")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Role.objects.filter(key="content-editor-2").exists())
        [deleted] = entries(action="role.delete")
        self.assertEqual(deleted.metadata["key"], "content-editor-2")

    # --- staff ------------------------------------------------------------

    def test_list_staff_with_filters(self):
        client = api(self.manager)
        body = client.get("/api/access/staff/").json()
        self.assertEqual(len(body["results"]), 6)
        member = next(m for m in body["results"] if m["email"] == "marketing@example.com")
        for key in ("id", "email", "first_name", "last_name", "role", "granted", "revoked", "is_owner",
                    "is_suspended", "suspended_at", "suspension_reason", "last_login", "date_joined",
                    "permissions_count"):
            self.assertIn(key, member)
        self.assertEqual(member["role"], {"key": "marketing", "name": "Marketing Manager"})
        self.assertGreater(member["permissions_count"], 0)
        self.assertEqual(
            [m["email"] for m in client.get("/api/access/staff/", {"q": "ANALYST"}).json()["results"]],
            ["analyst@example.com"],
        )
        self.assertEqual(len(client.get("/api/access/staff/", {"role": "manager"}).json()["results"]), 2)
        services.suspend_account(User.objects.get(pk=self.analyst.pk), reason="x")
        self.assertEqual(
            [m["email"] for m in client.get("/api/access/staff/", {"status": "suspended"}).json()["results"]],
            ["analyst@example.com"],
        )
        self.assertEqual(len(client.get("/api/access/staff/", {"status": "active"}).json()["results"]), 5)
        self.assertEqual(client.get("/api/access/staff/", {"status": "odd"}).status_code, 400)
        self.assertEqual(api(self.marketing).get("/api/access/staff/").status_code, 403)

    def test_invite_new_member(self):
        response = api(self.manager).post(
            "/api/access/staff/",
            {"email": "New.Person@Example.com", "first_name": "New", "last_name": "Person", "role": "support"},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertTrue(body["invited"])
        self.assertEqual(body["member"]["email"], "new.person@example.com")
        self.assertEqual(body["member"]["role"]["key"], "support")
        user = User.objects.get(email="new.person@example.com")
        self.assertTrue(user.is_active)
        self.assertTrue(user.is_staff)
        self.assertFalse(user.has_usable_password())
        token = user.password_reset_tokens.get()
        self.assertGreater(token.expires_at, timezone.now() + timedelta(hours=71))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["new.person@example.com"])
        self.assertIn(f"https://example.com/reset-password?token={token.token}", mail.outbox[0].body)
        [entry] = entries(action="staff.add", target_id=str(user.pk))
        self.assertEqual(entry.actor_id, self.manager.pk)
        self.assertTrue(entry.metadata["invited"])
        self.assertEqual(entry.changes["role"], {"from": None, "to": "support"})

    def test_add_existing_user(self):
        response = api(self.owner).post(
            "/api/access/staff/", {"email": "customer@example.com", "role": "analyst"}, format="json"
        )
        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.json()["invited"])
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(User.objects.get(pk=self.customer.pk).is_staff)
        again = api(self.owner).post(
            "/api/access/staff/", {"email": "customer@example.com", "role": "analyst"}, format="json"
        )
        self.assertEqual(again.status_code, 400)

    def test_add_rules(self):
        client = api(self.manager)
        for role in ("owner", "manager"):
            response = client.post("/api/access/staff/", {"email": f"{role}x@example.com", "role": role}, format="json")
            self.assertEqual(response.status_code, 403, role)
        self.assertFalse(User.objects.filter(email="ownerx@example.com").exists())
        self.assertEqual(
            client.post("/api/access/staff/", {"email": "y@example.com", "role": "wizard"}, format="json").status_code,
            400,
        )
        self.assertEqual(
            client.post("/api/access/staff/", {"email": "not-an-email", "role": "analyst"}, format="json").status_code,
            400,
        )
        self.assertEqual(
            api(self.marketing).post("/api/access/staff/", {"email": "z@example.com", "role": "analyst"},
                                     format="json").status_code,
            403,
        )
        owner_add = api(self.owner).post("/api/access/staff/", {"email": "m3@example.com", "role": "manager"},
                                         format="json")
        self.assertEqual(owner_add.status_code, 201)

    def test_staff_detail(self):
        response = api(self.manager).get(f"/api/access/staff/{self.marketing.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("blog.publish", response.json()["permissions"])
        self.assertEqual(api(self.manager).get(f"/api/access/staff/{self.customer.pk}/").status_code, 404)

    def test_update_member_rules(self):
        client = api(self.manager)
        url = f"/api/access/staff/{self.marketing.pk}/"
        response = client.patch(url, {"role": "analyst"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["role"]["key"], "analyst")
        [entry] = entries(action="staff.update")
        self.assertEqual(entry.changes["role"], {"from": "marketing", "to": "analyst"})

        self.assertEqual(client.patch(url, {"role": "manager"}, format="json").status_code, 403)
        self.assertEqual(client.patch(url, {"granted": ["audit.view"]}, format="json").status_code, 403)
        self.assertEqual(
            client.patch(f"/api/access/staff/{self.manager2.pk}/", {"role": "analyst"}, format="json").status_code,
            403,
        )
        self.assertEqual(
            client.patch(f"/api/access/staff/{self.owner.pk}/", {"role": "analyst"}, format="json").status_code,
            403,
        )
        self.assertEqual(
            client.patch(f"/api/access/staff/{self.manager.pk}/", {"role": "analyst"}, format="json").status_code,
            403,
        )
        self.assertEqual(
            api(self.analyst).patch(url, {"role": "support"}, format="json").status_code, 403
        )

    def test_owner_overrides(self):
        client = api(self.owner)
        url = f"/api/access/staff/{self.analyst.pk}/"
        response = client.patch(url, {"granted": ["audit.view"], "revoked": ["blog.view"]}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["granted"], ["audit.view"])
        self.assertIn("audit.view", body["permissions"])
        self.assertNotIn("blog.view", body["permissions"])
        self.assertEqual(api(self.analyst).get("/api/access/audit/").status_code, 200)
        bad = client.patch(url, {"granted": ["audit.fly"]}, format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(client.patch(url, {"granted": "audit.view"}, format="json").status_code, 400)

    def test_owner_promotes_and_demotes_owners(self):
        client = api(self.owner)
        self.assertEqual(
            client.patch(f"/api/access/staff/{self.owner.pk}/", {"role": "manager"}, format="json").status_code,
            400,
        )
        response = client.patch(f"/api/access/staff/{self.manager.pk}/", {"role": "owner"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(User.objects.get(pk=self.manager.pk).is_superuser)
        response = client.patch(f"/api/access/staff/{self.manager.pk}/", {"role": "manager"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.get(pk=self.manager.pk).is_superuser)
        self.assertFalse(is_owner(User.objects.get(pk=self.manager.pk)))

    def test_remove_member(self):
        User.objects.filter(pk=self.marketing.pk).update(can_author=True)
        client = api(self.manager)
        response = client.delete(f"/api/access/staff/{self.marketing.pk}/")
        self.assertEqual(response.status_code, 200)
        user = User.objects.get(pk=self.marketing.pk)
        self.assertFalse(StaffProfile.objects.filter(user=user).exists())
        self.assertFalse(user.is_staff)
        self.assertFalse(user.can_author)
        self.assertIsNotNone(user.tokens_valid_after)
        [entry] = entries(action="staff.remove")
        self.assertEqual(entry.changes["role"], {"from": "marketing", "to": None})
        self.assertEqual(client.delete(f"/api/access/staff/{self.manager2.pk}/").status_code, 403)
        self.assertEqual(client.delete(f"/api/access/staff/{self.manager.pk}/").status_code, 403)
        self.assertEqual(api(self.owner).delete(f"/api/access/staff/{self.owner.pk}/").status_code, 400)
        self.assertEqual(api(self.analyst).delete(f"/api/access/staff/{self.developer.pk}/").status_code, 403)

    def test_owner_can_remove_another_owner_and_their_superuser_flag(self):
        second = make_user("o2@example.com", role="owner")
        response = api(self.owner).delete(f"/api/access/staff/{second.pk}/")
        self.assertEqual(response.status_code, 200)
        second = User.objects.get(pk=second.pk)
        self.assertFalse(second.is_superuser)
        self.assertEqual(effective_permissions(second), frozenset())

    # --- suspension -------------------------------------------------------

    def test_suspend_reinstate_and_revoke(self):
        client = api(self.owner)
        url = f"/api/access/accounts/{self.customer.pk}/"
        old_client = api(self.customer, age_seconds=30)
        self.assertEqual(old_client.get("/api/access/me/").status_code, 200)

        self.assertEqual(client.post(url + "suspend/", {}, format="json").status_code, 400)
        self.assertEqual(client.post(url + "suspend/", {"reason": "x" * 256}, format="json").status_code, 400)
        response = client.post(url + "suspend/", {"reason": "Fraud check"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(set(body), {"id", "email", "is_suspended", "suspended_at", "suspension_reason"})
        self.assertTrue(body["is_suspended"])
        self.assertEqual(body["suspension_reason"], "Fraud check")
        user = User.objects.get(pk=self.customer.pk)
        self.assertEqual(user.suspended_by_id, self.owner.pk)
        self.assertIsNotNone(user.tokens_valid_after)
        self.assertEqual(old_client.get("/api/access/me/").status_code, 401)
        self.assertEqual(client.post(url + "suspend/", {"reason": "again"}, format="json").status_code, 400)
        [entry] = entries(action="account.suspend")
        self.assertEqual(entry.metadata["reason"], "Fraud check")

        response = client.post(url + "reinstate/", {}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["is_suspended"])
        self.assertEqual(client.post(url + "reinstate/", {}, format="json").status_code, 400)
        self.assertEqual(len(entries(action="account.reinstate")), 1)
        # Sessions ended by the suspension stay ended; new sign-ins work.
        self.assertEqual(old_client.get("/api/access/me/").status_code, 401)
        self.assertEqual(api(self.customer).get("/api/access/me/").status_code, 200)

        staff_old = api(self.developer, age_seconds=30)
        response = client.post(f"/api/access/accounts/{self.developer.pk}/revoke-sessions/", {}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertIn("tokens_valid_after", response.json())
        self.assertEqual(staff_old.get("/api/access/me/").status_code, 401)
        self.assertEqual(len(entries(action="account.revoke_sessions")), 1)

    def test_suspension_rules(self):
        self.assertEqual(
            api(self.manager).post(f"/api/access/accounts/{self.customer.pk}/suspend/", {"reason": "x"},
                                   format="json").status_code,
            403,
        )
        self.assertEqual(
            api(self.owner).post(f"/api/access/accounts/{self.owner.pk}/suspend/", {"reason": "x"},
                                 format="json").status_code,
            400,
        )
        self.assertEqual(
            api(self.owner).post("/api/access/accounts/999999/suspend/", {"reason": "x"}, format="json").status_code,
            404,
        )
        for path in ("reinstate", "revoke-sessions"):
            self.assertEqual(
                api(self.manager).post(f"/api/access/accounts/{self.customer.pk}/{path}/", {},
                                       format="json").status_code,
                403,
            )
        # The last active owner can't be suspended, even by a trusted caller.
        with self.assertRaises(services.StaffRuleError) as ctx:
            services.suspend_account(User.objects.get(pk=self.owner.pk), reason="x")
        self.assertEqual(ctx.exception.status_code, 400)

    # --- audit log & overview ---------------------------------------------

    def test_audit_list_filters_and_pagination(self):
        base = AuditLogEntry.objects.count()  # staff.add entries from setUp
        total = base + 122
        for i in range(120):
            record(action="test.bulk", module="blog", actor=self.manager, metadata={"path": f"/api/p/{i}/"})
        record(action="precon.publish", module="precon", actor=self.owner, target_repr="Tower One")
        record(action="access.denied", module="precon", actor=self.analyst, outcome="denied")
        client = api(self.developer)

        body = client.get("/api/access/audit/").json()
        pages = -(-total // 50)
        self.assertEqual(body["count"], total)
        self.assertEqual(body["pages"], pages)
        self.assertEqual(body["page"], 1)
        self.assertEqual(len(body["results"]), 50)
        self.assertEqual(body["results"][0]["action"], "access.denied")
        self.assertNotIn("hash", body["results"][0])
        self.assertNotIn("prev_hash", body["results"][0])
        last = client.get("/api/access/audit/", {"page": pages}).json()
        self.assertEqual(len(last["results"]), total - 50 * (pages - 1))
        self.assertEqual(client.get("/api/access/audit/", {"page": 99}).json()["page"], pages)

        def count(**params):
            return client.get("/api/access/audit/", params).json()["count"]

        self.assertEqual(count(actor=self.owner.pk), 1)
        self.assertEqual(count(actor="analyst@"), 1)
        self.assertEqual(count(module="precon"), 2)
        self.assertEqual(count(action="precon.publish"), 1)
        self.assertEqual(count(action="test.*"), 120)
        self.assertEqual(count(outcome="denied"), 1)
        self.assertEqual(count(q="tower"), 1)
        self.assertEqual(count(q="/api/p/11"), 11)  # 11, 110-119
        today = timezone.localdate().isoformat()
        self.assertEqual(count(since=today, until=today), total)
        self.assertEqual(count(since=(timezone.now() + timedelta(hours=1)).isoformat()), 0)
        self.assertEqual(client.get("/api/access/audit/", {"since": "yesterday"}).status_code, 400)

        self.assertEqual(api(self.manager).get("/api/access/audit/").status_code, 403)
        self.assertEqual(api(self.analyst).get("/api/access/audit/").status_code, 403)
        self.assertEqual(api(self.owner).get("/api/access/audit/").status_code, 200)

    def test_audit_verify(self):
        record(action="test.v")
        response = api(self.developer).get("/api/access/audit/verify/")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertGreaterEqual(response.json()["checked"], 1)
        self.assertEqual(api(self.manager).get("/api/access/audit/verify/").status_code, 403)

    def test_overview(self):
        record(action="auth.login_failed", outcome="failed", metadata={"email": "x"})
        services.suspend_account(User.objects.get(pk=self.customer.pk), reason="x")
        response = api(self.manager).get("/api/access/overview/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["staff_total"], 6)
        self.assertEqual(body["suspended_total"], 1)
        self.assertEqual(body["roles_total"], Role.objects.count())
        self.assertEqual(body["failed_logins_24h"], 1)
        self.assertGreaterEqual(body["events_24h"], 2)
        self.assertLessEqual(len(body["recent"]), 10)
        self.assertTrue(body["chain_ok"])
        self.assertEqual(api(self.developer).get("/api/access/overview/").status_code, 200)
        self.assertEqual(api(self.marketing).get("/api/access/overview/").status_code, 403)


# ===========================================================================
# Middleware
# ===========================================================================

@mock.patch("accounts.views.update_ghl_contact", return_value=None)
@mock.patch("accounts.views.create_ghl_contact", return_value=None)
class AuditMiddlewareTests(RolesMixin, TestCase):
    def setUp(self):
        self.staff = make_user("staff@example.com", role="manager")
        self.analyst = make_user("analyst@example.com", role="analyst")
        self.customer = make_user("customer@example.com")

    def test_staff_write_is_recorded_with_a_redacted_body(self, *_):
        response = api(self.staff).patch(
            "/api/auth/profile/", {"first_name": "Sam", "token": "abc", "nested": {"password": "p"}},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        [entry] = entries(action="api.patch")
        self.assertEqual(entry.outcome, "success")
        self.assertEqual(entry.actor_id, self.staff.pk)
        self.assertEqual(entry.metadata["path"], "/api/auth/profile/")
        self.assertEqual(entry.metadata["method"], "PATCH")
        self.assertEqual(entry.metadata["status"], 200)
        self.assertEqual(entry.metadata["view"], "auth-profile")
        self.assertEqual(
            entry.metadata["body"],
            {"first_name": "Sam", "token": "[redacted]", "nested": {"password": "[redacted]"}},
        )

    def test_form_bodies_record_field_names_only(self, *_):
        api(self.staff).post(
            "/api/auth/password/change/", {"current_password": "nope", "new_password": "Another-Pass-1"},
            format="multipart",
        )
        [entry] = entries(action="api.post")
        self.assertEqual(entry.outcome, "failed")
        self.assertEqual(entry.metadata["body"], {"fields": ["current_password", "new_password"], "files": []})

    def test_customers_and_reads_are_not_recorded(self, *_):
        base = AuditLogEntry.objects.count()
        api(self.customer).patch("/api/auth/profile/", {"first_name": "Cy"}, format="json")
        api(self.staff).get("/api/auth/profile/")
        api(self.staff).get("/api/access/me/")
        self.assertEqual(AuditLogEntry.objects.count(), base)

    def test_403_to_staff_records_access_denied(self, *_):
        # A plain 403 from a view that doesn't use the access checks.
        response = api(self.staff).post("/api/auth/account/delete/", {"confirm": "staff@example.com"},
                                        format="json")
        self.assertEqual(response.status_code, 403)
        # One entry per request: the denial, not a second "api.post" row.
        [denied] = entries(action="access.denied")
        self.assertEqual(denied.metadata["path"], "/api/auth/account/delete/")
        self.assertEqual(denied.outcome, "denied")
        self.assertFalse(entries(action="api.post"))

    def test_denial_from_a_permission_class_is_recorded_once(self, *_):
        self.assertEqual(api(self.analyst).get("/api/access/roles/").status_code, 403)
        self.assertEqual(api(self.analyst).post("/api/access/staff/", {"email": "a@b.co", "role": "support"},
                                                format="json").status_code, 403)
        self.assertEqual(len(entries(action="access.denied")), 2)
        self.assertFalse(entries(action="api.post"))


# ===========================================================================
# Data migration
# ===========================================================================

class SeedMigrationTests(RolesMixin, TestCase):
    migration = importlib.import_module("access.migrations.0003_seed_default_roles")

    def test_mapping(self):
        key = self.migration.initial_role_key
        self.assertEqual(key(True, True, True), "owner")
        self.assertEqual(key(True, False, False), "owner")
        self.assertEqual(key(False, True, True), "manager")
        self.assertEqual(key(False, False, True), "marketing")
        self.assertIsNone(key(False, False, False))

    def test_seeded_roles(self):
        roles = list(Role.objects.filter(key__in=[r["key"] for r in DEFAULT_ROLES]).order_by("position"))
        self.assertEqual([r.key for r in roles], [r["key"] for r in DEFAULT_ROLES])
        self.assertEqual([r.position for r in roles], list(range(7)))
        self.assertTrue(all(r.is_system for r in roles))
        self.assertTrue(roles[0].is_owner)

    def test_seed_gives_existing_team_accounts_profiles(self):
        staff = User.objects.create_user(email="s@example.com", password=PASSWORD, is_active=True, is_staff=True)
        author = User.objects.create_user(email="a@example.com", password=PASSWORD, is_active=True, can_author=True)
        customer = User.objects.create_user(email="c@example.com", password=PASSWORD, is_active=True)
        boss = User.objects.create_user(email="b@example.com", password=PASSWORD, is_active=True,
                                        is_superuser=True, is_staff=True)
        StaffProfile.objects.filter(user=boss).delete()
        self.migration.seed(django_apps, None)
        profiles = {p.user.email: p.role.key for p in StaffProfile.objects.select_related("user", "role")}
        self.assertEqual(profiles.get("s@example.com"), "manager")
        self.assertEqual(profiles.get("a@example.com"), "marketing")
        self.assertEqual(profiles.get("b@example.com"), "owner")
        self.assertNotIn("c@example.com", profiles)
        self.assertTrue(User.objects.get(pk=author.pk).is_staff)
        self.assertTrue(User.objects.get(pk=staff.pk).is_staff)
        self.assertFalse(User.objects.get(pk=customer.pk).is_staff)
        # Running it again changes nothing.
        self.migration.seed(django_apps, None)
        self.assertEqual(StaffProfile.objects.filter(user__in=[staff, author, boss]).count(), 3)
