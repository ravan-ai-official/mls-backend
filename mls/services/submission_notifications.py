"""
Listing submission emails (scope #2d): the submitter hears each review
decision, gets a "we received it" note when they submit, and is told where a
withdrawal stands; the team inbox (REALTOR_INBOX_EMAIL) hears about new
submissions and withdrawal requests. Every send is best-effort: it logs and
returns False rather than raise.

An archived account (accounts.archive) gets no seller-facing email: the
submitter's account, or an account owning the contact email, being archived
skips the send (logged). Team emails still go out.
"""
import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.db.models import Q

from backend.email_layout import button, details, greeting_for, money, paragraph, quote, render_email, small

from mls.models import ListingSubmission

logger = logging.getLogger(__name__)

Status = ListingSubmission.Status


def seller_is_archived(submission: ListingSubmission, recipient: str = "") -> bool:
    """True when the submitter's account, or an account with ``recipient`` as its email, is archived."""
    match = Q()
    if submission.submitted_by_id:
        match |= Q(pk=submission.submitted_by_id)
    recipient = (recipient or "").strip()
    if recipient:
        match |= Q(email__iexact=recipient)
    if not match:
        return False
    try:
        return get_user_model().objects.filter(match, archived_at__isnull=False).exists()
    except Exception:  # noqa: BLE001 — never block a send on this lookup
        logger.exception("Archived-seller check failed for submission %s", submission.pk)
        return False


def _skip_archived_seller(submission: ListingSubmission, recipient: str, what: str) -> bool:
    """Log and return True when a seller-facing ``what`` email must not go to an archived account."""
    if not seller_is_archived(submission, recipient):
        return False
    logger.info("%s email skipped for submission %s: the seller's account is archived", what, submission.pk)
    return True

# Subject line and opening sentence per decision. Statuses missing here
# (draft, submitted) are the submitter's own actions: no email. Withdrawn is
# staff acting on the owner's withdrawal request.
DECISION_COPY = {
    Status.UNDER_REVIEW: (
        "We're reviewing your listing",
        "Our team has started reviewing your listing. We'll email you again once we've decided.",
    ),
    Status.NEEDS_CHANGES: (
        "Your listing needs a few changes",
        "Our team reviewed your listing and needs a few changes before it can be published.",
    ),
    Status.APPROVED: (
        "Your listing is live",
        "Good news: your listing has been approved and is now published on our site.",
    ),
    Status.REJECTED: (
        "An update on your listing",
        "Thank you for your submission. After review, we're unable to publish this listing.",
    ),
    Status.WITHDRAWN: (
        "Your listing has been deactivated",
        "As you requested, we've deactivated your listing. It is no longer shown on our site.",
    ),
}


