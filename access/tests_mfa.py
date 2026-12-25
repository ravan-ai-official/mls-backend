"""Tests for Studio RBAC Phase 2: TOTP, two-step sign-in, re-authentication,
the staff session limit, login history and MFA reset.

The test runner turns ACCESS_REQUIRE_MFA / ACCESS_REQUIRE_REAUTH off by
default (backend/settings.py); these tests switch them on.
"""
from __future__ import annotations

import base64
import time
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from access import mfa, services, totp
from access.models import AuditLogEntry, LoginEvent, MfaBackupCode, MfaDevice
from access.permissions import ModulePermission, check, make_reauth_token, require
from access.tokens import issue_tokens

User = get_user_model()
PASSWORD = "pw-Strong-12345"
# A fixed "now" for authenticator codes, on a 30-second step boundary.
T0 = 30 * 63_333_334

MFA_ON = override_settings(ACCESS_REQUIRE_MFA=True, ACCESS_REQUIRE_REAUTH=True)
MFA_REQUIRED_BODY = {"detail": "Two-step verification is required for Studio.", "code": "mfa_required"}
REAUTH_REQUIRED_BODY = {"detail": "Please confirm it's you to continue.", "code": "reauth_required"}
SUSPENDED_BODY = {"detail": "This account is suspended.", "code": "account_suspended"}

RFC_KEY = b"12345678901234567890"
RFC_SHA1_VECTORS = [  # RFC 6238 appendix B, SHA1, 8 digits
    (59, "94287082"),
    (1111111109, "07081804"),
    (1111111111, "14050471"),
    (1234567890, "89005924"),
    (2000000000, "69279037"),
    (20000000000, "65353130"),
]


def make_user(email, *, role=None, **extra):
    extra.setdefault("is_active", True)
    user = User.objects.create_user(email=email, password=PASSWORD, **extra)
    if role is not None:
        services.add_staff(user, role)
    return User.objects.get(pk=user.pk)


def entries(**filters):
    return list(AuditLogEntry.objects.filter(**filters).order_by("id"))


def outcomes(user):
    return list(LoginEvent.objects.filter(user=user).order_by("id").values_list("outcome", flat=True))


def login(email, password=PASSWORD):
    return APIClient().post("/api/auth/login/", {"email": email, "password": password}, format="json")


def bearer(access):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
    return client


def mfa_client(user):
    """A client whose access token passed two-step verification."""
    return bearer(issue_tokens(user, mfa=True)["access"])


def plain_client(user):
    """A client with a token that did not (a bare simplejwt token)."""
    return bearer(AccessToken.for_user(user))


def old_timestamp(seconds_ago):
    """Patch Django signing so tokens made inside look ``seconds_ago`` old."""
    return mock.patch.object(
        signing.TimestampSigner,
        "timestamp",
        return_value=signing.b62_encode(int(time.time()) - seconds_ago),
    )


