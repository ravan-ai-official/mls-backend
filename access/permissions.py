"""Who may do what in the Studio, and the DRF permission classes that enforce it.

Python API:

- ``effective_permissions(user)`` -> frozenset of permission codes
- ``user_has(user, code)`` / ``is_owner(user)`` / ``role_of(user)``
- ``check(request, code)``: raise 403 (and audit it) unless the user has ``code``
- ``require(*codes, any_of=False)``: a DRF permission class needing the codes
- ``ModulePermission``: maps the HTTP method to ``<view.access_module>.<action>``
- ``IsOwner`` / ``StudioMember``
- ``require_reauth(request)``: raise 403 ``reauth_required`` unless the request
  carries a fresh ``X-Reauth-Token``

All four permission classes subclass ``AccessPermission``.

Phase 2 (two-step verification):

- With ``settings.ACCESS_REQUIRE_MFA``, the permission classes and ``check()``
  refuse a Studio member (StaffProfile or superuser) whose access token lacks
  the ``mfa: true`` claim: 403 ``{"detail": ..., "code": "mfa_required"}``.
  A request authenticated without a token (session, force_authenticate) has
  no claims, so it counts as not verified.
- With ``settings.ACCESS_REQUIRE_REAUTH``, codes whose action is in
  ``SENSITIVE_ACTIONS`` (export, permanent_delete) also need re-authentication
  (``require_reauth``) in ``ModulePermission``, ``require()`` and ``check()``.
"""
from __future__ import annotations

import logging

from django.conf import settings
from django.core import signing
from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission

from .catalogue import ALL_PERMISSIONS, OWNER_ROLE_KEY, SENSITIVE_ACTIONS, describe

logger = logging.getLogger(__name__)

DEFAULT_METHOD_ACTIONS = {
    "GET": "view",
    "HEAD": "view",
    "OPTIONS": "view",
    "POST": "add",
    "PUT": "edit",
    "PATCH": "edit",
    "DELETE": "delete",
}

_EMPTY = frozenset()

MFA_REQUIRED_MESSAGE = "Two-step verification is required for Studio."
REAUTH_REQUIRED_MESSAGE = "Please confirm it's you to continue."
# Clients send POST /api/access/reauth/'s token back in this header.
REAUTH_HEADER = "X-Reauth-Token"
REAUTH_SALT = "access.reauth"
REAUTH_MAX_AGE = 600  # seconds


# --------------------------------------------------------------------------
# Lookups
# --------------------------------------------------------------------------

def staff_profile(user):
    """The user's StaffProfile, or None."""
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    try:
        return user.staff_access
    except (ObjectDoesNotExist, AttributeError):
        return None


def _is_suspended(user) -> bool:
    """Suspended, or archived (accounts/archive.py): either way, no Studio access."""
    return getattr(user, "suspended_at", None) is not None or getattr(user, "archived_at", None) is not None


def _owner_role():
    from .models import Role

    return Role.objects.filter(key=OWNER_ROLE_KEY).first()


def role_of(user):
    """The user's Role, or None. A superuser without a profile counts as Owner."""
    profile = staff_profile(user)
    if profile is not None:
        return profile.role
    if user is not None and getattr(user, "is_authenticated", False) and getattr(user, "is_superuser", False):
        return _owner_role()
    return None


def profile_permissions(profile) -> frozenset:
    """(role ∪ granted) − revoked for a profile, ignoring the account's state."""
    if profile is None:
        return _EMPTY
    if profile.role.is_owner:
        return ALL_PERMISSIONS
    codes = set(profile.role.permissions or []) | set(profile.granted or [])
    codes -= set(profile.revoked or [])
    return frozenset(codes & ALL_PERMISSIONS)


