"""The tamper-evident audit log: record(), diff(), redact() and verify_chain().

Every row stores the hash of the row before it, so changing or removing a
row breaks the chain from that point on. ``verify_chain()`` recomputes it.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import math
from datetime import datetime, timezone as dt_timezone

from django.db import connection, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

# pg_advisory_xact_lock key that serialises audit writes on Postgres.
AUDIT_LOCK_KEY = 727274

# Fields that make up an entry's hash, in no particular order (sort_keys).
HASHED_FIELDS = (
    "created_at",
    "actor_id",
    "actor_email",
    "actor_role",
    "action",
    "module",
    "target_type",
    "target_id",
    "target_repr",
    "changes",
    "metadata",
    "ip",
    "user_agent",
    "outcome",
    "prev_hash",
)

_MAX_LENGTHS = {
    "actor_email": 254,
    "actor_role": 40,
    "action": 64,
    "module": 32,
    "target_type": 64,
    "target_id": 64,
    "target_repr": 255,
    "user_agent": 255,
    "outcome": 16,
}

REDACTED = "[redacted]"
_SENSITIVE_KEY_PARTS = ("password", "token", "secret", "code", "otp", "key")
_MAX_STRING = 500
_MAX_LIST = 50
_MAX_DEPTH = 4


# --------------------------------------------------------------------------
# JSON helpers
# --------------------------------------------------------------------------

def _json_safe(value, _depth: int = 0):
    """Turn a value into plain JSON that survives a Postgres jsonb round trip.

    Hashes are computed on exactly what is stored, so anything jsonb would
    rewrite (NUL characters, NaN, huge floats) is turned into a string first.
    """
    if _depth > 20:
        return str(value)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or abs(value) >= 1e15:
            return str(value)
        return value
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {str(k).replace("\x00", ""): _json_safe(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        if isinstance(value, (set, frozenset)):
            try:
                items = sorted(items)
            except TypeError:
                pass
        return [_json_safe(v, _depth + 1) for v in items]
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value).replace("\x00", "")


def canonical_json(data) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)


def _iso(value) -> str:
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            value = timezone.make_aware(value, dt_timezone.utc)
        return value.astimezone(dt_timezone.utc).isoformat(timespec="microseconds")
    return str(value or "")


def compute_hash(fields: dict) -> str:
    """sha256 of the canonical JSON of an entry's hashed fields."""
    payload = {name: fields.get(name) for name in HASHED_FIELDS}
    payload["created_at"] = _iso(payload["created_at"])
    for name in ("changes", "metadata"):
        if payload[name] is None:
            payload[name] = {}
    for name in ("actor_email", "actor_role", "module", "target_type", "target_id",
                 "target_repr", "user_agent", "prev_hash"):
        if payload[name] is None:
            payload[name] = ""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def entry_fields(entry) -> dict:
    return {name: getattr(entry, name) for name in HASHED_FIELDS}


# --------------------------------------------------------------------------
# diff / redact
# --------------------------------------------------------------------------

def diff(before: dict | None, after: dict | None) -> dict:
    """``{field: {"from": a, "to": b}}`` for every key whose value changed."""
    before = before or {}
    after = after or {}
    out = {}
    for key in list(before.keys()) + [k for k in after.keys() if k not in before]:
        a = _json_safe(before.get(key))
        b = _json_safe(after.get(key))
        if a != b:
            out[str(key)] = {"from": a, "to": b}
    return out


def _is_sensitive_key(key) -> bool:
    lowered = str(key).lower()
    return any(part in lowered for part in _SENSITIVE_KEY_PARTS)


def redact(data, _depth: int = 0):
    """Hide secrets in request data before it is stored.

    Any key containing password, token, secret, code, otp or key
    (case-insensitive) has its value replaced with "[redacted]". Strings are
    cut to 500 characters and lists to 50 items; nesting deeper than four
    levels is dropped.
    """
    if isinstance(data, dict):
        if _depth >= _MAX_DEPTH:
            return "[nested]"
        return {
            str(k): (REDACTED if _is_sensitive_key(k) else redact(v, _depth + 1))
            for k, v in data.items()
        }
    if isinstance(data, (list, tuple)):
        if _depth >= _MAX_DEPTH:
            return "[nested]"
        return [redact(v, _depth + 1) for v in list(data)[:_MAX_LIST]]
    if isinstance(data, str):
        return data if len(data) <= _MAX_STRING else data[:_MAX_STRING] + "…"
    if isinstance(data, bytes):
        return f"[{len(data)} bytes]"
    return data


# --------------------------------------------------------------------------
# Request helpers
# --------------------------------------------------------------------------

def raw_request(request):
    """The Django HttpRequest behind a DRF Request (or the request itself)."""
    return getattr(request, "_request", request)


def client_ip(request) -> str | None:
    if request is None:
        return None
    meta = getattr(request, "META", {}) or {}
    candidates = []
    forwarded = meta.get("HTTP_X_FORWARDED_FOR") or ""
    if forwarded:
        candidates.append(forwarded.split(",")[0].strip())
    candidates.append((meta.get("REMOTE_ADDR") or "").strip())
    for value in candidates:
        if not value:
            continue
        try:
            addr = ipaddress.ip_address(value)
        except ValueError:
            continue
        if addr.version == 6 and addr.ipv4_mapped is not None:
            return f"::ffff:{addr.ipv4_mapped}"
        return str(addr)
    return None


def user_agent(request) -> str:
    if request is None:
        return ""
    meta = getattr(request, "META", {}) or {}
    return str(meta.get("HTTP_USER_AGENT") or "")[:255]


