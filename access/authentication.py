"""JWT authentication that honours suspension and "sign out everywhere".

``AccessJWTAuthentication`` is the only entry in
``REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"]``. After simplejwt
resolves the user it refuses (401) suspended or inactive accounts and tokens
issued before ``user.tokens_valid_after``. ``AccessTokenRefreshSerializer``
applies the same checks when a refresh token is exchanged, keeps the session
claims (``mfa``, ``auth_time``, ``session_start``; see access.tokens) and
ends Studio sessions older than ``settings.STAFF_SESSION_MAX_AGE`` with 401
``{"detail": ..., "code": "session_expired"}``.
"""
from __future__ import annotations

import time
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.settings import api_settings

SUSPENDED_MESSAGE = "This account is suspended."
INACTIVE_MESSAGE = "This account is not active."
REVOKED_MESSAGE = "This session has been signed out. Please sign in again."
SESSION_EXPIRED_MESSAGE = "Your Studio session expired. Please sign in again."


def token_revoked(user, iat) -> bool:
    """True if a token issued at ``iat`` (seconds) predates the user's cut-off.

    Strict comparison on whole seconds: a token issued in the same second as
    the revocation is still accepted, so a sign-in right after "sign out
    everywhere" is never refused.
    """
    cutoff = getattr(user, "tokens_valid_after", None)
    if cutoff is None:
        return False
    try:
        iat = int(iat)
    except (TypeError, ValueError):
        # A token without iat cannot prove it is newer than the cut-off.
        return True
    return iat < int(cutoff.timestamp())


def _refuse(error):
    """401 whose body carries the code too: {"detail": ..., "code": ...}."""
    message, code = error
    return AuthenticationFailed({"detail": message, "code": code}, code=code)


def account_state_error(user, iat):
    """(message, code) if the account or token must be refused, else None."""
    if getattr(user, "suspended_at", None) is not None:
        return SUSPENDED_MESSAGE, "account_suspended"
    if getattr(user, "archived_at", None) is not None:
        from accounts.archive import ARCHIVED_CODE, ARCHIVED_MESSAGE

        return ARCHIVED_MESSAGE, ARCHIVED_CODE
    if not getattr(user, "is_active", False):
        return INACTIVE_MESSAGE, "user_inactive"
    if token_revoked(user, iat):
        return REVOKED_MESSAGE, "token_revoked"
    return None


class AccessJWTAuthentication(JWTAuthentication):
    def authenticate(self, request):
        result = super().authenticate(request)
        if result is None:
            return None
        user, token = result
        error = account_state_error(user, token.payload.get("iat"))
        if error is not None:
            raise _refuse(error)
        return user, token


def staff_session_expired(user, payload) -> bool:
    """True if a Studio member's sign-in began more than STAFF_SESSION_MAX_AGE ago.

    Customers' sessions never expire this way. A staff token without
    ``session_start`` predates Phase 2; with ACCESS_REQUIRE_MFA it counts as
    expired, so the member signs in again with two-step verification.
    """
    from .permissions import is_studio_user

    if not is_studio_user(user):
        return False
    start = payload.get("session_start")
    if start is None:
        return bool(getattr(settings, "ACCESS_REQUIRE_MFA", True))
    try:
        start = int(start)
    except (TypeError, ValueError):
        return True
    max_age = getattr(settings, "STAFF_SESSION_MAX_AGE", None) or timedelta(hours=12)
    return time.time() - start > max_age.total_seconds()


class AccessTokenRefreshSerializer(TokenRefreshSerializer):
    """simplejwt's refresh, plus account checks and the staff session limit."""

    def validate(self, attrs):
        from .tokens import SESSION_CLAIMS

        refresh = self.token_class(attrs["refresh"])  # TokenError -> 401 in the view
        user_id = refresh.payload.get(api_settings.USER_ID_CLAIM)
        user = None
        if user_id is not None:
            user = get_user_model().objects.filter(**{api_settings.USER_ID_FIELD: user_id}).first()
        if user is None:
            raise AuthenticationFailed(
                self.error_messages["no_active_account"], "no_active_account"
            )
        error = account_state_error(user, refresh.payload.get("iat"))
        if error is not None:
            raise _refuse(error)
        if not api_settings.USER_AUTHENTICATION_RULE(user):
            raise AuthenticationFailed(
                self.error_messages["no_active_account"], "no_active_account"
            )
        if staff_session_expired(user, refresh.payload):
            from .mfa import log_login_event

            log_login_event(
                self.context.get("request"),
                user=user,
                method="refresh_denied",
                outcome="session_expired",
                mfa=refresh.payload.get("mfa") is True,
            )
            raise _refuse((SESSION_EXPIRED_MESSAGE, "session_expired"))

        # The new access token, and the rotated refresh token below, keep the
        # session claims unchanged (auth_time too: a refresh proves nothing).
        access = refresh.access_token
        for claim in SESSION_CLAIMS:
            if claim in refresh.payload:
                access[claim] = refresh.payload[claim]
        data = {"access": str(access)}

        if api_settings.ROTATE_REFRESH_TOKENS:
            if api_settings.BLACKLIST_AFTER_ROTATION:
                try:
                    refresh.blacklist()
                except AttributeError:  # blacklist app not installed
                    pass
            # Same token object: every other claim (mfa, session_start...) stays.
            refresh.set_jti()
            refresh.set_exp()
            refresh.set_iat()
            refresh.outstand()
            data["refresh"] = str(refresh)
        return data


try:  # Keep the OpenAPI schema's jwtAuth scheme for the subclass.
    from drf_spectacular.contrib.rest_framework_simplejwt import (
        SimpleJWTScheme,
        TokenRefreshSerializerExtension,
    )

    class AccessJWTScheme(SimpleJWTScheme):
        target_class = "access.authentication.AccessJWTAuthentication"

    class AccessTokenRefreshSerializerExtension(TokenRefreshSerializerExtension):
        target_class = "access.authentication.AccessTokenRefreshSerializer"

except Exception:  # pragma: no cover - drf_spectacular missing or changed
    pass
