"""Two-step verification for Studio members.

- Authenticator-app devices (TOTP, access/totp.py) with Fernet-encrypted
  secrets, and one-time backup codes
- The sign-in challenge: after the first factor a Studio member gets a signed
  ``mfa_token`` (10 minutes) instead of JWTs
- Lockout: 5 wrong codes for one mfa_token, or 10 for one account within
  15 minutes, lock two-step verification for that account for 15 minutes
- Login history (``LoginEvent``) for every staff sign-in attempt
- Owner reset

Errors are ``MfaError`` carrying a message, a machine code and an HTTP status.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import time

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import PBKDF2PasswordHasher, make_password
from django.core import signing
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import totp
from .audit import client_ip, raw_request, record, user_agent
from .models import LoginEvent, MfaBackupCode, MfaDevice
from .permissions import is_studio_user

logger = logging.getLogger(__name__)

MFA_TOKEN_SALT = "access.mfa"
MFA_TOKEN_MAX_AGE = 600  # seconds

BACKUP_CODE_COUNT = 10
BACKUP_CODE_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"

LOCK_SECONDS = 15 * 60
TOKEN_FAILURE_LIMIT = 5
USER_FAILURE_LIMIT = 10
USER_FAILURE_WINDOW = 15 * 60

LOCKED_MESSAGE = "Too many incorrect codes. Two-step verification is locked for 15 minutes."
INVALID_CODE_MESSAGE = "That code didn't work. Check your authenticator app and try again."
REUSED_CODE_MESSAGE = "That code has already been used. Wait for the next one and try again."
INVALID_BACKUP_CODE_MESSAGE = "That backup code didn't work, or it has already been used."
SUSPENDED_MESSAGE = "This account is suspended."


class MfaError(Exception):
    def __init__(self, message: str, code: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code

    def as_dict(self) -> dict:
        return {"detail": self.message, "code": self.code}


# --------------------------------------------------------------------------
# Who needs it
# --------------------------------------------------------------------------

def mfa_required_for(user) -> bool:
    """True if signing ``user`` in needs the second step (Studio members)."""
    return bool(getattr(settings, "ACCESS_REQUIRE_MFA", True)) and is_studio_user(user)


# --------------------------------------------------------------------------
# Secrets at rest
# --------------------------------------------------------------------------

def _fernet():
    from cryptography.fernet import Fernet

    key = (getattr(settings, "MFA_ENCRYPTION_KEY", "") or "").strip()
    if not key:
        digest = hashlib.sha256(b"mfa:" + settings.SECRET_KEY.encode("utf-8")).digest()
        key = base64.urlsafe_b64encode(digest)
    return Fernet(key)


def encrypt_secret(secret: str) -> str:
    return _fernet().encrypt(secret.encode("utf-8")).decode("ascii")


def decrypt_secret(value: str) -> str:
    return _fernet().decrypt(value.encode("ascii")).decode("utf-8")


# --------------------------------------------------------------------------
# Devices
# --------------------------------------------------------------------------

def get_device(user):
    return MfaDevice.objects.filter(user_id=user.pk).first()


def is_enrolled(user) -> bool:
    return MfaDevice.objects.filter(user_id=user.pk, confirmed_at__isnull=False).exists()


def device_enrolled(user) -> bool:
    """Like ``is_enrolled`` but uses a prefetched ``user.mfa_device`` if loaded."""
    from django.core.exceptions import ObjectDoesNotExist

    try:
        device = user.mfa_device
    except ObjectDoesNotExist:
        return False
    return device is not None and device.confirmed_at is not None


def begin_enrolment(user) -> dict:
    """A new secret for ``user``. Returns ``{"secret", "otpauth_uri", "qr_svg"}``.

    Without a confirmed device the (unconfirmed) device gets the new secret.
    A confirmed device keeps working: the new secret waits as pending until
    ``confirm_enrolment``.
    """
    secret = totp.generate_secret()
    encrypted = encrypt_secret(secret)
    device = get_device(user)
    if device is None:
        try:
            with transaction.atomic():
                device = MfaDevice.objects.create(user=user, secret_encrypted=encrypted)
        except IntegrityError:  # created concurrently
            device = get_device(user)
    if device.confirmed_at is not None:
        device.pending_secret_encrypted = encrypted
        device.save(update_fields=["pending_secret_encrypted"])
    else:
        device.secret_encrypted = encrypted
        device.pending_secret_encrypted = ""
        device.last_used_step = 0
        device.save(update_fields=["secret_encrypted", "pending_secret_encrypted", "last_used_step"])
    uri = totp.otpauth_uri(secret, user.email)
    return {"secret": secret, "otpauth_uri": uri, "qr_svg": totp.qr_svg(uri)}


def _match(secret: str, code, last_used_step: int) -> int:
    """The accepted step, or MfaError invalid_code / code_reused."""
    step = totp.match_step(secret, code)
    if step is None:
        raise MfaError(INVALID_CODE_MESSAGE, "invalid_code")
    if step <= int(last_used_step or 0):
        raise MfaError(REUSED_CODE_MESSAGE, "code_reused")
    return step


def confirm_enrolment(user, code) -> list[str]:
    """Confirm the new secret with a code from it. Returns fresh backup codes."""
    device = get_device(user)
    if device is None:
        raise MfaError("Start setting up two-step verification first.", "enrolment_not_started")
    pending = device.pending_secret_encrypted if device.confirmed_at else device.secret_encrypted
    if not pending:
        raise MfaError("Start setting up two-step verification first.", "enrolment_not_started")
    step = _match(decrypt_secret(pending), code, device.last_used_step)
    with transaction.atomic():
        device.secret_encrypted = pending
        device.pending_secret_encrypted = ""
        device.confirmed_at = timezone.now()
        device.last_used_step = step
        device.save(update_fields=["secret_encrypted", "pending_secret_encrypted", "confirmed_at", "last_used_step"])
        codes = regenerate_backup_codes(user)
    return codes


def verify_code(user, code) -> int:
    """Check a TOTP code against the confirmed device and use it up."""
    device = MfaDevice.objects.filter(user_id=user.pk, confirmed_at__isnull=False).first()
    if device is None or not device.secret_encrypted:
        raise MfaError("Two-step verification isn't set up for this account.", "not_enrolled")
    step = _match(decrypt_secret(device.secret_encrypted), code, device.last_used_step)
    # Conditional update: two requests racing with one code can't both win.
    used = MfaDevice.objects.filter(pk=device.pk, last_used_step__lt=step).update(last_used_step=step)
    if not used:
        raise MfaError(REUSED_CODE_MESSAGE, "code_reused")
    return step


# --------------------------------------------------------------------------
# Backup codes
# --------------------------------------------------------------------------

class _BackupCodeHasher(PBKDF2PasswordHasher):
    """PBKDF2 with fewer rounds than passwords: each code is checked against up
    to ten hashes, and a random 8-character code is far harder to guess than a
    password. The output is a normal ``pbkdf2_sha256$...`` hash."""

    iterations = 100_000


_HASHER = _BackupCodeHasher()


def normalize_backup_code(value) -> str:
    """Lower-case letters and digits only: "ABCD-1234" -> "abcd1234"."""
    return "".join(ch for ch in str(value or "").lower() if ch.isascii() and ch.isalnum())


def _new_backup_code() -> str:
    raw = "".join(secrets.choice(BACKUP_CODE_ALPHABET) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


def regenerate_backup_codes(user) -> list[str]:
    """Replace every backup code with ten new ones. Returns them (shown once)."""
    codes = [_new_backup_code() for _ in range(BACKUP_CODE_COUNT)]
    with transaction.atomic():
        MfaBackupCode.objects.filter(user_id=user.pk).delete()
        MfaBackupCode.objects.bulk_create([
            MfaBackupCode(user=user, code_hash=make_password(normalize_backup_code(c), hasher=_HASHER))
            for c in codes
        ])
    return codes


def use_backup_code(user, value) -> bool:
    """True if ``value`` is an unused backup code of ``user`` (it is then used up)."""
    code = normalize_backup_code(value)
    if len(code) != 8:
        return False
    for row in MfaBackupCode.objects.filter(user_id=user.pk, used_at__isnull=True):
        if _HASHER.verify(code, row.code_hash):
            used = MfaBackupCode.objects.filter(pk=row.pk, used_at__isnull=True).update(used_at=timezone.now())
            return used == 1
    return False


def backup_codes_remaining(user) -> int:
    return MfaBackupCode.objects.filter(user_id=user.pk, used_at__isnull=True).count()


# --------------------------------------------------------------------------
# The sign-in challenge
# --------------------------------------------------------------------------

def mask_email(email: str) -> str:
    local, sep, domain = (email or "").partition("@")
    if not sep:
        return "***"
    keep = 1 if len(local) <= 4 else 2
    return f"{local[:keep]}***@{domain}"


def make_mfa_token(user, method: str) -> str:
    return signing.dumps({"uid": user.pk, "m": method, "iat": int(time.time())}, salt=MFA_TOKEN_SALT)


def read_mfa_token(token, request=None):
    """``(user, method)`` from an mfa_token, or MfaError.

    Refused when expired or tampered with, when the account is gone, inactive
    or suspended (403 ``account_suspended``, audited like a suspended
    sign-in), or when it was signed out everywhere after the token was made.
    """
    token = str(token or "").strip()
    if not token:
        raise MfaError("Your sign-in session is missing. Please sign in again.", "mfa_token_invalid")
    try:
        data = signing.loads(token, salt=MFA_TOKEN_SALT, max_age=MFA_TOKEN_MAX_AGE)
    except signing.SignatureExpired:
        raise MfaError("Your sign-in took too long. Please sign in again.", "mfa_token_expired")
    except signing.BadSignature:
        raise MfaError("Your sign-in session is not valid. Please sign in again.", "mfa_token_invalid")
    if not isinstance(data, dict):
        raise MfaError("Your sign-in session is not valid. Please sign in again.", "mfa_token_invalid")
    user = get_user_model().objects.filter(pk=data.get("uid")).first()
    if user is None or not user.is_active:
        raise MfaError("Your sign-in session is not valid. Please sign in again.", "mfa_token_invalid")
    if user.suspended_at is not None:
        record(
            request,
            action="auth.login_failed",
            module="security",
            target=user,
            metadata={"email": user.email, "reason": "suspended", "step": "mfa"},
            outcome="failed",
        )
        log_login_event(request, user=user, method=LoginEvent.METHOD_MFA,
                        outcome=LoginEvent.OUTCOME_BLOCKED_SUSPENDED)
        raise MfaError(SUSPENDED_MESSAGE, "account_suspended", 403)
    cutoff = getattr(user, "tokens_valid_after", None)
    if cutoff is not None and int(data.get("iat") or 0) < int(cutoff.timestamp()):
        raise MfaError("Your sign-in session has ended. Please sign in again.", "mfa_token_invalid")
    return user, str(data.get("m") or LoginEvent.METHOD_PASSWORD)


def start_challenge(request, user, method: str) -> dict:
    """The 200 body a Studio member gets after the first factor."""
    log_login_event(request, user=user, method=method, outcome=LoginEvent.OUTCOME_MFA_REQUIRED)
    return {
        "mfa_required": True,
        "mfa_token": make_mfa_token(user, method),
        "enrolled": is_enrolled(user),
        "email": mask_email(user.email),
    }


# --------------------------------------------------------------------------
# Lockout (Django cache)
# --------------------------------------------------------------------------

def _key(*parts) -> str:
    return "access:mfa:" + ":".join(str(p) for p in parts)


def _token_key(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()[:40]


def _bump(key: str, timeout: int) -> int:
    if cache.add(key, 1, timeout):
        return 1
    try:
        return cache.incr(key)
    except ValueError:  # expired between add and incr
        cache.set(key, 1, timeout)
        return 1


def is_locked(user) -> bool:
    return cache.get(_key("lock", user.pk)) is not None


def ensure_not_locked(user) -> None:
    if is_locked(user):
        raise MfaError(LOCKED_MESSAGE, "mfa_locked", 429)


def register_failure(user, mfa_token: str | None = None) -> bool:
    """Count a wrong code. True if this failure locked the account."""
    user_count = _bump(_key("fail", "user", user.pk), USER_FAILURE_WINDOW)
    token_count = _bump(_key("fail", "token", _token_key(mfa_token)), LOCK_SECONDS) if mfa_token else 0
    if user_count >= USER_FAILURE_LIMIT or token_count >= TOKEN_FAILURE_LIMIT:
        cache.set(_key("lock", user.pk), int(time.time()) + LOCK_SECONDS, LOCK_SECONDS)
        cache.delete(_key("fail", "user", user.pk))
        return True
    return False


def clear_failures(user, mfa_token: str | None = None) -> None:
    keys = [_key("fail", "user", user.pk)]
    if mfa_token:
        keys.append(_key("fail", "token", _token_key(mfa_token)))
    cache.delete_many(keys)


def unlock(user) -> None:
    cache.delete_many([_key("lock", user.pk), _key("fail", "user", user.pk)])


def handle_failure(request, user, exc: MfaError, *, method: str, mfa_token: str | None = None,
                   context: str = "sign_in") -> MfaError:
    """Bookkeeping for a wrong code. Returns the error to answer with.

    Writes a LoginEvent (sign-in only) and audits ``auth.mfa_failed``; when
    the failure trips the lock, also ``locked_out`` / ``auth.mfa_locked``, and
    the answer becomes 429 ``mfa_locked``.
    """
    locked = register_failure(user, mfa_token)
    if context == "sign_in":
        log_login_event(request, user=user, method=method, outcome=LoginEvent.OUTCOME_MFA_FAILED)
    record(
        request,
        action="auth.mfa_failed",
        module="security",
        actor=user if context != "sign_in" else None,
        target=user,
        metadata={"email": user.email, "context": context, "reason": exc.code},
        outcome="failed",
    )
    if not locked:
        return exc
    if context == "sign_in":
        log_login_event(request, user=user, method=method, outcome=LoginEvent.OUTCOME_LOCKED_OUT)
    record(
        request,
        action="auth.mfa_locked",
        module="security",
        target=user,
        metadata={"email": user.email, "context": context, "minutes": LOCK_SECONDS // 60},
        outcome="failed",
    )
    return MfaError(LOCKED_MESSAGE, "mfa_locked", 429)


# --------------------------------------------------------------------------
# Owner reset
# --------------------------------------------------------------------------

def reset_mfa(user, *, actor=None, request=None) -> bool:
    """Remove the device and backup codes and sign the account out everywhere.

    The user sets up an authenticator again at their next sign-in. Returns
    whether a device existed.
    """
    with transaction.atomic():
        had_device = MfaDevice.objects.filter(user_id=user.pk).exists()
        MfaDevice.objects.filter(user_id=user.pk).delete()
        MfaBackupCode.objects.filter(user_id=user.pk).delete()
        user.tokens_valid_after = timezone.now()
        user.save(update_fields=["tokens_valid_after"])
    unlock(user)
    record(
        request,
        actor=actor,
        action="account.reset_mfa",
        module="security",
        target=user,
        changes={"mfa_enrolled": {"from": had_device, "to": False}},
        metadata={"email": user.email},
    )
    return had_device


# --------------------------------------------------------------------------
# Login history
# --------------------------------------------------------------------------

def log_login_event(request, *, user=None, email="", method, outcome, mfa=False):
    """Write a LoginEvent. Never raises."""
    try:
        raw = raw_request(request) if request is not None else None
        if not email and user is not None:
            email = getattr(user, "email", "") or ""
        return LoginEvent.objects.create(
            user=user if user is not None and getattr(user, "pk", None) else None,
            email=str(email or "").strip().lower()[:254],
            ip=client_ip(raw) if raw is not None else None,
            user_agent=user_agent(raw) if raw is not None else "",
            method=method,
            outcome=outcome,
            mfa=bool(mfa),
        )
    except Exception:
        logger.exception("Login event failed (method=%s, outcome=%s)", method, outcome)
        return None


def record_sign_in(request, user, *, mfa: bool, method: str, first_factor: str | None = None) -> None:
    """A successful staff sign-in: ``auth.login`` in the audit log plus a LoginEvent."""
    metadata = {
        "path": getattr(raw_request(request), "path", "") if request is not None else "",
        "mfa": bool(mfa),
        "method": method,
    }
    if first_factor:
        metadata["first_factor"] = first_factor
    record(
        request,
        action="auth.login",
        module="security",
        actor=user,
        target=user,
        metadata=metadata,
    )
    log_login_event(request, user=user, method=method, outcome=LoginEvent.OUTCOME_SUCCESS, mfa=mfa)