def _public_url(submission: ListingSubmission) -> str:
    base = str(getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
    if not base:
        return ""
    if submission.status == Status.APPROVED:
        if submission.purpose == ListingSubmission.Purpose.ASSIGNMENT:
            return f"{base}/property/assignment-{submission.pk}"
        return ""
    # Anything the owner has to act on is edited from their account.
    return f"{base}/watched?tab=listings"


def build_decision_email(submission: ListingSubmission) -> tuple[str, str] | None:
    """(subject, body) for the submission's current status, or None when no email applies."""
    copy = DECISION_COPY.get(submission.status)
    if not copy:
        return None
    subject, opening = copy
    title = submission.project_name or submission.address_line_1
    lines = [
        f"Hi {submission.contact_name or 'there'},",
        "",
        opening,
        "",
        f"Listing: {title}, {submission.city}",
    ]
    note = (submission.review_note or "").strip()
    if note:
        lines += ["", "Note from our team:", note]
    url = _public_url(submission)
    if url:
        lines += ["", f"View it here: {url}"]
    lines += ["", "If you have questions, just reply to this email."]
    return f"{subject}: {title}", "\n".join(lines)


# Button wording per decision, when there is a page to open.
DECISION_BUTTON = {
    Status.APPROVED: "View your listing",
    Status.NEEDS_CHANGES: "Make the changes",
}


def build_decision_email_html(submission: ListingSubmission) -> str | None:
    """The decision email in the shared HomeAtlas layout (same content as the text)."""
    copy = DECISION_COPY.get(submission.status)
    if not copy:
        return None
    subject, opening = copy
    title = submission.project_name or submission.address_line_1
    url = _public_url(submission)
    note = (submission.review_note or "").strip()
    return render_email(
        eyebrow="Your listing",
        heading=subject,
        greeting=greeting_for(submission.contact_name),
        preheader=opening,
        blocks=[
            paragraph(opening),
            details([("Listing", f"{title}, {submission.city}")]),
            quote(note, "Note from our team") if note else None,
            button(DECISION_BUTTON.get(submission.status, "Open my listings"), url) if url else None,
            small("Questions? Just reply to this email."),
        ],
    )


def send_submission_decision_email(submission: ListingSubmission) -> bool:
    """Best-effort email to the submitter. Never raises; returns whether it sent."""
    message = build_decision_email(submission)
    recipient = (submission.contact_email or "").strip()
    if not message or not recipient:
        return False
    if _skip_archived_seller(submission, recipient, "Decision"):
        return False
    subject, body = message
    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[recipient],
            fail_silently=False,
            html_message=build_decision_email_html(submission),
        )
        return True
    except Exception:
        logger.exception("send_submission_decision_email failed for submission %s", submission.pk)
        return False


