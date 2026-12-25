"""Which phone numbers may receive a verification code.

Codes go only to Canadian and US numbers. Both use country code +1, but so do
about twenty other countries in the North American Numbering Plan (Jamaica,
the Bahamas, the Dominican Republic and others), so the area code decides.
US territories (Puerto Rico, Guam, the US Virgin Islands and so on) count as
US. Toll-free and premium numbers can't receive texts, so they are refused too.
"""

from __future__ import annotations

import re

# +1 area codes that belong to other countries, not Canada or the US.
NON_CANADA_US_AREA_CODES = frozenset({
    "242",  # Bahamas
    "246",  # Barbados
    "264",  # Anguilla
    "268",  # Antigua and Barbuda
    "284",  # British Virgin Islands
    "345",  # Cayman Islands
    "441",  # Bermuda
    "473",  # Grenada
    "649",  # Turks and Caicos Islands
    "658",  # Jamaica
    "664",  # Montserrat
    "721",  # Sint Maarten
    "758",  # Saint Lucia
    "767",  # Dominica
    "784",  # Saint Vincent and the Grenadines
    "809",  # Dominican Republic
    "829",  # Dominican Republic
    "849",  # Dominican Republic
    "868",  # Trinidad and Tobago
    "869",  # Saint Kitts and Nevis
    "876",  # Jamaica
})

# Toll-free and premium-rate codes: no SMS.
NON_MOBILE_AREA_CODES = frozenset({"800", "833", "844", "855", "866", "877", "888", "900"})

ONLY_CANADA_US = "Verification codes can only be sent to Canadian or US mobile numbers."
INVALID_NUMBER = "Enter a valid mobile number including the area code."

# Area code and exchange both start 2-9; neither may be an N11 service code.
_NANP = re.compile(r"^\+1([2-9]\d{2})([2-9]\d{2})(\d{4})$")


def normalize_phone(value: str) -> str:
    """'+1 (416) 555-0123' → '+14165550123'; a bare 10-digit number gets +1."""
    raw = (value or "").strip()
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+"):
        return f"+{digits}"
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return f"+{digits}" if digits else ""


def otp_phone_error(phone: str) -> str | None:
    """Why this E.164 number can't get a code, or None when it can."""
    if not phone.startswith("+1"):
        return ONLY_CANADA_US
    match = _NANP.match(phone)
    if not match:
        return INVALID_NUMBER
    area, exchange, _ = match.groups()
    if area[1:] == "11" or exchange[1:] == "11":
        return INVALID_NUMBER
    if area in NON_CANADA_US_AREA_CODES:
        return ONLY_CANADA_US
    if area in NON_MOBILE_AREA_CODES:
        return INVALID_NUMBER
    return None


ONLY_CANADA_US_PHONE = "Only Canadian and US phone numbers are accepted."
INVALID_PHONE = "Enter a valid 10-digit phone number including the area code."


def canada_us_phone_error(value: str) -> str | None:
    """Why a phone isn't a Canadian or US number, or None when it is (or is blank).

    Every phone field on the site takes Canadian and US numbers only. Looser
    than otp_phone_error: a contact number need not take texts, so toll-free
    and other well-formed +1 numbers pass; only the Caribbean area codes and
    other country codes are refused.
    """
    raw = (value or "").strip()
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+"):
        if not digits.startswith("1"):
            return ONLY_CANADA_US_PHONE
        national = digits[1:]
    elif len(digits) == 11 and digits.startswith("1"):
        national = digits[1:]
    else:
        national = digits
    if len(national) != 10:
        return INVALID_PHONE
    if national[:3] in NON_CANADA_US_AREA_CODES:
        return ONLY_CANADA_US_PHONE
    return None