class ClockMixin:
    """Authenticator codes run on a fake clock (``self.now``)."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.now = float(T0)
        patcher = mock.patch("access.totp._now", side_effect=lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tick(self, seconds=30):
        self.now += seconds

    def code(self, secret, offset=0):
        return totp.code_at(secret, self.now + offset)

    def enrol(self, user):
        """Set up and confirm an authenticator for ``user``. Returns (secret, backup codes)."""
        secret = mfa.begin_enrolment(user)["secret"]
        codes = mfa.confirm_enrolment(user, self.code(secret))
        self.tick()
        return secret, codes

    def reauth_header(self, client, secret):
        response = client.post("/api/access/reauth/", {"code": self.code(secret)}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.tick()
        return {"HTTP_X_REAUTH_TOKEN": response.json()["reauth_token"]}


# ===========================================================================
# TOTP
# ===========================================================================

class TotpTests(SimpleTestCase):
    def test_rfc6238_sha1_vectors(self):
        secret = base64.b32encode(RFC_KEY).decode()
        for at, expected in RFC_SHA1_VECTORS:
            with self.subTest(at=at):
                self.assertEqual(totp.totp(RFC_KEY, at, digits=8), expected)
                # The 6-digit codes apps show are the same value mod 10^6.
                self.assertEqual(totp.totp(RFC_KEY, at), expected[-6:])
                self.assertEqual(totp.code_at(secret, at), expected[-6:])

    def test_verify_accepts_one_step_either_side_and_rejects_replay(self):
        secret = base64.b32encode(RFC_KEY).decode()
        code = "287082"  # step 1 (t = 30..59)
        self.assertEqual(totp.verify(secret, code, 0, at=59), 1)
        self.assertEqual(totp.verify(secret, "287 082", 0, at=59), 1)
        self.assertEqual(totp.verify(secret, code, 0, at=29), 1)   # one step early
        self.assertEqual(totp.verify(secret, code, 0, at=89), 1)   # one step late
        self.assertIsNone(totp.verify(secret, code, 0, at=90))     # two steps late
        self.assertIsNone(totp.verify(secret, code, 1, at=59))     # replay
        self.assertIsNone(totp.verify(secret, "000000", 0, at=59))
        self.assertIsNone(totp.verify(secret, "12345", 0, at=59))
        self.assertIsNone(totp.verify(secret, "", 0, at=59))
        self.assertIsNone(totp.verify("not base32!", code, 0, at=59))

    def test_secret_uri_and_qr(self):
        secret = totp.generate_secret()
        self.assertEqual(len(base64.b32decode(secret + "=" * (-len(secret) % 8))), 20)
        self.assertNotEqual(secret, totp.generate_secret())
        uri = totp.otpauth_uri(secret, "ann@example.com")
        self.assertTrue(uri.startswith("otpauth://totp/HomeAtlas%20Studio:ann@example.com?"))
        self.assertIn(f"secret={secret}", uri)
        self.assertIn("issuer=HomeAtlas%20Studio", uri)
        self.assertIn("digits=6", uri)
        self.assertIn("period=30", uri)
        svg = totp.qr_svg(uri)
        self.assertTrue(svg.startswith("<svg"))
        self.assertIn('xmlns="http://www.w3.org/2000/svg"', svg)


# ===========================================================================
# Devices and backup codes
# ===========================================================================

class MfaServiceTests(ClockMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.staff = make_user("staff@example.com", role="manager")

    def test_secret_is_encrypted_at_rest(self):
        secret = mfa.begin_enrolment(self.staff)["secret"]
        device = MfaDevice.objects.get(user=self.staff)
        self.assertNotIn(secret, device.secret_encrypted)
        self.assertEqual(mfa.decrypt_secret(device.secret_encrypted), secret)
        self.assertIsNone(device.confirmed_at)
        self.assertFalse(mfa.is_enrolled(self.staff))

    def test_explicit_encryption_key(self):
        from cryptography.fernet import Fernet

        with override_settings(MFA_ENCRYPTION_KEY=Fernet.generate_key().decode()):
            token = mfa.encrypt_secret("ABC")
            self.assertEqual(mfa.decrypt_secret(token), "ABC")
        with self.assertRaises(Exception):
            mfa.decrypt_secret(token)  # the SECRET_KEY-derived key can't read it

    def test_backup_codes_format_and_single_use(self):
        _secret, codes = self.enrol(self.staff)
        self.assertEqual(len(codes), 10)
        self.assertEqual(len(set(codes)), 10)
        for code in codes:
            self.assertRegex(code, r"^[a-z0-9]{4}-[a-z0-9]{4}$")
        stored = list(MfaBackupCode.objects.filter(user=self.staff).values_list("code_hash", flat=True))
        self.assertTrue(all(h.startswith("pbkdf2_sha256$") for h in stored))
        self.assertFalse(any(c in h for c in codes for h in stored))
        self.assertTrue(mfa.use_backup_code(self.staff, " " + codes[0].upper().replace("-", "") + " "))
        self.assertFalse(mfa.use_backup_code(self.staff, codes[0]))
        self.assertFalse(mfa.use_backup_code(self.staff, "zzzz-zzzz"))
        self.assertEqual(mfa.backup_codes_remaining(self.staff), 9)

    def test_new_app_replaces_the_old_one_only_once_confirmed(self):
        old_secret, _codes = self.enrol(self.staff)
        new_secret = mfa.begin_enrolment(self.staff)["secret"]
        # The old app still works while the new one is pending.
        mfa.verify_code(self.staff, self.code(old_secret))
        self.tick()
        mfa.confirm_enrolment(self.staff, self.code(new_secret))
        self.tick()
        with self.assertRaises(mfa.MfaError):
            mfa.verify_code(self.staff, self.code(old_secret))
        mfa.verify_code(self.staff, self.code(new_secret))


# ===========================================================================
# Sign-in
# ===========================================================================

@MFA_ON
class StaffSignInTests(ClockMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.staff = make_user("staff@example.com", role="manager")
        self.customer = make_user("buyer@example.com")

    def challenge(self, email="staff@example.com"):
        response = login(email)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["mfa_token"]

    def test_staff_password_sign_in_asks_for_the_second_step(self):
        response = login("staff@example.com")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body), {"mfa_required", "mfa_token", "enrolled", "email"})
        self.assertIs(body["mfa_required"], True)
        self.assertIs(body["enrolled"], False)
        self.assertEqual(body["email"], "st***@example.com")
        self.assertEqual(outcomes(self.staff), ["mfa_required"])
        self.assertEqual(LoginEvent.objects.get(user=self.staff).method, "password")
        self.assertFalse(entries(action="auth.login"))

    def test_customers_are_unaffected(self):
        response = login("buyer@example.com")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn("refresh", body)
        access = AccessToken(body["access"])
        self.assertIs(access["mfa"], False)
        self.assertIn("session_start", access.payload)
        self.assertFalse(LoginEvent.objects.exists())
        self.assertEqual(bearer(body["access"]).get("/api/auth/profile/").status_code, 200)

    def test_enrol_confirm_then_verify(self):
        token = self.challenge()
        start = APIClient().post("/api/access/mfa/enroll/start/", {"mfa_token": token}, format="json")
        self.assertEqual(start.status_code, 200, start.content)
        data = start.json()
        self.assertEqual(set(data), {"secret", "otpauth_uri", "qr_svg"})
        self.assertTrue(data["qr_svg"].startswith("<svg"))
        secret = data["secret"]

        wrong = APIClient().post(
            "/api/access/mfa/enroll/confirm/", {"mfa_token": token, "code": "000000"}, format="json"
        )
        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(wrong.json()["code"], "invalid_code")

        confirm = APIClient().post(
            "/api/access/mfa/enroll/confirm/", {"mfa_token": token, "code": self.code(secret)}, format="json"
        )
        self.assertEqual(confirm.status_code, 200, confirm.content)
        body = confirm.json()
        for key in ("user", "superadmin", "access", "refresh", "backup_codes"):
            self.assertIn(key, body)
        self.assertEqual(len(body["backup_codes"]), 10)
        access = AccessToken(body["access"])
        self.assertIs(access["mfa"], True)
        self.assertEqual(access["auth_time"], access["session_start"])
        self.assertIs(RefreshToken(body["refresh"])["mfa"], True)
        self.assertTrue(mfa.is_enrolled(self.staff))
        self.assertEqual(len(entries(action="auth.mfa_enrolled")), 1)
        [login_entry] = entries(action="auth.login")
        self.assertIs(login_entry.metadata["mfa"], True)
        self.assertEqual(login_entry.metadata["first_factor"], "password")
        self.assertEqual(outcomes(self.staff), ["mfa_required", "mfa_failed", "success"])
        self.assertTrue(LoginEvent.objects.get(user=self.staff, outcome="success").mfa)
        # The MFA'd token opens the Studio.
        self.assertEqual(bearer(body["access"]).get("/api/access/staff/").status_code, 200)

        # Enrolled now: a password alone can't set up another app.
        again = APIClient().post("/api/access/mfa/enroll/start/", {"mfa_token": self.challenge()}, format="json")
        self.assertEqual(again.status_code, 400)
        self.assertEqual(again.json()["code"], "already_enrolled")

        self.tick()
        token = self.challenge()
        self.assertIs(login("staff@example.com").json()["enrolled"], True)
        code = self.code(secret)
        verify = APIClient().post("/api/access/mfa/verify/", {"mfa_token": token, "code": code}, format="json")
        self.assertEqual(verify.status_code, 200, verify.content)
        self.assertIs(AccessToken(verify.json()["access"])["mfa"], True)
        self.assertNotIn("backup_codes_remaining", verify.json())

        # Replay: the same code is refused, even with a fresh challenge.
        replay = APIClient().post(
            "/api/access/mfa/verify/", {"mfa_token": self.challenge(), "code": code}, format="json"
        )
        self.assertEqual(replay.status_code, 400)
        self.assertEqual(replay.json()["code"], "code_reused")

    def test_verify_with_a_backup_code_works_once(self):
        _secret, codes = self.enrol(self.staff)
        response = APIClient().post(
            "/api/access/mfa/verify/",
            {"mfa_token": self.challenge(), "backup_code": codes[0].upper()},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["backup_codes_remaining"], 9)
        self.assertIs(AccessToken(response.json()["access"])["mfa"], True)
        self.assertEqual(len(entries(action="auth.backup_code_used")), 1)

        again = APIClient().post(
            "/api/access/mfa/verify/", {"mfa_token": self.challenge(), "backup_code": codes[0]}, format="json"
        )
        self.assertEqual(again.status_code, 400)
        self.assertEqual(again.json()["code"], "invalid_backup_code")

    def test_five_wrong_codes_for_one_challenge_lock_mfa(self):
        secret, _codes = self.enrol(self.staff)
        token = self.challenge()
        for _ in range(4):
            response = APIClient().post(
                "/api/access/mfa/verify/", {"mfa_token": token, "code": "000000"}, format="json"
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["code"], "invalid_code")
        response = APIClient().post("/api/access/mfa/verify/", {"mfa_token": token, "code": "000000"}, format="json")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["code"], "mfa_locked")
        # Locked: even the right code, with a new challenge, is refused.
        response = APIClient().post(
            "/api/access/mfa/verify/", {"mfa_token": self.challenge(), "code": self.code(secret)}, format="json"
        )
        self.assertEqual(response.status_code, 429)
        self.assertEqual(
            outcomes(self.staff),
            ["mfa_required"] + ["mfa_failed"] * 5 + ["locked_out", "mfa_required", "locked_out"],
        )
        self.assertEqual(len(entries(action="auth.mfa_failed")), 5)
        self.assertEqual(len(entries(action="auth.mfa_locked")), 1)
        # The lock lifts (after 15 minutes in real life).
        mfa.unlock(self.staff)
        response = APIClient().post(
            "/api/access/mfa/verify/", {"mfa_token": self.challenge(), "code": self.code(secret)}, format="json"
        )
        self.assertEqual(response.status_code, 200)

    def test_ten_wrong_codes_per_account_lock_mfa(self):
        self.enrol(self.staff)
        statuses = []
        for attempts in (4, 4, 2):
            token = self.challenge()
            for _ in range(attempts):
                statuses.append(APIClient().post(
                    "/api/access/mfa/verify/", {"mfa_token": token, "code": "000000"}, format="json"
                ).status_code)
        self.assertEqual(statuses, [400] * 9 + [429])
        self.assertTrue(mfa.is_locked(self.staff))

    def test_bad_expired_and_revoked_challenges(self):
        response = APIClient().post("/api/access/mfa/verify/", {"mfa_token": "nope", "code": "123456"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "mfa_token_invalid")

        with old_timestamp(11 * 60):
            stale = mfa.make_mfa_token(self.staff, "password")
        response = APIClient().post("/api/access/mfa/verify/", {"mfa_token": stale, "code": "123456"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "mfa_token_expired")

        token = self.challenge()
        User.objects.filter(pk=self.staff.pk).update(tokens_valid_after=timezone.now() + timedelta(seconds=5))
        response = APIClient().post("/api/access/mfa/verify/", {"mfa_token": token, "code": "123456"}, format="json")
        self.assertEqual(response.json()["code"], "mfa_token_invalid")

    def test_suspended_accounts_are_refused_with_a_code(self):
        token = self.challenge()
        User.objects.filter(pk=self.staff.pk).update(suspended_at=timezone.now(), suspension_reason="x")
        response = login("staff@example.com")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), SUSPENDED_BODY)
        self.assertEqual(LoginEvent.objects.filter(user=self.staff).latest("id").outcome, "blocked_suspended")
        response = APIClient().post("/api/access/mfa/verify/", {"mfa_token": token, "code": "123456"}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), SUSPENDED_BODY)
        self.assertEqual(len(entries(action="auth.login_failed")), 2)

    def test_unverified_email_answers_with_a_code(self):
        User.objects.create_user(email="new@example.com", password=PASSWORD, is_active=False)
        response = login("new@example.com")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "email_not_verified")
        self.assertIn("verify", response.json()["detail"].lower())

    def test_wrong_password_on_a_staff_email_is_logged(self):
        self.assertEqual(login("staff@example.com", "wrong").status_code, 401)
        self.assertEqual(outcomes(self.staff), ["failed"])
        self.assertEqual(len(entries(action="auth.login_failed")), 1)

    @mock.patch("accounts.views.google_id_token.verify_oauth2_token")
    def test_google_sign_in_asks_staff_for_the_second_step(self, verify_google):
        verify_google.return_value = {"sub": "g-123", "email": "staff@example.com"}
        response = APIClient().post("/api/auth/google/", {"id_token": "x"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["mfa_required"])
        self.assertNotIn("access", response.json())
        event = LoginEvent.objects.get(user=self.staff)
        self.assertEqual((event.method, event.outcome), ("google", "mfa_required"))

    def test_with_the_flag_off_staff_sign_in_directly(self):
        with override_settings(ACCESS_REQUIRE_MFA=False):
            response = login("staff@example.com")
        self.assertEqual(response.status_code, 200)
        self.assertIs(AccessToken(response.json()["access"])["mfa"], False)
        [entry] = entries(action="auth.login")
        self.assertIs(entry.metadata["mfa"], False)
        event = LoginEvent.objects.get(user=self.staff)
        self.assertEqual((event.outcome, event.mfa), ("success", False))


# ===========================================================================
# Studio enforcement
# ===========================================================================

class _CheckView(APIView):
    permission_classes = []
    code = "precon.view"

    def get(self, request):
        check(request, self.code)
        return Response({"ok": True})


@MFA_ON
class StudioEnforcementTests(TestCase):
    def setUp(self):
        self.owner = make_user("owner@example.com", role="owner")
        self.manager = make_user("manager@example.com", role="manager")
        self.customer = make_user("customer@example.com")

    def test_non_mfa_tokens_are_refused_with_mfa_required(self):
        response = plain_client(self.manager).get("/api/access/staff/")  # ModulePermission
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), MFA_REQUIRED_BODY)
        self.assertEqual(entries(action="access.denied")[-1].metadata["reason"], "mfa_required")
        self.assertEqual(plain_client(self.manager).get("/api/access/catalogue/").json(), MFA_REQUIRED_BODY)  # require()
        self.assertEqual(
            plain_client(self.manager).get(f"/api/access/staff/{self.manager.pk}/logins/").json(),  # StudioMember
            MFA_REQUIRED_BODY,
        )
        response = plain_client(self.owner).post("/api/access/roles/", {"name": "X"}, format="json")  # IsOwner
        self.assertEqual(response.json(), MFA_REQUIRED_BODY)
        # A pre-Phase-2 token from a sign-in (mfa: false) is refused too.
        self.assertEqual(
            bearer(issue_tokens(self.manager)["access"]).get("/api/access/staff/").json(), MFA_REQUIRED_BODY
        )
        # Authenticated without a token at all counts as not verified.
        client = APIClient()
        client.force_authenticate(self.manager)
        self.assertEqual(client.get("/api/access/staff/").json(), MFA_REQUIRED_BODY)
        # With two-step verification it works.
        self.assertEqual(mfa_client(self.manager).get("/api/access/staff/").status_code, 200)

    def test_self_service_endpoints_need_no_mfa(self):
        client = plain_client(self.manager)
        self.assertEqual(client.get("/api/access/me/").status_code, 200)
        self.assertEqual(client.get("/api/access/mfa/status/").json(), {
            "enrolled": False, "confirmed_at": None, "backup_codes_remaining": 0,
        })
        self.assertEqual(client.get("/api/access/me/logins/").status_code, 200)

    def test_customers_get_the_plain_denial(self):
        response = plain_client(self.customer).get("/api/access/staff/")
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("code", response.json())

    def test_check_inside_a_view(self):
        factory = APIRequestFactory()
        request = factory.get("/api/mls/studio/x/")
        force_authenticate(request, user=self.manager, token=AccessToken.for_user(self.manager))
        response = _CheckView.as_view()(request)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data, MFA_REQUIRED_BODY)
        token = AccessToken.for_user(self.manager)
        token["mfa"] = True
        request = factory.get("/api/mls/studio/x/")
        force_authenticate(request, user=self.manager, token=token)
        self.assertEqual(_CheckView.as_view()(request).status_code, 200)

    def test_flag_off_lets_non_mfa_tokens_through(self):
        with override_settings(ACCESS_REQUIRE_MFA=False):
            self.assertEqual(plain_client(self.manager).get("/api/access/staff/").status_code, 200)


# ===========================================================================
# Re-authentication
# ===========================================================================

class _ExportView(APIView):
    permission_classes = [ModulePermission]
    access_module = "customers"
    access_actions = {"GET": "export"}

    def get(self, request):
        return Response({"ok": True})


class _RequireExportView(APIView):
    permission_classes = [require("customers.export")]

    def get(self, request):
        return Response({"ok": True})


class _CheckExportView(_CheckView):
    code = "customers.export"


class _ViewOnlyView(_ExportView):
    access_actions = {}


@MFA_ON
class ReauthTests(ClockMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.owner = make_user("owner@example.com", role="owner")
        self.member = make_user("member@example.com", role="analyst")
        self.secret, _codes = self.enrol(self.owner)
        self.client = mfa_client(self.owner)

    def test_suspend_needs_a_fresh_reauth(self):
        url = f"/api/access/accounts/{self.member.pk}/suspend/"
        response = self.client.post(url, {"reason": "Check"}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), REAUTH_REQUIRED_BODY)

        wrong = self.client.post("/api/access/reauth/", {"code": "000000"}, format="json")
        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(wrong.json()["code"], "invalid_code")
        ok = self.client.post("/api/access/reauth/", {"code": self.code(self.secret)}, format="json")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(set(ok.json()), {"reauth_token", "expires_in"})
        self.assertEqual(ok.json()["expires_in"], 600)
        self.assertEqual(len(entries(action="auth.reauth")), 1)

        response = self.client.post(
            url, {"reason": "Check"}, format="json", HTTP_X_REAUTH_TOKEN=ok.json()["reauth_token"]
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["is_suspended"])
        for action in ("reinstate", "revoke-sessions"):
            url = f"/api/access/accounts/{self.member.pk}/{action}/"
            self.assertEqual(self.client.post(url).json(), REAUTH_REQUIRED_BODY)

    def test_reauth_tokens_are_personal_and_short_lived(self):
        url = f"/api/access/accounts/{self.member.pk}/revoke-sessions/"
        others = make_reauth_token(self.member)
        self.assertEqual(self.client.post(url, HTTP_X_REAUTH_TOKEN=others).status_code, 403)
        with old_timestamp(11 * 60):
            stale = make_reauth_token(self.owner)
        self.assertEqual(self.client.post(url, HTTP_X_REAUTH_TOKEN=stale).status_code, 403)
        self.assertEqual(self.client.post(url, HTTP_X_REAUTH_TOKEN="junk").status_code, 403)
        fresh = make_reauth_token(self.owner)
        self.assertEqual(self.client.post(url, HTTP_X_REAUTH_TOKEN=fresh).status_code, 200)

    def test_reauth_codes_are_single_use_and_need_a_device(self):
        code = self.code(self.secret)
        self.assertEqual(self.client.post("/api/access/reauth/", {"code": code}, format="json").status_code, 200)
        again = self.client.post("/api/access/reauth/", {"code": code}, format="json")
        self.assertEqual(again.json()["code"], "code_reused")
        response = mfa_client(self.member).post("/api/access/reauth/", {"code": "123456"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "not_enrolled")

    def test_role_and_override_changes_need_reauth(self):
        url = f"/api/access/staff/{self.member.pk}/"
        # Nothing sensitive changes: no re-auth.
        self.assertEqual(self.client.patch(url, {"role": "analyst"}, format="json").status_code, 200)
        self.assertEqual(self.client.patch(url, {"role": "support"}, format="json").json(), REAUTH_REQUIRED_BODY)
        self.assertEqual(
            self.client.patch(url, {"granted": ["audit.view"]}, format="json").json(), REAUTH_REQUIRED_BODY
        )
        headers = self.reauth_header(self.client, self.secret)
        response = self.client.patch(url, {"role": "support", "granted": ["audit.view"]}, format="json", **headers)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["role"]["key"], "support")

    def test_role_create_update_delete_need_reauth(self):
        self.assertEqual(
            self.client.post("/api/access/roles/", {"name": "Helper"}, format="json").json(), REAUTH_REQUIRED_BODY
        )
        headers = self.reauth_header(self.client, self.secret)
        created = self.client.post("/api/access/roles/", {"name": "Helper"}, format="json", **headers)
        self.assertEqual(created.status_code, 201)
        key = created.json()["key"]
        self.assertEqual(
            self.client.patch(f"/api/access/roles/{key}/", {"name": "H"}, format="json").json(), REAUTH_REQUIRED_BODY
        )
        self.assertEqual(self.client.delete(f"/api/access/roles/{key}/").json(), REAUTH_REQUIRED_BODY)
        self.assertEqual(self.client.delete(f"/api/access/roles/{key}/", **headers).status_code, 200)

    def test_exports_need_reauth_automatically(self):
        factory = APIRequestFactory()
        token = AccessToken.for_user(self.owner)
        token["mfa"] = True
        reauth = make_reauth_token(self.owner)
        for view in (_ExportView, _RequireExportView, _CheckExportView):
            with self.subTest(view=view.__name__):
                request = factory.get("/api/mls/studio/users/export/")
                force_authenticate(request, user=self.owner, token=token)
                response = view.as_view()(request)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.data, REAUTH_REQUIRED_BODY)
                request = factory.get("/api/mls/studio/users/export/", HTTP_X_REAUTH_TOKEN=reauth)
                force_authenticate(request, user=self.owner, token=token)
                self.assertEqual(view.as_view()(request).status_code, 200)
        request = factory.get("/api/mls/studio/users/")
        force_authenticate(request, user=self.owner, token=token)
        self.assertEqual(_ViewOnlyView.as_view()(request).status_code, 200)

    def test_backup_code_regeneration_needs_reauth(self):
        old = list(MfaBackupCode.objects.filter(user=self.owner).values_list("code_hash", flat=True))
        response = self.client.post("/api/access/mfa/backup-codes/")
        self.assertEqual(response.json(), REAUTH_REQUIRED_BODY)
        headers = self.reauth_header(self.client, self.secret)
        response = self.client.post("/api/access/mfa/backup-codes/", **headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json()), {"backup_codes"})
        self.assertEqual(len(response.json()["backup_codes"]), 10)
        self.assertFalse(MfaBackupCode.objects.filter(code_hash__in=old).exists())
        self.assertEqual(len(entries(action="auth.backup_codes_regenerated")), 1)
        status_body = self.client.get("/api/access/mfa/status/").json()
        self.assertTrue(status_body["enrolled"])
        self.assertEqual(status_body["backup_codes_remaining"], 10)

    def test_flag_off_needs_no_reauth(self):
        with override_settings(ACCESS_REQUIRE_REAUTH=False):
            response = self.client.post(f"/api/access/accounts/{self.member.pk}/revoke-sessions/")
        self.assertEqual(response.status_code, 200)


# ===========================================================================
# Sessions
# ===========================================================================

@MFA_ON
class SessionTests(TestCase):
    def setUp(self):
        self.staff = make_user("staff@example.com", role="manager")
        self.customer = make_user("buyer@example.com")

    def refresh(self, token):
        return APIClient().post("/api/auth/token/refresh/", {"refresh": str(token)}, format="json")

    def old_session(self, user, hours, mfa_claim=True):
        token = RefreshToken.for_user(user)
        start = int(time.time()) - int(hours * 3600)
        token["mfa"] = mfa_claim
        token["auth_time"] = start
        token["session_start"] = start
        return token

    def test_refresh_keeps_the_session_claims(self):
        tokens = issue_tokens(self.staff, mfa=True)
        before = RefreshToken(tokens["refresh"])
        response = self.refresh(tokens["refresh"])
        self.assertEqual(response.status_code, 200, response.content)
        for name in ("access", "refresh"):
            token = AccessToken(response.json()["access"]) if name == "access" else RefreshToken(response.json()["refresh"])
            with self.subTest(token=name):
                self.assertIs(token["mfa"], True)
                self.assertEqual(token["session_start"], before["session_start"])
                self.assertEqual(token["auth_time"], before["auth_time"])
        self.assertEqual(mfa_client(self.staff).get("/api/access/staff/").status_code, 200)

    def test_staff_sessions_end_after_the_max_age(self):
        self.assertEqual(self.refresh(self.old_session(self.staff, 11)).status_code, 200)
        response = self.refresh(self.old_session(self.staff, 13))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "session_expired")
        event = LoginEvent.objects.get(user=self.staff)
        self.assertEqual((event.method, event.outcome, event.mfa), ("refresh_denied", "session_expired", True))
        with override_settings(STAFF_SESSION_MAX_AGE=timedelta(hours=1)):
            self.assertEqual(self.refresh(self.old_session(self.staff, 2)).status_code, 401)

    def test_pre_phase2_staff_sessions_must_sign_in_again(self):
        response = self.refresh(RefreshToken.for_user(self.staff))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "session_expired")
        with override_settings(ACCESS_REQUIRE_MFA=False):
            self.assertEqual(self.refresh(RefreshToken.for_user(self.staff)).status_code, 200)

    def test_customer_sessions_have_no_absolute_limit(self):
        self.assertEqual(self.refresh(self.old_session(self.customer, 30, mfa_claim=False)).status_code, 200)
        self.assertEqual(self.refresh(RefreshToken.for_user(self.customer)).status_code, 200)


# ===========================================================================
# Login history, member data, overview, reset
# ===========================================================================

@MFA_ON
class LoginHistoryTests(TestCase):
    def setUp(self):
        self.manager = make_user("manager@example.com", role="manager")
        self.analyst = make_user("analyst@example.com", role="analyst")
        self.developer = make_user("dev@example.com", role="developer")
        now = timezone.now()
        LoginEvent.objects.bulk_create([
            LoginEvent(user=self.analyst, email=self.analyst.email, created_at=now - timedelta(minutes=i),
                       ip="203.0.113.9", user_agent="UA", method="password", outcome="success", mfa=True)
            for i in range(55)
        ])

    def test_my_logins_are_paginated_newest_first(self):
        client = mfa_client(self.analyst)
        body = client.get("/api/access/me/logins/").json()
        self.assertEqual((body["count"], body["page"], body["pages"]), (55, 1, 2))
        self.assertEqual(len(body["results"]), 50)
        row = body["results"][0]
        self.assertEqual(set(row), {"id", "created_at", "email", "ip", "user_agent", "method", "outcome", "mfa"})
        stamps = [r["created_at"] for r in body["results"]]
        self.assertEqual(stamps, sorted(stamps, reverse=True))
        self.assertEqual(len(client.get("/api/access/me/logins/", {"page": 2}).json()["results"]), 5)
        self.assertEqual(mfa_client(self.manager).get("/api/access/me/logins/").json()["count"], 0)

    def test_staff_logins_need_team_or_audit_view_for_others(self):
        url = f"/api/access/staff/{self.analyst.pk}/logins/"
        self.assertEqual(mfa_client(self.analyst).get(url).json()["count"], 55)  # self
        self.assertEqual(mfa_client(self.analyst).get(f"/api/access/staff/{self.manager.pk}/logins/").status_code, 403)
        self.assertEqual(mfa_client(self.manager).get(url).status_code, 200)    # team.view
        self.assertEqual(mfa_client(self.developer).get(url).status_code, 200)  # audit.view
        self.assertEqual(mfa_client(self.manager).get("/api/access/staff/999999/logins/").status_code, 404)


@MFA_ON
class MemberAndOverviewTests(ClockMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.owner = make_user("owner@example.com", role="owner")
        self.manager = make_user("manager@example.com", role="manager")
        self.enrol(self.owner)

    def test_member_mfa_enrolled_and_overview_count(self):
        client = mfa_client(self.owner)
        results = {m["email"]: m for m in client.get("/api/access/staff/").json()["results"]}
        self.assertIs(results["owner@example.com"]["mfa_enrolled"], True)
        self.assertIs(results["manager@example.com"]["mfa_enrolled"], False)
        self.assertIs(client.get(f"/api/access/staff/{self.manager.pk}/").json()["mfa_enrolled"], False)
        self.assertEqual(client.get("/api/access/overview/").json()["staff_without_mfa"], 1)


@MFA_ON
class ResetMfaTests(ClockMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.owner = make_user("owner@example.com", role="owner")
        self.member = make_user("member@example.com", role="manager")
        self.owner_secret, _ = self.enrol(self.owner)
        self.enrol(self.member)

    def test_owner_resets_a_members_mfa(self):
        old = AccessToken.for_user(self.member)
        old["mfa"] = True
        old.set_iat(at_time=timezone.now() - timedelta(seconds=30))
        client = mfa_client(self.owner)
        url = f"/api/access/accounts/{self.member.pk}/reset-mfa/"
        self.assertEqual(client.post(url).json(), REAUTH_REQUIRED_BODY)
        response = client.post(url, **self.reauth_header(client, self.owner_secret))
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(
            (body["id"], body["mfa_enrolled"], body["had_device"]), (self.member.pk, False, True)
        )
        self.assertIn("tokens_valid_after", body)
        self.assertFalse(MfaDevice.objects.filter(user=self.member).exists())
        self.assertFalse(MfaBackupCode.objects.filter(user=self.member).exists())
        [entry] = entries(action="account.reset_mfa")
        self.assertEqual(entry.actor_id, self.owner.pk)
        self.assertEqual(bearer(old).get("/api/access/me/").json()["code"], "token_revoked")
        self.assertIs(login("member@example.com").json()["enrolled"], False)

    def test_only_the_owner_can_reset(self):
        manager = mfa_client(self.member)
        response = manager.post(f"/api/access/accounts/{self.owner.pk}/reset-mfa/")
        self.assertEqual(response.status_code, 403)
        self.assertTrue(MfaDevice.objects.filter(user=self.owner).exists())


class FlagDefaultsTests(SimpleTestCase):
    def test_the_test_runner_turns_the_flags_off(self):
        from django.conf import settings

        self.assertFalse(settings.ACCESS_REQUIRE_MFA)
        self.assertFalse(settings.ACCESS_REQUIRE_REAUTH)
        self.assertEqual(settings.STAFF_SESSION_MAX_AGE, timedelta(hours=12))