def _request_user(request):
    """request.user without letting authentication errors escape."""
    try:
        user = getattr(request, "user", None)
    except Exception:  # an authenticator raised: treat as anonymous
        return None
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    return user


def _mark_recorded(request, entry) -> None:
    for target in {id(request): request, id(raw_request(request)): raw_request(request)}.values():
        try:
            target._audit_recorded = True
            ids = getattr(target, "_audit_ids", None)
            if ids is None:
                ids = []
                target._audit_ids = ids
            ids.append(entry.pk)
            if entry.action == "access.denied":
                target._audit_denied = True
        except Exception:  # pragma: no cover - exotic request objects
            pass


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------

def _truncate(value, length: int) -> str:
    return ("" if value is None else str(value)).replace("\x00", "")[:length]


def _append(fields: dict):
    """Insert one entry, chained to the latest row, under the audit lock."""
    from .models import AuditLogEntry

    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [AUDIT_LOCK_KEY])
        prev = AuditLogEntry.objects.order_by("-id").values_list("hash", flat=True).first() or ""
        fields = dict(fields, prev_hash=prev, created_at=timezone.now())
        fields["hash"] = compute_hash(fields)
        entry = AuditLogEntry(**fields)
        entry.save()
    return entry


def record(
    request=None,
    *,
    action,
    module="",
    target=None,
    target_type="",
    target_id="",
    target_repr="",
    changes=None,
    metadata=None,
    actor=None,
    outcome="success",
):
    """Append an audit entry. Never raises: on failure it logs and returns None.

    ``actor`` defaults to ``request.user``. Passing ``target`` (a model
    instance) fills target_type / target_id / target_repr from it.
    """
    try:
        from .permissions import role_of

        if actor is None and request is not None:
            actor = _request_user(request)
        if actor is not None and not getattr(actor, "is_authenticated", False):
            actor = None

        actor_role = ""
        if actor is not None:
            try:
                role = role_of(actor)
                actor_role = role.key if role is not None else ""
            except Exception:
                actor_role = ""

        if target is not None:
            target_type = target._meta.label_lower
            target_id = "" if target.pk is None else str(target.pk)
            try:
                target_repr = str(target)
            except Exception:
                target_repr = f"{target_type} #{target_id}"

        if outcome not in ("success", "denied", "failed"):
            outcome = "failed"

        fields = {
            "actor_id": getattr(actor, "pk", None) if actor is not None else None,
            "actor_email": _truncate(getattr(actor, "email", "") if actor is not None else "", 254),
            "actor_role": _truncate(actor_role, 40),
            "action": _truncate(action, 64),
            "module": _truncate(module, 32),
            "target_type": _truncate(target_type, 64),
            "target_id": _truncate(target_id, 64),
            "target_repr": _truncate(target_repr, 255),
            "changes": _json_safe(changes or {}),
            "metadata": _json_safe(metadata or {}),
            "ip": client_ip(raw_request(request)) if request is not None else None,
            "user_agent": _truncate(user_agent(raw_request(request)) if request is not None else "", 255),
            "outcome": outcome,
        }
        entry = _append(fields)
        if request is not None:
            _mark_recorded(request, entry)
        return entry
    except Exception:
        logger.exception("Audit record failed (action=%s)", action)
        return None


def recorded_entries_exist(request) -> bool:
    """True if an entry recorded during this request is still in the database.

    An entry written inside a transaction that later rolled back is gone, and
    the request then counts as unrecorded again.
    """
    from .models import AuditLogEntry

    ids = [i for i in (getattr(request, "_audit_ids", None) or []) if i is not None]
    if not ids:
        return False
    try:
        return AuditLogEntry.objects.filter(pk__in=ids).exists()
    except Exception:
        return True


# --------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------

def verify_entries(entries, expected_prev: str = "") -> dict:
    """Check a sequence of entries (oldest first) chains correctly.

    Works on model instances or plain dicts, so the logic is testable in
    memory. ``expected_prev`` is the hash the first entry should point at.
    """
    checked = 0
    prev = expected_prev
    for entry in entries:
        fields = entry if isinstance(entry, dict) else entry_fields(entry)
        stored_hash = entry["hash"] if isinstance(entry, dict) else entry.hash
        entry_id = entry.get("id") if isinstance(entry, dict) else entry.pk
        checked += 1
        if fields.get("prev_hash", "") != prev or compute_hash(fields) != stored_hash:
            return {"ok": False, "checked": checked, "first_broken_id": entry_id}
        prev = stored_hash
    return {"ok": True, "checked": checked, "first_broken_id": None}


def verify_chain(limit=None) -> dict:
    """Recompute the hash chain. ``limit`` checks only the newest N entries.

    Returns ``{"ok": bool, "checked": int, "first_broken_id": int | None}``.
    """
    from .models import AuditLogEntry

    qs = AuditLogEntry.objects.all()
    expected_prev = ""
    if limit is not None:
        limit = max(int(limit), 0)
        if limit == 0:
            return {"ok": True, "checked": 0, "first_broken_id": None}
        ids = list(qs.order_by("-id").values_list("id", flat=True)[:limit])
        if not ids:
            return {"ok": True, "checked": 0, "first_broken_id": None}
        start = min(ids)
        expected_prev = (
            qs.filter(id__lt=start).order_by("-id").values_list("hash", flat=True).first() or ""
        )
        qs = qs.filter(id__gte=start)
    return verify_entries(qs.order_by("id").iterator(chunk_size=2000), expected_prev)
