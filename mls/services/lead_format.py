"""One layout for every lead written to the CRM.

The heading (which form it came from) is the note's title, so the body never
repeats it: contact details, then what the person asked, then context.
"""
from __future__ import annotations

import re

# Openers some forms put on the message; the heading already says this.
_PREFACES = {
    "homepage buyer enquiry",
    "comparative market analysis request",
    "rental market analysis request",
}
_TAG_LINE = re.compile(r"^\s*\[[^\]\n]{1,80}\]\s*(?:\n|$)")
_LISTING_TAG = re.compile(r"\s*\[Listing: [^\]\n]*\]\s*$")


def clean_message(message: str | None) -> str:
    """The visitor's words, without the form's own heading or listing tag."""
    text = _LISTING_TAG.sub("", (message or "").strip())
    text = _TAG_LINE.sub("", text, count=1).strip()
    first, _, rest = text.partition("\n")
    if first.strip().rstrip(".").lower() in _PREFACES and rest.strip():
        text = rest.strip()
    return text


def format_lead_note(*, name="", email="", phone="", message="", details=()) -> str:
    """Contact, request and details blocks; empty lines and blocks are left out."""
    contact = [
        f"{label}: {str(value).strip()}"
        for label, value in (("Name", name), ("Email", email), ("Phone", phone))
        if str(value or "").strip()
    ]
    blocks = [
        ("CONTACT", "\n".join(contact)),
        ("REQUEST", (message or "").strip()),
        ("DETAILS", "\n".join(line for line in details if line)),
    ]
    return "\n\n".join(f"{title}\n{body}" for title, body in blocks if body)
