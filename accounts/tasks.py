"""
Email sending for account verification.

Called directly (synchronously) from views — no Celery/Redis needed,
same pattern as the Twilio OTP flow.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import EmailMultiAlternatives

from backend.email_layout import button, callout, divider, greeting_for, paragraph, render_email, small

logger = logging.getLogger(__name__)
User = get_user_model()


# TRREB / PropTx VOW rules: the email itself confirms what was agreed to.
TERMS_CONFIRMATION = (
    "When you signed up you agreed to the HomeAtlas Terms of Use (homeatlas.ca/terms) and Privacy Policy. "
    "You confirmed that you have a real interest in buying, selling or renting property, and that you will use "
    "MLS\u00ae listing and sold information only for your own personal, non-commercial use."
)


def send_terms_confirmation(user_id: int) -> None:
    """Email a person a record of the Terms of Use they have just accepted."""
    from django.core.mail import send_mail

    user = User.objects.filter(pk=user_id).first()
    if user is None:
        return
    text = TERMS_CONFIRMATION.replace("When you signed up you", "You")
    later = "You will be asked to confirm your interest again every 90 days."
    try:
        send_mail(
            "You agreed to the HomeAtlas Terms of Use",
            f"Hi {user.first_name or 'there'},\n\n{text}\n\n{later}",
            getattr(settings, "DEFAULT_FROM_EMAIL", "info@homeatlas.ca"),
            [user.email],
            html_message=render_email(
                eyebrow="Account",
                heading="Terms of Use accepted",
                greeting=greeting_for(user.first_name),
                preheader="A record of what you agreed to on HomeAtlas.",
                blocks=[paragraph(text), paragraph(later), divider(), small("Not you? Reply to this email.")],
            ),
        )
    except Exception:
        logger.exception("terms confirmation email failed for user %s", user_id)


def _send_now(user_id: int, token: str, to_email: str | None = None) -> dict:
    """
    Render the HTML template and fire the SendGrid API call.
    Returns {"sent": True} on success, {"sent": False, "reason": ...} on failure.

    ``to_email`` sends the link to an address other than the account's own:
    a requested email change is confirmed at the NEW address.
    """
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        logger.error("send_verification_email: user %s not found", user_id)
        return {"sent": False, "reason": "user_not_found"}

    frontend_url = (
        getattr(settings, "FRONTEND_URL", "https://app.ravan.ai") or "https://app.ravan.ai"
    ).rstrip("/")
    verification_url = f"{frontend_url}/verify-email?token={token}"

    recipient = to_email or user.email
    if to_email:
        html_body = render_email(
            eyebrow="Account",
            heading="Confirm your new email",
            greeting=greeting_for(user.first_name),
            preheader="Confirm this address to use it for your HomeAtlas account.",
            blocks=[
                paragraph(
                    "You asked to change the email on your HomeAtlas account to this address. "
                    "Confirm it below; until then your current email stays in use."
                ),
                button("Confirm email", verification_url, fallback=True),
                callout("This link expires in 24 hours."),
                divider(),
                small("Didn't ask for this? Ignore this email and nothing will change."),
            ],
        )
    else:
        html_body = render_email(
            eyebrow="Welcome to HomeAtlas",
            heading="Verify your email address",
            greeting=greeting_for(user.first_name),
            preheader="One click to activate your HomeAtlas account.",
            blocks=[
                paragraph(
                    "Thanks for joining HomeAtlas. Verify your email to activate your account "
                    "and start saving homes, searches and alerts."
                ),
                button("Verify email", verification_url, fallback=True),
                callout("This link expires in 24 hours."),
                paragraph(TERMS_CONFIRMATION),
                divider(),
                small("Didn't create an account? You can safely ignore this email."),
            ],
        )
    if to_email:
        text_body = (
            f"Hi {user.first_name or 'there'},\n\n"
            f"You asked to change the email on your account to this address. "
            f"Confirm it by visiting the link below; until then your current "
            f"email stays in use. The link expires in 24 hours.\n\n"
            f"{verification_url}\n\n"
            f"If you did not ask for this, ignore this email and nothing will change."
        )
    else:
        text_body = (
            f"Hi {user.first_name or 'there'},\n\n"
            f"Please verify your email address by visiting the link below.\n"
            f"The link expires in 24 hours.\n\n"
            f"{verification_url}\n\n"
            f"{TERMS_CONFIRMATION}\n\n"
            f"If you did not create an account, you can safely ignore this email."
        )

    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "info@homeatlas.ca")
    subject = (
        "Confirm your new HomeAtlas email address" if to_email
        else "Verify your HomeAtlas email address"
    )

    try:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=from_email,
            to=[recipient],
        )
        msg.attach_alternative(html_body, "text/html")
        msg.send(fail_silently=False)
        logger.info("Verification email sent to %s (user_id=%s)", recipient, user_id)
        return {"sent": True}
    except Exception as exc:
        logger.error(
            "send_verification_email failed for user %s (%s): %s",
            user_id, user.email, exc,
        )
        return {"sent": False, "reason": str(exc)}


def _send_password_reset_now(
    user_id: int,
    token: str,
    invite: bool = False,
    invited_by: str = "",
    role_name: str = "",
) -> dict:
    """
    Send the password-reset link. Mirrors `_send_now`: rendered inline and
    called synchronously from the view, no Celery involved.

    ``invite=True`` sends the same link as a Studio team invitation (see
    access.services.invite_staff): the new member uses it to choose their
    first password. Invitation links last 72 hours.
    """
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        logger.error("send_password_reset: user %s not found", user_id)
        return {"sent": False, "reason": "user_not_found"}

    frontend_url = (
        getattr(settings, "FRONTEND_URL", "https://app.ravan.ai") or "https://app.ravan.ai"
    ).rstrip("/")
    reset_url = f"{frontend_url}/reset-password?token={token}"

    if invite:
        return _send_team_invite(user, reset_url, invited_by=invited_by, role_name=role_name)

    text_body = (
        f"Hi {user.first_name or 'there'},\n\n"
        f"We received a request to reset your password. Use the link below to "
        f"choose a new one. It expires in 1 hour and can only be used once.\n\n"
        f"{reset_url}\n\n"
        f"If you did not request this, you can safely ignore this email — your "
        f"password will not change."
    )

    html_body = render_email(
        eyebrow="Account security",
        heading="Reset your password",
        greeting=greeting_for(user.first_name),
        preheader="Choose a new password for your HomeAtlas account. This link expires in 1 hour.",
        blocks=[
            paragraph(
                "We received a request to reset the password for your HomeAtlas account. "
                "Click the button below to choose a new one."
            ),
            button("Reset password", reset_url, fallback=True),
            callout("This link expires in 1 hour and can only be used once."),
            divider(),
            small(
                "Didn't ask to reset your password? You can safely ignore this email. "
                "Your password won't change unless you use the link above."
            ),
        ],
    )

    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "info@homeatlas.ca")

    try:
        msg = EmailMultiAlternatives(
            subject="Reset your HomeAtlas password",
            body=text_body,
            from_email=from_email,
            to=[user.email],
        )
        msg.attach_alternative(html_body, "text/html")
        msg.send(fail_silently=False)
        logger.info("Password reset email sent to %s (user_id=%s)", user.email, user_id)
        return {"sent": True}
    except Exception as exc:
        logger.error("send_password_reset failed for user %s: %s", user_id, exc)
        return {"sent": False, "reason": str(exc)}


def _send_team_invite(user, reset_url: str, invited_by: str = "", role_name: str = "") -> dict:
    """The invitation flavour of the password-reset email."""
    who = invited_by or "The HomeAtlas team"
    as_role = f" as {role_name}" if role_name else ""
    intro = (
        f"{who} added you to the HomeAtlas Studio team{as_role}. "
        "Choose a password to sign in."
    )
    text_body = (
        f"Hi {user.first_name or 'there'},\n\n"
        f"{intro} Use the link below. It expires in 72 hours and can only be "
        f"used once.\n\n"
        f"{reset_url}\n\n"
        f"Sign in with this email address: {user.email}\n\n"
        f"If you weren't expecting this, you can ignore this email."
    )
    html_body = render_email(
        eyebrow="HomeAtlas Studio",
        heading="You're invited to the Studio",
        greeting=greeting_for(user.first_name),
        preheader="Choose a password to join the HomeAtlas Studio team.",
        blocks=[
            paragraph(intro),
            button("Choose a password", reset_url, fallback=True),
            callout("This link expires in 72 hours and can only be used once."),
            paragraph(f"Sign in with this email address: {user.email}"),
            divider(),
            small("Weren't expecting this? You can safely ignore this email."),
        ],
    )
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "info@homeatlas.ca")
    try:
        msg = EmailMultiAlternatives(
            subject="You're invited to HomeAtlas Studio",
            body=text_body,
            from_email=from_email,
            to=[user.email],
        )
        msg.attach_alternative(html_body, "text/html")
        msg.send(fail_silently=False)
        logger.info("Studio invitation sent to %s (user_id=%s)", user.email, user.pk)
        return {"sent": True}
    except Exception as exc:
        logger.error("Studio invitation failed for user %s: %s", user.pk, exc)
        return {"sent": False, "reason": str(exc)}


try:
    from celery import shared_task
except ImportError:  # pragma: no cover - celery is in requirements
    shared_task = None

if shared_task is not None:

    @shared_task
    def purge_deleted_accounts() -> dict:
        """Daily: erase accounts whose 30-day deletion grace period has passed."""
        from .deletion import purge_due_accounts
        from .vow import purge_old_logs

        return {**purge_due_accounts(), "access_logs_removed": purge_old_logs()}
