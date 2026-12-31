"""
Email realtor when a property inquiry is submitted.
"""
import logging

from django.conf import settings
from django.core.mail import send_mail

from backend.email_layout import button, details, paragraph, quote, render_email
from django.utils import timezone

from mls.models import PropertyInquiry
from mls.services.inquiry_ghl import _lead_heading, inquiry_detail_lines
from mls.services.lead_format import clean_message

logger = logging.getLogger(__name__)


def _admin_change_url(inquiry_id: int) -> str:
    base = str(getattr(settings, "PUBLIC_BACKEND_URL", "") or "http://127.0.0.1:8000").rstrip("/")
    return f"{base}/admin/mls/propertyinquiry/{inquiry_id}/change/"


def send_inquiry_email_to_realtor(inquiry: PropertyInquiry) -> None:
    """
    Best-effort email to REALTOR_INBOX_EMAIL. Never raises.
    """
    try:
        to = getattr(settings, "REALTOR_INBOX_EMAIL", "") or ""
        if not to.strip():
            logger.info("Realtor email skipped: REALTOR_INBOX_EMAIL not set")
            return

        name = f"{inquiry.first_name} {inquiry.last_name}".strip()
        lead_heading = _lead_heading(inquiry)
        message = clean_message(inquiry.message)
        subject = f"{lead_heading} from {name or inquiry.email}"

        body_lines = [
            f"New website lead: {lead_heading}",
            "",
            f"Name: {name}",
            f"Email: {inquiry.email}",
            f"Phone: {inquiry.phone or '—'}",
            "",
            "Message:",
            message,
            "",
            *inquiry_detail_lines(inquiry),
            "",
            f"Django admin: {_admin_change_url(inquiry.pk)}",
        ]
        body = "\n".join(body_lines)
        html = render_email(
            eyebrow="New lead",
            heading=lead_heading,
            preheader=message[:120],
            blocks=[
                paragraph("A visitor sent this from the website."),
                details([
                    ("Name", name),
                    ("Email", inquiry.email, f"mailto:{inquiry.email}"),
                    ("Phone", inquiry.phone or "—", f"tel:{inquiry.phone}" if inquiry.phone else ""),
                ]),
                quote(message, "Message") if message else None,
                details(
                    [
                        (label, value, value if value.startswith("http") else "")
                        for label, value in (
                            line.split(": ", 1) for line in inquiry_detail_lines(inquiry) if ": " in line
                        )
                    ],
                    heading="Details",
                ),
                button("Open in admin", _admin_change_url(inquiry.pk)),
            ],
        )

        send_mail(
            subject=subject,
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[to.strip()],
            fail_silently=False,
            html_message=html,
        )
        inquiry.email_sent_at = timezone.now()
        inquiry.save(update_fields=["email_sent_at", "updated_at"])
    except Exception as e:
        logger.exception("send_inquiry_email_to_realtor failed")
        err = f"Email error: {e}"
        inquiry.last_error = f"{(inquiry.last_error or '').strip()}\n{err}".strip()
        try:
            inquiry.save(update_fields=["last_error", "updated_at"])
        except Exception:
            pass
