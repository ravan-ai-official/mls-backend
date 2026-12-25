"""Generic audit entries for staff writes and denials under /api/.

For POST/PUT/PATCH/DELETE by an authenticated staff account it records
``api.<method>`` unless the view already recorded a detailed entry. A 403 to
staff on any method also records ``access.denied`` unless a permission check
already did. Nothing is recorded for customers or for successful reads.

DRF sets ``request.user`` on the underlying HttpRequest when it
authenticates, so after the view runs this middleware sees the JWT user.
"""
from __future__ import annotations

import json
import logging

from django.conf import settings

from .audit import record, recorded_entries_exist, redact

logger = logging.getLogger(__name__)

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# JSON bodies up to this size are kept (redacted) in the entry's metadata.
MAX_CAPTURED_BODY = 256 * 1024


def _is_staff_user(user) -> bool:
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_staff", False):
        return True
    try:
        user.staff_access
        return True
    except Exception:
        return False


def _content_length(request) -> int:
    try:
        return int(request.META.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        return 0


def _is_json(request) -> bool:
    content_type = (request.META.get("CONTENT_TYPE") or "").lower()
    return "json" in content_type


class AuditMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        captured = self._capture_body(request)
        response = self.get_response(request)
        try:
            self._after(request, response, captured)
        except Exception:  # auditing must never break a request
            logger.exception("AuditMiddleware failed for %s %s", request.method, request.path)
        return response

    # ------------------------------------------------------------------

    def _capture_body(self, request):
        """Read a small JSON body before the view consumes the stream.

        Reading ``request.body`` caches it, so DRF parses it as usual later.
        Form and multipart bodies are not read here (file uploads stay
        streamed); their field names are taken after the view instead.
        """
        if request.method not in WRITE_METHODS or not request.path.startswith("/api/"):
            return None
        if not _is_json(request):
            return None
        length = _content_length(request)
        if length <= 0:
            return None
        limit = MAX_CAPTURED_BODY
        max_memory = getattr(settings, "DATA_UPLOAD_MAX_MEMORY_SIZE", None)
        if max_memory is not None:
            limit = min(limit, max_memory)
        if length > limit:
            return {"_body": "[too large to record]", "_bytes": length}
        try:
            return {"_raw": request.body}
        except Exception:
            return None

    def _body_metadata(self, request, captured):
        if captured is None:
            post = getattr(request, "_post", None)
            files = getattr(request, "_files", None)
            keys = []
            if post is not None:
                try:
                    keys.extend(list(post.keys()))
                except Exception:
                    pass
            file_keys = []
            if files is not None:
                try:
                    file_keys = list(files.keys())
                except Exception:
                    pass
            if keys or file_keys:
                return {"fields": sorted(set(keys))[:50], "files": sorted(set(file_keys))[:50]}
            return None
        if "_raw" not in captured:
            return captured.get("_body")
        raw = captured["_raw"]
        try:
            parsed = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        except Exception:
            return "[unparseable body]"
        return redact(parsed)

    def _after(self, request, response, captured):
        if not request.path.startswith("/api/"):
            return
        user = getattr(request, "user", None)
        if not _is_staff_user(user):
            return
        status_code = getattr(response, "status_code", 0) or 0
        method = (request.method or "").upper()
        is_write = method in WRITE_METHODS
        if not is_write and status_code != 403:
            return

        already = getattr(request, "_audit_recorded", False) and recorded_entries_exist(request)
        denied_already = getattr(request, "_audit_denied", False) and already

        match = getattr(request, "resolver_match", None)
        view_name = getattr(match, "view_name", "") or ""
        module = ""
        func = getattr(match, "func", None)
        view_class = getattr(func, "view_class", None) or getattr(func, "cls", None)
        if view_class is not None:
            module = getattr(view_class, "access_module", "") or ""
        metadata = {
            "path": request.path,
            "method": method,
            "status": status_code,
            "view": view_name,
        }
        if match is not None and match.kwargs:
            metadata["url_kwargs"] = {k: str(v) for k, v in match.kwargs.items()}
        if is_write:
            body = self._body_metadata(request, captured)
            if body is not None:
                metadata["body"] = body

        if status_code in (401, 403):
            outcome = "denied"
        elif status_code >= 400:
            outcome = "failed"
        else:
            outcome = "success"

        # One entry per request: a refused request is an access.denied entry,
        # any other write an api.<method> entry.
        if status_code == 403:
            if not denied_already:
                record(request, action="access.denied", module=module,
                       outcome="denied", metadata=metadata, actor=user)
        elif is_write and not already:
            record(request, action=f"api.{method.lower()}", module=module,
                   outcome=outcome, metadata=metadata, actor=user)
