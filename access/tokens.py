"""Issuing JWTs. Every sign-in path goes through ``issue_tokens``.

Claims added to both tokens (simplejwt copies the refresh token's claims onto
each access token it makes, and a rotated refresh token keeps them):

- ``mfa``: true once the user passed two-step verification
- ``auth_time``: when the user last proved who they are (epoch seconds)
- ``session_start``: when this sign-in began; refresh refuses staff sessions
  older than ``settings.STAFF_SESSION_MAX_AGE``
"""
from __future__ import annotations

import time

from rest_framework_simplejwt.tokens import RefreshToken

# Claims a refresh keeps unchanged (see AccessTokenRefreshSerializer).
SESSION_CLAIMS = ("mfa", "auth_time", "session_start")


def issue_tokens(user, *, mfa: bool = False, method: str = "password") -> dict:
    """``{"refresh", "access"}`` for ``user`` carrying the session claims.

    ``method`` names the first factor (password, google, facebook,
    email_link); it is kept for callers' bookkeeping, not put in the token.
    """
    now = int(time.time())
    refresh = RefreshToken.for_user(user)
    refresh["mfa"] = bool(mfa)
    refresh["auth_time"] = now
    refresh["session_start"] = now
    return {"refresh": str(refresh), "access": str(refresh.access_token)}