def build_withdrawal_request_email(submission: ListingSubmission) -> tuple[str, str]:
    """(subject, body) telling the team an owner asked to withdraw a listing."""
    title = submission.project_name or submission.address_line_1
    base = str(getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
    lines = [
        f"{submission.contact_name or 'An owner'} asked us to withdraw their listing.",
        "",
        f"Listing: {title}, {submission.city}",
        f"Type: {submission.get_purpose_display()} · Status: {submission.get_status_display()}",
        f"Submission ID: {submission.pk}",
        f"Contact: {submission.contact_email} · {submission.contact_phone}",
    ]
    reason = (submission.withdrawal_reason or "").strip()
    if reason:
        lines += ["", "Their reason:", reason]
    lines += ["", _withdrawal_team_next_step(submission)]
    if base:
        lines += ["", f"Open it in the Studio: {base}/studio/assignments/{submission.pk}"]
    return f"Withdrawal request: {title}", "\n".join(lines)


def _withdrawal_team_next_step(submission: ListingSubmission) -> str:
    if submission.status == Status.ARCHIVED and submission.archived_for_withdrawal:
        before = submission.status_before_archive
        label = Status(before).label.lower() if before in Status.values else "its previous status"
        return (
            "It has been archived and is off the public site already. Review it in the Studio's "
            f"Withdrawals queue: confirm the withdrawal, or restore it (it was {label})."
        )
    return (
        "Nothing has changed yet: the listing stays as it is until you act. Deactivate it "
        "(Withdraw in the Studio), or contact the owner if there are concerns."
    )


def build_withdrawal_request_email_html(submission: ListingSubmission) -> str:
    """The team notice in the shared HomeAtlas layout (same content as the text)."""
    title = submission.project_name or submission.address_line_1
    base = str(getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
    reason = (submission.withdrawal_reason or "").strip()
    return render_email(
        eyebrow="Team notice",
        heading="Withdrawal request",
        preheader=f"{submission.contact_name or 'An owner'} asked us to withdraw {title}.",
        blocks=[
            paragraph(f"{submission.contact_name or 'An owner'} asked us to withdraw their listing."),
            details([
                ("Listing", f"{title}, {submission.city}"),
                ("Type", submission.get_purpose_display()),
                ("Status", submission.get_status_display()),
                ("Submission ID", str(submission.pk)),
                ("Email", submission.contact_email, f"mailto:{submission.contact_email}" if submission.contact_email else ""),
                ("Phone", submission.contact_phone),
            ]),
            quote(reason, "Their reason") if reason else None,
            paragraph(_withdrawal_team_next_step(submission)),
            button("Open in the Studio", f"{base}/studio/assignments/{submission.pk}") if base else None,
        ],
    )


def notify_withdrawal_request(submission: ListingSubmission, *, user=None) -> bool:
    """Best-effort: email the team inbox and note it in the CRM. Never raises."""
    sent = False
    to = (getattr(settings, "REALTOR_INBOX_EMAIL", "") or "").strip()
    if to:
        subject, body = build_withdrawal_request_email(submission)
        try:
            send_mail(
                subject=subject,
                message=body,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[to],
                fail_silently=False,
                html_message=build_withdrawal_request_email_html(submission),
            )
            sent = True
        except Exception:
            logger.exception("notify_withdrawal_request email failed for submission %s", submission.pk)
    else:
        logger.info("Withdrawal request email skipped: REALTOR_INBOX_EMAIL not set")
    if submission.purpose == ListingSubmission.Purpose.ASSIGNMENT:
        try:
            from mls.services.lead_ghl import push_lead_to_ghl

            parts = (submission.contact_name or "").split(" ", 1)
            push_lead_to_ghl(
                email=submission.contact_email,
                first_name=parts[0] if parts else "",
                last_name=parts[1] if len(parts) > 1 else "",
                phone=submission.contact_phone,
                source="assignment-withdrawal-request",
                tags=["assignment-withdrawal-request"],
                note=build_withdrawal_request_email(submission)[1],
                user=user,
            )
        except Exception:
            logger.exception("notify_withdrawal_request CRM note failed for submission %s", submission.pk)
    return sent


# --------------------------------------------------------------------------- #
# Withdrawal: what the owner is told at each step                              #
# --------------------------------------------------------------------------- #

# kind -> (subject, heading, opening, preheader)
WITHDRAWAL_OWNER_COPY = {
    "received": (
        "We received your withdrawal request",
        "Your listing is off the site",
        "Thanks for letting us know. We've taken this listing off our site right away, so buyers "
        "no longer see it. Our team will review your request and confirm the withdrawal, or "
        "contact you if there are any questions.",
        "Your listing is no longer shown on HomeAtlas.",
    ),
    "restored": (
        "Your listing has been restored",
        "Your listing has been restored",
        "Our team reviewed your withdrawal request and put your listing back the way it was. If you "
        "still want it taken down, reply to this email or request a withdrawal again from your account.",
        "Your listing is back the way it was.",
    ),
    "dismissed": (
        "Your listing is staying up",
        "Your listing is staying up",
        "Our team reviewed your withdrawal request and your listing stays as it is. If you still "
        "want it taken down, reply to this email or request a withdrawal again from your account.",
        "Your withdrawal request was closed and your listing stays as it is.",
    ),
    "archived": (
        "Your listing has been taken off the site",
        "Your listing has been taken off the site",
        "As you requested, we've taken your listing off our site. It is no longer shown to buyers.",
        "Your listing is no longer shown on HomeAtlas.",
    ),
}


def _listing_title(submission: ListingSubmission) -> str:
    return submission.project_name or submission.address_line_1


def build_owner_withdrawal_email(submission: ListingSubmission, kind: str) -> tuple[str, str, str]:
    """(subject, text, html) telling the owner where their withdrawal stands."""
    subject, heading, opening, preheader = WITHDRAWAL_OWNER_COPY[kind]
    title = _listing_title(submission)
    base = str(getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
    mine = f"{base}/watched?tab=listings" if base else ""
    reason = (submission.withdrawal_reason or "").strip() if kind == "received" else ""

    lines = [f"Hi {submission.contact_name or 'there'},", "", opening, "", f"Listing: {title}, {submission.city}"]
    if reason:
        lines += ["", "Your reason:", reason]
    if mine:
        lines += ["", f"Your listings: {mine}"]
    lines += ["", "If you have questions, just reply to this email."]

    html = render_email(
        eyebrow="Your listing",
        heading=heading,
        greeting=greeting_for(submission.contact_name),
        preheader=preheader,
        blocks=[
            paragraph(opening),
            details([("Listing", f"{title}, {submission.city}")]),
            quote(reason, "Your reason") if reason else None,
            button("Open my listings", mine) if mine else None,
            small(
                "Changed your mind? Cancel the request from your listings before we review it, "
                "and the listing goes back the way it was."
                if kind == "received"
                else "Questions? Just reply to this email."
            ),
        ],
    )
    return f"{subject}: {title}", "\n".join(lines), html


def send_owner_withdrawal_email(submission: ListingSubmission, kind: str) -> bool:
    """Best-effort email to the owner. Never raises; returns whether it sent."""
    recipient = (submission.contact_email or "").strip()
    if not recipient:
        return False
    if _skip_archived_seller(submission, recipient, f"Owner withdrawal ({kind})"):
        return False
    subject, body, html = build_owner_withdrawal_email(submission, kind)
    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[recipient],
            fail_silently=False,
            html_message=html,
        )
        return True
    except Exception:
        logger.exception("Owner withdrawal email (%s) failed for submission %s", kind, submission.pk)
        return False


def notify_withdrawal_cancelled(submission: ListingSubmission, *, restored: bool = False) -> bool:
    """Tell the team inbox the owner took back their request, so nobody acts on it.

    ``restored``: the listing had been archived for the request and is now
    back in its previous status.
    """
    to = (getattr(settings, "REALTOR_INBOX_EMAIL", "") or "").strip()
    if not to:
        return False
    title = _listing_title(submission)
    base = str(getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
    studio = f"{base}/studio/assignments/{submission.pk}" if base else ""
    owner = submission.contact_name or "The owner"
    outcome = (
        f"No action is needed: the listing is back to {submission.get_status_display().lower()}."
        if restored
        else "No action is needed: the listing stays as it is."
    )
    body = "\n".join(
        [
            f"{owner} cancelled their withdrawal request. {outcome}",
            "",
            f"Listing: {title}, {submission.city}",
            f"Submission ID: {submission.pk}",
        ]
        + (["", f"Open it in the Studio: {studio}"] if studio else [])
    )
    html = render_email(
        eyebrow="Team notice",
        heading="Withdrawal request cancelled",
        preheader=f"{owner} cancelled their withdrawal request for {title}.",
        blocks=[
            paragraph(f"{owner} cancelled their withdrawal request. {outcome}"),
            details([("Listing", f"{title}, {submission.city}"), ("Submission ID", str(submission.pk))]),
            button("Open in the Studio", studio) if studio else None,
        ],
    )
    try:
        send_mail(
            subject=f"Withdrawal cancelled: {title}",
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[to],
            fail_silently=False,
            html_message=html,
        )
        return True
    except Exception:
        logger.exception("Withdrawal-cancelled email failed for submission %s", submission.pk)
        return False


# --------------------------------------------------------------------------- #
# New submissions: the team is told, the seller gets a receipt                #
# --------------------------------------------------------------------------- #


def _address(submission: ListingSubmission) -> str:
    parts = [submission.address_line_1, submission.address_line_2, submission.city]
    return ", ".join(part.strip() for part in parts if part and part.strip())


def _studio_url(submission: ListingSubmission) -> str:
    base = str(getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
    return f"{base}/studio/assignments/{submission.pk}" if base else ""


def build_new_submission_team_email(submission: ListingSubmission, *, resubmitted: bool = False) -> tuple[str, str, str]:
    """(subject, text, html) telling the team inbox a listing is waiting for review."""
    title = _listing_title(submission)
    who = submission.contact_name or submission.contact_email or "A seller"
    opening = (
        f"{who} made the requested changes and resubmitted their listing for review."
        if resubmitted
        else f"{who} submitted a new listing for review."
    )
    rows = [
        ("Project", submission.project_name or "—"),
        ("Address", _address(submission)),
        ("Type", submission.get_purpose_display()),
        ("Asking price", money(submission.asking_price)),
        ("Submitted by", submission.get_submitter_type_display()),
        ("Submission ID", str(submission.pk)),
        ("Email", submission.contact_email, f"mailto:{submission.contact_email}" if submission.contact_email else ""),
        ("Phone", submission.contact_phone),
    ]
    studio = _studio_url(submission)
    lines = [opening, ""] + [f"{row[0]}: {row[1]}" for row in rows]
    if studio:
        lines += ["", f"Review it in the Studio: {studio}"]
    html = render_email(
        eyebrow="Team notice",
        heading="Listing resubmitted" if resubmitted else "New listing to review",
        preheader=opening,
        blocks=[
            paragraph(opening),
            details(rows),
            button("Review in the Studio", studio) if studio else None,
        ],
    )
    prefix = "Resubmitted listing" if resubmitted else "New listing"
    return f"{prefix}: {title}", "\n".join(lines), html


def build_submission_received_email(submission: ListingSubmission, *, resubmitted: bool = False) -> tuple[str, str, str]:
    """(subject, text, html) confirming to the seller that their listing reached us."""
    title = _listing_title(submission)
    base = str(getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
    mine = f"{base}/watched?tab=listings" if base else ""
    opening = (
        "Thanks for making the changes. We received your updated listing and it's back with our team for review."
        if resubmitted
        else "Thanks for submitting your listing. We received it and it's now with our team for review."
    )
    next_steps = (
        "What happens next: our team checks the details and photos. We'll email you when it's "
        "published, or if anything needs changing first. It isn't shown on the site until it's approved."
    )
    lines = [f"Hi {submission.contact_name or 'there'},", "", opening, "", next_steps, "", f"Listing: {title}, {submission.city}"]
    if mine:
        lines += ["", f"Your listings: {mine}"]
    lines += ["", "If you have questions, just reply to this email."]
    html = render_email(
        eyebrow="Your listing",
        heading="We received your listing",
        greeting=greeting_for(submission.contact_name),
        preheader=opening,
        blocks=[
            paragraph(opening),
            details([("Listing", f"{title}, {submission.city}")]),
            paragraph(next_steps),
            button("Open my listings", mine) if mine else None,
            small("Questions? Just reply to this email."),
        ],
    )
    return f"We received your listing: {title}", "\n".join(lines), html


def _send(subject: str, body: str, html: str, to: str, what: str, submission_id) -> bool:
    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[to],
            fail_silently=False,
            html_message=html,
        )
        return True
    except Exception:
        logger.exception("%s email failed for submission %s", what, submission_id)
        return False


def notify_new_submission(submission: ListingSubmission, *, resubmitted: bool = False) -> bool:
    """Best-effort email to the team inbox (REALTOR_INBOX_EMAIL). Never raises."""
    try:
        to = (getattr(settings, "REALTOR_INBOX_EMAIL", "") or "").strip()
        if not to:
            logger.info("New-submission email skipped: REALTOR_INBOX_EMAIL not set")
            return False
        subject, body, html = build_new_submission_team_email(submission, resubmitted=resubmitted)
        return _send(subject, body, html, to, "New-submission team", submission.pk)
    except Exception:
        logger.exception("notify_new_submission failed for submission %s", submission.pk)
        return False


def send_submission_received_email(submission: ListingSubmission, *, resubmitted: bool = False) -> bool:
    """Best-effort "we received your listing" email to the seller. Never raises."""
    try:
        to = (submission.contact_email or "").strip()
        if not to:
            return False
        if _skip_archived_seller(submission, to, "Submission received"):
            return False
        subject, body, html = build_submission_received_email(submission, resubmitted=resubmitted)
        return _send(subject, body, html, to, "Submission received", submission.pk)
    except Exception:
        logger.exception("send_submission_received_email failed for submission %s", submission.pk)
        return False