def effective_permissions(user) -> frozenset:
    """Every permission code the user holds right now.

    Empty for anonymous, inactive or suspended users. Superusers and holders
    of the owner role get every permission. Other Studio members get
    ``(role ∪ granted) − revoked``.

    Cached on the user object as ``user._access_perms`` (see ``clear_cache``).
    When temporary codes are included, the cache also remembers the soonest
    ``expires_at`` (``user._access_perms_until``) and is recomputed once that
    passes, so a long-lived user object never keeps an expired grant.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return _EMPTY
    cached = getattr(user, "_access_perms", None)
    if cached is not None:
        until = getattr(user, "_access_perms_until", None)
        if until is None or timezone.now() < until:
            return cached
    until = None
    if not getattr(user, "is_active", False) or _is_suspended(user):
        perms = _EMPTY
    elif getattr(user, "is_superuser", False):
        perms = ALL_PERMISSIONS
    else:
        perms = profile_permissions(staff_profile(user))
    try:
        user._access_perms = perms
        user._access_perms_until = until
    except Exception:  # pragma: no cover - read-only user objects
        pass
    return perms


def clear_cache(user) -> None:
    """Forget the cached permission set (after changing the user's access)."""
    if user is None:
        return
    for attr in ("_access_perms", "_access_perms_until"):
        if hasattr(user, attr):
            try:
                delattr(user, attr)
            except AttributeError:  # pragma: no cover
                pass


def user_has(user, code: str) -> bool:
    return code in effective_permissions(user)


def is_owner(user) -> bool:
    """Superuser or owner role, active and not suspended."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False) or _is_suspended(user):
        return False
    if getattr(user, "is_superuser", False):
        return True
    profile = staff_profile(user)
    return bool(profile is not None and profile.role.is_owner)


def holds_owner_role(user) -> bool:
    """Superuser or owner role, whatever the account's state."""
    if getattr(user, "is_superuser", False):
        return True
    profile = staff_profile(user)
    return bool(profile is not None and profile.role.is_owner)


def denied_message(code: str) -> str:
    return f"You don't have permission to {describe(code)}."


# --------------------------------------------------------------------------
# Two-step verification and re-authentication
# --------------------------------------------------------------------------

def mfa_required_detail() -> dict:
    return {"detail": MFA_REQUIRED_MESSAGE, "code": "mfa_required"}


def reauth_required_detail() -> dict:
    return {"detail": REAUTH_REQUIRED_MESSAGE, "code": "reauth_required"}


class MfaRequired(PermissionDenied):
    """403 ``{"detail": ..., "code": "mfa_required"}``."""

    default_code = "mfa_required"

    def __init__(self):
        super().__init__(mfa_required_detail(), code="mfa_required")


class ReauthRequired(PermissionDenied):
    """403 ``{"detail": ..., "code": "reauth_required"}``."""

    default_code = "reauth_required"

    def __init__(self):
        super().__init__(reauth_required_detail(), code="reauth_required")


def is_studio_user(user) -> bool:
    """A Studio member for MFA purposes: holds a StaffProfile, or is a superuser."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    return bool(getattr(user, "is_superuser", False) or staff_profile(user) is not None)


def token_claims(request) -> dict:
    """The claims of the request's access token ({} without one)."""
    auth = getattr(request, "auth", None)
    payload = getattr(auth, "payload", None)
    if isinstance(payload, dict):
        return payload
    if isinstance(auth, dict):
        return auth
    return {}


def token_has_mfa(request) -> bool:
    return token_claims(request).get("mfa") is True


def mfa_satisfied(request) -> bool:
    """False only for a Studio member whose token lacks ``mfa: true`` (when required)."""
    if not getattr(settings, "ACCESS_REQUIRE_MFA", True):
        return True
    if not is_studio_user(getattr(request, "user", None)):
        return True
    return token_has_mfa(request)


def is_sensitive(code: str) -> bool:
    return str(code).partition(".")[2] in SENSITIVE_ACTIONS


def make_reauth_token(user) -> str:
    return signing.dumps({"uid": user.pk}, salt=REAUTH_SALT)


def reauth_token_valid(request) -> bool:
    """True if the X-Reauth-Token header holds a live token for request.user."""
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    raw = getattr(request, "_request", request)
    token = str((getattr(raw, "META", {}) or {}).get("HTTP_X_REAUTH_TOKEN") or "").strip()
    if not token:
        return False
    try:
        data = signing.loads(token, salt=REAUTH_SALT, max_age=REAUTH_MAX_AGE)
    except signing.BadSignature:  # includes SignatureExpired
        return False
    return isinstance(data, dict) and data.get("uid") == user.pk


def reauth_satisfied(request) -> bool:
    if not getattr(settings, "ACCESS_REQUIRE_REAUTH", True):
        return True
    return reauth_token_valid(request)


def require_reauth(request, codes=()) -> None:
    """Raise 403 ``reauth_required`` unless the request carries a fresh re-auth token.

    Call it at the top of a view method doing something sensitive. The client
    gets a token from POST /api/access/reauth/ and retries with it in the
    ``X-Reauth-Token`` header.
    """
    if reauth_satisfied(request):
        return
    _audit_denial(request, list(codes), reason="reauth_required")
    raise ReauthRequired()


def _gate(request, codes, view=None):
    """The denial detail if MFA or re-auth blocks an otherwise allowed request.

    Called once the permission codes have passed. MFA is checked first;
    re-auth applies only when some code is sensitive.
    """
    if not mfa_satisfied(request):
        _audit_denial(request, codes, view, reason="mfa_required")
        return mfa_required_detail()
    if any(is_sensitive(c) for c in codes) and not reauth_satisfied(request):
        _audit_denial(request, codes, view, reason="reauth_required")
        return reauth_required_detail()
    return None


def _has_codes(user, codes, any_of: bool) -> tuple[bool, list[str]]:
    """(allowed, missing codes). The Owner passes every check."""
    codes = list(codes)
    if is_owner(user):
        return True, []
    perms = effective_permissions(user)
    unknown = [c for c in codes if c not in ALL_PERMISSIONS]
    if unknown:
        logger.warning("Permission check for codes not in the catalogue: %s", ", ".join(unknown))
    missing = [c for c in codes if c not in perms]
    if not codes:
        return bool(perms), []
    if any_of:
        return len(missing) < len(codes), (missing if len(missing) == len(codes) else [])
    return not missing, missing


# --------------------------------------------------------------------------
# Denials
# --------------------------------------------------------------------------

def _audit_denial(request, codes, view=None, reason="") -> None:
    from .audit import raw_request, record

    raw = raw_request(request)
    # DRF's OPTIONS metadata probes permissions for every method with a cloned
    # request; those are not real attempts.
    if getattr(raw, "method", "") == "OPTIONS":
        return
    codes = list(codes)
    module = codes[0].partition(".")[0] if codes else (getattr(view, "access_module", "") or "")
    metadata = {
        "required": codes,
        "path": getattr(raw, "path", ""),
        "method": getattr(request, "method", ""),
    }
    if view is not None:
        metadata["view"] = type(view).__name__
    if reason:
        metadata["reason"] = reason
    record(request, action="access.denied", module=module, outcome="denied", metadata=metadata)


def check(request, code: str) -> None:
    """Raise PermissionDenied (403) unless request.user holds ``code``.

    The denial is recorded as ``access.denied``. Use it inside a view when the
    body decides what is being done, e.g. a PATCH that publishes.
    """
    user = getattr(request, "user", None)
    allowed, _missing = _has_codes(user, [code], any_of=False)
    if allowed:
        _raise_gate(request, [code])
        return
    _audit_denial(request, [code])
    raise PermissionDenied(denied_message(code))


def check_any(request, *codes: str) -> None:
    """Like ``check`` but passes if the user holds any of ``codes``."""
    user = getattr(request, "user", None)
    allowed, _missing = _has_codes(user, codes, any_of=True)
    if allowed:
        _raise_gate(request, codes)
        return
    _audit_denial(request, codes)
    raise PermissionDenied(denied_message(codes[0]) if codes else "You don't have permission to do that.")


def _raise_gate(request, codes) -> None:
    detail = _gate(request, list(codes))
    if detail is None:
        return
    raise MfaRequired() if detail["code"] == "mfa_required" else ReauthRequired()


# --------------------------------------------------------------------------
# DRF permission classes
# --------------------------------------------------------------------------

class AccessPermission(BasePermission):
    """Base class of every access permission (used by the coverage test)."""

    message = "You don't have permission to do that."

    @staticmethod
    def _authenticated(request) -> bool:
        user = getattr(request, "user", None)
        return bool(user is not None and getattr(user, "is_authenticated", False))

    def _passes_gate(self, request, codes, view=None) -> bool:
        """MFA (and re-auth for sensitive codes); sets the 403 body on failure."""
        detail = _gate(request, list(codes), view)
        if detail is None:
            return True
        self.message = detail
        self.code = detail["code"]
        return False


def require(*codes: str, any_of: bool = False):
    """A DRF permission class that needs every code (or any, with ``any_of``).

    ``permission_classes = [require("precon.view")]``
    """
    if not codes:
        raise ImproperlyConfigured("require() needs at least one permission code.")
    unknown = [c for c in codes if c not in ALL_PERMISSIONS]
    if unknown:
        raise ImproperlyConfigured("require(): unknown permission codes: " + ", ".join(unknown))
    required = tuple(codes)

    class RequirePermission(AccessPermission):
        codes = required
        any = any_of

        def has_permission(self, request, view):
            if not self._authenticated(request):
                return False
            allowed, missing = _has_codes(request.user, required, any_of)
            if not allowed:
                self.message = denied_message((missing or list(required))[0])
                _audit_denial(request, required, view)
                return False
            return self._passes_gate(request, required, view)

    label = ("any of " if any_of else "") + ", ".join(required)
    RequirePermission.__name__ = f"require({label})"
    RequirePermission.__qualname__ = RequirePermission.__name__
    return RequirePermission


class ModulePermission(AccessPermission):
    """Permission from the view's module and the request method.

    The view sets ``access_module = "precon"``. The method maps to an action:
    GET/HEAD/OPTIONS -> view, POST -> add, PUT/PATCH -> edit, DELETE -> delete.
    ``access_actions = {"POST": "publish"}`` overrides single methods (merged
    over the defaults); a value may be an action, a full code
    ("precon.publish"), or a list of either (all needed). A view method
    ``get_required_permissions(self, request) -> list[str]`` wins over both;
    an empty list there means "any Studio member".
    """

    def required_codes(self, request, view) -> list[str]:
        getter = getattr(view, "get_required_permissions", None)
        if callable(getter):
            return list(getter(request) or [])
        module = getattr(view, "access_module", None)
        if not module:
            raise ImproperlyConfigured(
                f"{type(view).__name__} uses ModulePermission without access_module "
                "or get_required_permissions()."
            )
        actions = dict(DEFAULT_METHOD_ACTIONS)
        for method, action in (getattr(view, "access_actions", None) or {}).items():
            actions[str(method).upper()] = action
        action = actions.get((request.method or "").upper())
        if action is None:
            return [f"{module}.__unmapped_{(request.method or '').lower()}"]
        values = action if isinstance(action, (list, tuple)) else [action]
        return [v if "." in v else f"{module}.{v}" for v in values]

    def has_permission(self, request, view):
        if not self._authenticated(request):
            return False
        codes = self.required_codes(request, view)
        allowed, missing = _has_codes(request.user, codes, any_of=False)
        if not allowed:
            self.message = (
                denied_message((missing or codes)[0]) if codes
                else "You don't have access to the Studio."
            )
            _audit_denial(request, codes, view)
            return False
        return self._passes_gate(request, codes, view)


class IsOwner(AccessPermission):
    """Only the Owner (superuser or owner role, not suspended)."""

    message = "Only the Owner can do this."

    def has_permission(self, request, view):
        if not self._authenticated(request):
            return False
        if is_owner(request.user):
            return self._passes_gate(request, [], view)
        _audit_denial(request, [], view, reason="owner_only")
        return False


class StudioMember(AccessPermission):
    """Anyone holding at least one Studio permission."""

    message = "You don't have access to the Studio."

    def has_permission(self, request, view):
        if not self._authenticated(request):
            return False
        if effective_permissions(request.user):
            return self._passes_gate(request, [], view)
        _audit_denial(request, [], view, reason="not_studio_member")
        return False
