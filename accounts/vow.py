"""Consumer access to sold data (TRREB / PropTx VOW rules 20-26).

Sold prices and other MLS® data that is not for the open internet may be shown
only to a person who registered, verified their email, accepted the Terms of Use
and, every 90 days, confirmed they still have a real interest in buying, selling
or renting. Each of those accesses is logged so the board can audit them.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from rest_framework.exceptions import Throttled

logger = logging.getLogger(__name__)

# Change this when the Terms change in substance: everyone is asked to accept again.
TERMS_VERSION = "2027-01"
CONFIRM_EVERY = timedelta(days=90)
# Kept at least 180 days after a 90-day access period ends (rule 24), and then some.
LOG_RETENTION = timedelta(days=400)
# A person browsing opens far fewer; a script copying the data opens more.
MAX_VIEWS_PER_HOUR = 1500

OK, TERMS, RECONFIRM = "ok", "terms", "reconfirm"


def access_state(user) -> str:
    """What the person must still do before they may see sold data."""
    if not getattr(settings, "VOW_TERMS_REQUIRED", True):
        return OK
    if user.terms_version != TERMS_VERSION or user.terms_accepted_at is None:
        return TERMS
    confirmed = user.vow_confirmed_at or user.terms_accepted_at
    return RECONFIRM if timezone.now() - confirmed > CONFIRM_EVERY else OK


def _blocked_key(user) -> str:
    return f"vow-blocked:{user.pk}"


def may_view_sold(user) -> bool:
    """Gate for every sold-data view. Marks the user so the access is logged."""
    if not getattr(user, "is_authenticated", False):
        return False
    allowed = getattr(user, "_vow_allowed", None)
    if allowed is None:
        allowed = user._vow_allowed = access_state(user) == OK
        if allowed and getattr(user, "pk", None) and cache.get(_blocked_key(user)):
            raise Throttled(detail="Too many pages opened in a short time. Please try again in an hour.")
    return allowed


def accept_terms(user, request=None) -> str:
    """Record the person's agreement (or 90-day confirmation). Returns which."""
    now = timezone.now()
    if user.terms_version != TERMS_VERSION or user.terms_accepted_at is None:
        user.terms_version, user.terms_accepted_at = TERMS_VERSION, now
        action = "terms_accepted"
    else:
        action = "reconfirmed"
    user.vow_confirmed_at = now
    user.__dict__.pop("_vow_allowed", None)
    user.save(update_fields=["terms_version", "terms_accepted_at", "vow_confirmed_at"])
    log(user, action, request, detail=f"Terms {TERMS_VERSION}")
    return action


def renew_with_password(user) -> None:
    """A new password renews the 90 days; it does not stand in for the Terms."""
    if user.terms_version == TERMS_VERSION and user.terms_accepted_at is not None:
        user.vow_confirmed_at = timezone.now()
        user.save(update_fields=["vow_confirmed_at"])


def log(user, action: str, request=None, *, detail: str = "", listing_key: str = "") -> None:
    """One audit line. Never breaks the request it records."""
    from access.audit import client_ip, user_agent

    from .models import VowAccessLog

    try:
        VowAccessLog.objects.create(
            user=user if user.pk else None,
            email=user.email,
            name=user.full_name[:300],
            action=action,
            listing_key=listing_key[:100],
            detail=detail[:500],
            ip=client_ip(request),
            user_agent=(user_agent(request) if request is not None else "")[:300],
        )
    except Exception:
        logger.exception("could not log VOW access for user id=%s", user.pk)


def note_view(user, request, *, staff: bool = False) -> None:
    """Log a request that was given sold data, once a minute per page."""
    import hashlib

    full = request.get_full_path()
    digest = hashlib.md5(full.encode()).hexdigest()
    if not cache.add(f"vow-view:{user.pk}:{digest}", 1, timeout=60):
        return
    match = getattr(request, "resolver_match", None)
    kwargs = getattr(match, "kwargs", None) or {}
    log(user, "view", request, detail=full, listing_key=str(kwargs.get("PropertyKey") or kwargs.get("listing_key") or ""))
    if staff:
        return
    hour = timezone.now().strftime("%Y%m%d%H")
    key = f"vow-count:{user.pk}:{hour}"
    cache.add(key, 0, timeout=2 * 3600)
    try:
        count = cache.incr(key)
    except ValueError:
        return
    if count == MAX_VIEWS_PER_HOUR:
        cache.set(_blocked_key(user), 1, timeout=3600)
        log(user, "blocked", request, detail=f"{count} pages in an hour: possible scraping")
        logger.warning("VOW access paused for user id=%s: %s pages in an hour", user.pk, count)


def purge_old_logs(now=None) -> int:
    from .models import VowAccessLog

    return VowAccessLog.objects.filter(at__lt=(now or timezone.now()) - LOG_RETENTION).delete()[0]


class VowAccessMiddleware:
    """Logs each API request in which sold data was unlocked for a person."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        try:
            user = getattr(request, "user", None)
            if getattr(user, "_vow_allowed", None) and response.status_code < 400:
                from access.middleware import _is_staff_user

                note_view(user, request, staff=_is_staff_user(user))
        except Exception:
            logger.exception("VOW access logging failed for %s", request.path)
        return response
