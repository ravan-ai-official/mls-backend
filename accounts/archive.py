"""Archiving an account from Studio -> Users (the normal "delete").

Archiving is reversible and erases nothing:

- ``archive_account`` stamps ``archived_at`` / ``archived_by`` and sets
  ``tokens_valid_after`` to now, so every token the account holds stops
  working at once (access.authentication refuses archived accounts too).
- Sign-in (password, Google, Facebook, email link, two-step verification)
  refuses an archived account with ``ARCHIVED_DETAIL``
  (accounts.views.refuse_suspended).
- Their approved listings leave the public site while archived: the public
  listing querysets filter on ``visible_submitter_filter()``, so no listing
  status changes and restoring is lossless.
- Saved-search alerts, nearby alerts and digests skip archived accounts.
- A pending self-service deletion is not purged while archived.

``restore_account`` clears both fields; the account can sign in again and its
listings come back. Permanent deletion is a separate, stricter action
(mls.views_user_activity.StudioUserProfileAPIView.delete).
"""

from __future__ import annotations

import logging

from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)

ARCHIVED_MESSAGE = "This account has been archived. Contact us to restore it."
ARCHIVED_CODE = "account_archived"
ARCHIVED_DETAIL = {"detail": ARCHIVED_MESSAGE, "code": ARCHIVED_CODE}


def is_archived(user) -> bool:
    return getattr(user, "archived_at", None) is not None


def visible_submitter_filter(field: str = "submitted_by") -> Q:
    """Rows whose ``field`` user is not archived (rows without a user stay).

    ``<field>__archived_at__isnull=True`` joins LEFT OUTER, so a listing whose
    submitter was erased (NULL) still matches.
    """
    return Q(**{f"{field}__archived_at__isnull": True})


def archive_account(user, *, actor=None):
    """Archive ``user`` and end their sessions. Returns the user."""
    from access.permissions import clear_cache

    now = timezone.now()
    user.archived_at = now
    user.archived_by = actor if actor is not None and getattr(actor, "pk", None) else None
    user.tokens_valid_after = now
    user.save(update_fields=["archived_at", "archived_by", "tokens_valid_after"])
    clear_cache(user)
    logger.info("Account id=%s archived by user id=%s", user.pk, getattr(actor, "pk", None))
    return user


def restore_account(user, *, actor=None):
    """Lift the archive. Sessions ended by archiving stay ended."""
    from access.permissions import clear_cache

    user.archived_at = None
    user.archived_by = None
    user.save(update_fields=["archived_at", "archived_by"])
    clear_cache(user)
    logger.info("Account id=%s restored by user id=%s", user.pk, getattr(actor, "pk", None))
    return user
