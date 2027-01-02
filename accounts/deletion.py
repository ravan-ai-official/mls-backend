"""
Self-service account deletion with a grace period.

Deleting an account does not erase it at once:

1. ``schedule_deletion`` switches it off (``is_active=False``, so every JWT it
   holds stops working), stamps ``deletion_scheduled_at`` and emails the user
   the date it will be erased. Alerts and digests stop because every sender
   skips accounts with a deletion date.
2. Signing in again before then (password, Google, Facebook, or a password
   reset) calls ``restore_if_pending``, which turns it back on as it was.
3. ``purge_due_accounts``, run daily, erases accounts whose grace period has
   passed. Their saved homes, searches, alerts and notes go with them
   (CASCADE); inquiries sent to realtors and anonymous analytics are kept with
   the user detached (SET_NULL), as are their contacts in the CRM.

Invariant: anything that sets ``is_active=True`` also clears
``deletion_scheduled_at``, or the purge would later erase an active account.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail

from backend.email_layout import button, callout, divider, greeting_for, paragraph, render_email, site_url, small
from django.utils import timezone

from . import vow
from .models import EmailChangeRequest, EmailVerificationToken, PasswordResetToken

logger = logging.getLogger(__name__)

ACCOUNT_DELETION_GRACE = timedelta(days=30)


def purge_date(user):
    """When a pending account will be erased, or None if it is not pending."""
    if user.deletion_scheduled_at is None:
        return None
    return user.deletion_scheduled_at + ACCOUNT_DELETION_GRACE


def can_self_delete(user) -> bool:
    """Team accounts (admin, Studio authors) are removed by an admin instead."""
    return not (user.is_staff or user.is_superuser or user.can_author)


def schedule_deletion(user, now=None):
    """Switch the account off and start its grace period. Returns the purge date."""
    now = now or timezone.now()
    user.deletion_scheduled_at = now
    user.is_active = False
    user.save(update_fields=["deletion_scheduled_at", "is_active"])

    # Links still sitting in an inbox must not act on a closed account.
    EmailVerificationToken.objects.filter(user=user).delete()
    EmailChangeRequest.objects.filter(user=user).delete()
    PasswordResetToken.objects.filter(user=user, used_at__isnull=True).delete()

    erase_on = purge_date(user)
    _send_deletion_scheduled_email(user, erase_on)
    _mark_crm_contact(user, erase_on)
    logger.info("Account deletion scheduled for user id=%s (erase after %s)", user.pk, erase_on)
    return erase_on


def restore_if_pending(user) -> bool:
    """Undo a pending deletion on sign-in. Returns True if the account was restored."""
    if user.deletion_scheduled_at is None:
        return False
    # An archived account stays as it is: sign-in refuses it right after.
    if getattr(user, "archived_at", None) is not None:
        return False
    user.deletion_scheduled_at = None
    user.is_active = True
    user.save(update_fields=["deletion_scheduled_at", "is_active"])
    logger.info("Account deletion cancelled by sign-in for user id=%s", user.pk)
    if user.ghl_contact_id:
        try:
            from .services import add_ghl_contact_note

            add_ghl_contact_note(
                user.ghl_contact_id,
                "This person signed in again and cancelled the deletion of their HomeAtlas account.",
                title="HomeAtlas account restored",
            )
        except Exception:  # never block a sign-in on the CRM
            logger.exception("GHL note for restored account %s failed", user.pk)
    return True


def purge_due_accounts(now=None, dry_run: bool = False) -> dict:
    """Erase every account whose grace period has passed."""
    User = get_user_model()
    now = now or timezone.now()
    due = User.objects.filter(
        deletion_scheduled_at__isnull=False,
        deletion_scheduled_at__lte=now - ACCOUNT_DELETION_GRACE,
        # Belt and braces: team accounts cannot schedule this themselves.
        is_staff=False,
        is_superuser=False,
        # Archiving promises nothing is erased until someone chooses to.
        archived_at__isnull=True,
    ).order_by("pk")

    deleted = failed = 0
    for user in due.iterator():
        if dry_run:
            deleted += 1
            continue
        user_id = user.pk
        try:
            # The access record must outlive the account (accounts/vow.py).
            vow.log(user, "account_deleted", detail=f"Joined {user.date_joined:%Y-%m-%d}")
            user.delete()
            deleted += 1
            logger.info("Purged deleted account id=%s", user_id)
        except Exception:  # one bad row must not stop the rest
            failed += 1
            logger.exception("Could not purge deleted account id=%s", user_id)
    return {"deleted": deleted, "failed": failed, "dry_run": dry_run}


def _send_deletion_scheduled_email(user, erase_on) -> None:
    frontend_url = (getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
    local = timezone.localtime(erase_on)
    day = f"{local:%B} {local.day}, {local.year}"
    body = (
        f"Hi {user.first_name or 'there'},\n\n"
        f"Your HomeAtlas account has been closed and will be permanently deleted on {day}. "
        f"Your saved homes, saved searches and alerts will be erased then, and you will not "
        f"get any more alert emails.\n\n"
        f"Changed your mind? Sign in before {day} and your account will be restored as it was"
        + (f": {frontend_url}" if frontend_url else ".")
        + "\n\nIf you did not ask for this, sign in now and change your password."
    )
    html = render_email(
        eyebrow="Account",
        heading="Your account will be deleted",
        greeting=greeting_for(user.first_name),
        preheader=f"Sign in before {day} to keep your HomeAtlas account.",
        blocks=[
            paragraph(
                f"Your HomeAtlas account has been closed and will be permanently deleted on {day}. "
                "Your saved homes, saved searches and alerts will be erased then, and you won't "
                "get any more alert emails."
            ),
            callout(f"Changed your mind? Sign in before {day} and your account will be restored as it was."),
            button("Sign in to keep my account", frontend_url or site_url()),
            divider(),
            small("Didn't ask for this? Sign in now and change your password."),
        ],
    )
    try:
        send_mail(
            "Your HomeAtlas account will be deleted",
            body,
            getattr(settings, "DEFAULT_FROM_EMAIL", "info@homeatlas.ca"),
            [user.email],
            fail_silently=False,
            html_message=html,
        )
    except Exception:  # the deletion stands even if the email does not go out
        logger.exception("Deletion email for user id=%s failed", user.pk)


def _mark_crm_contact(user, erase_on) -> None:
    """Tell the realtors, so nobody follows up with a person who left."""
    if not user.ghl_contact_id:
        return
    try:
        from .services import add_ghl_contact_note, add_ghl_tags

        add_ghl_tags(user.ghl_contact_id, ["account-deleted"])
        add_ghl_contact_note(
            user.ghl_contact_id,
            f"This person deleted their HomeAtlas account. It will be erased on "
            f"{erase_on:%Y-%m-%d} unless they sign in again before then.",
            title="HomeAtlas account deleted",
        )
    except Exception:
        logger.exception("GHL update for deleted account %s failed", user.pk)
