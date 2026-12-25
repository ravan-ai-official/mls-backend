"""Time-based one-time passwords (RFC 6238 TOTP over RFC 4226 HOTP).

Authenticator apps (Google Authenticator, 1Password, Authy...) use the
defaults here: SHA1, 6 digits, a 30-second step. Only the standard library is
used.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote, urlencode

STEP_SECONDS = 30
DIGITS = 6
# Codes from one step either side of now are accepted (clock drift).
WINDOW = 1
ISSUER = "HomeAtlas Studio"


def generate_secret() -> str:
    """20 random bytes (160 bits, as RFC 4226 recommends) in base32."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def decode_secret(secret: str) -> bytes:
    """Bytes of a base32 secret (case, spaces and padding forgiven)."""
    cleaned = "".join(str(secret).split()).upper().rstrip("=")
    cleaned += "=" * (-len(cleaned) % 8)
    return base64.b32decode(cleaned)


def hotp(key: bytes, counter: int, digits: int = DIGITS, digest=hashlib.sha1) -> str:
    """RFC 4226 HOTP value of ``counter``, zero-padded to ``digits``."""
    mac = hmac.new(key, struct.pack(">Q", int(counter)), digest).digest()
    offset = mac[-1] & 0x0F
    binary = struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(binary % (10 ** digits)).zfill(digits)


def _now() -> float:
    """The current Unix time (a seam for tests)."""
    return time.time()


def time_step(at: float | None = None, step: int = STEP_SECONDS) -> int:
    """The RFC 6238 time counter T for Unix time ``at`` (default now), T0 = 0."""
    if at is None:
        at = _now()
    return int(at) // step


def totp(key: bytes, at: float | None = None, *, digits: int = DIGITS, step: int = STEP_SECONDS,
         digest=hashlib.sha1) -> str:
    """The TOTP code for raw key bytes at Unix time ``at`` (default now)."""
    return hotp(key, time_step(at, step), digits=digits, digest=digest)


def code_at(secret: str, at: float | None = None) -> str:
    """The 6-digit code an authenticator app shows for ``secret`` at ``at``."""
    return totp(decode_secret(secret), at)


def normalize_code(code) -> str:
    """Digits only: "123 456" and "123-456" are read as "123456"."""
    return "".join(ch for ch in str(code or "") if ch.isdigit())


def match_step(secret: str, code, at: float | None = None, window: int = WINDOW) -> int | None:
    """The time step whose code equals ``code`` within the window, else None.

    Ignores replay; ``verify`` adds that.
    """
    code = normalize_code(code)
    if len(code) != DIGITS:
        return None
    try:
        key = decode_secret(secret)
    except (ValueError, TypeError):
        return None
    now_step = time_step(at)
    found = None
    # Compare every candidate so timing does not reveal which step matched.
    for offset in range(-window, window + 1):
        candidate = now_step + offset
        if candidate < 0:
            continue
        if hmac.compare_digest(hotp(key, candidate), code):
            found = candidate if found is None else max(found, candidate)
    return found


def verify(secret: str, code, last_used_step: int = 0, at: float | None = None) -> int | None:
    """The accepted time step, or None.

    A code is accepted within one step of now, and only if its step is later
    than ``last_used_step``, so a code can't be used twice. Store the returned
    step as the new ``last_used_step``.
    """
    step = match_step(secret, code, at)
    if step is None or step <= int(last_used_step or 0):
        return None
    return step


def otpauth_uri(secret: str, email: str, issuer: str = ISSUER) -> str:
    """The otpauth:// URI an authenticator app reads from the QR code."""
    label = quote(f"{issuer}:{email}", safe="@:")
    params = urlencode(
        {
            "secret": secret,
            "issuer": issuer,
            "algorithm": "SHA1",
            "digits": DIGITS,
            "period": STEP_SECONDS,
        },
        quote_via=quote,
    )
    return f"otpauth://totp/{label}?{params}"


def qr_svg(data: str) -> str:
    """A standalone SVG QR code of ``data`` (needs ``segno``)."""
    import io

    import segno

    buffer = io.BytesIO()
    segno.make(data, error="m", micro=False).save(
        buffer,
        kind="svg",
        xmldecl=False,
        svgns=True,
        nl=False,
        scale=5,
        border=2,
        dark="#111827",
        light="#ffffff",
        svgclass=None,
        lineclass=None,
        title="Scan with your authenticator app",
    )
    return buffer.getvalue().decode("utf-8")
