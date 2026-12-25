"""CSV exports: one streaming helper, audited, safe to open in a spreadsheet.

Every export endpoint looks like this::

    class EnquiryExportView(ExportViewMixin, APIView):
        permission_classes = [require("enquiries.export")]

        def get(self, request):
            require_reauth(request, ["enquiries.export"])
            qs = ...
            rows = ([e.name, e.email, ...] for e in qs.iterator(chunk_size=500))
            return csv_response("enquiries.csv", ["Name", "Email", ...], rows,
                                request=request, module="enquiries",
                                filters={"status": "new"})

``ExportViewMixin`` adds the ``exports`` throttle (20 per hour per user,
``DEFAULT_THROTTLE_RATES["exports"]``) and a content negotiation that never
answers 406 to ``Accept: text/csv``. ``require("<m>.export")`` already needs
re-authentication (export is a sensitive action); the explicit
``require_reauth`` call keeps it obvious.
"""
from __future__ import annotations

import csv
import re
from datetime import date, datetime
from decimal import Decimal

from django.http import StreamingHttpResponse
from django.utils import timezone
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.throttling import ScopedRateThrottle

from .audit import record

EXPORT_THROTTLE_SCOPE = "exports"
# A cell starting with one of these could run as a formula in a spreadsheet.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
BOM = "\ufeff"


class ExportContentNegotiation(DefaultContentNegotiation):
    """Pick the view's first renderer whatever the Accept header says.

    A CSV view returns its own StreamingHttpResponse, so the renderer is only
    used for error bodies (JSON); a browser asking for text/csv must not get
    406 instead of the file.
    """

    def select_renderer(self, request, renderers, format_suffix=None):
        renderer = renderers[0]
        return renderer, renderer.media_type


class ExportViewMixin:
    """The ``exports`` throttle and lenient content negotiation for CSV views."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = EXPORT_THROTTLE_SCOPE
    content_negotiation_class = ExportContentNegotiation


class _Echo:
    """csv.writer target that hands each line back instead of buffering it."""

    def write(self, value):
        return value


def safe_cell(value) -> str:
    """A cell value as text, neutralised against CSV (formula) injection.

    ``None`` -> ``""``; dates and datetimes -> ISO 8601; booleans -> Yes/No.
    Text starting with ``= + - @``, a tab or a carriage return gets a leading
    ``'``. Numbers are written as they are (a number can't be a formula).
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if isinstance(value, datetime):
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return value.isoformat(timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    text = str(value)
    if text.startswith(FORMULA_PREFIXES):
        return "'" + text
    return text


def safe_filename(filename: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", str(filename or "export.csv")).strip("-.") or "export"
    if not name.lower().endswith(".csv"):
        name += ".csv"
    return name[:150]


def csv_response(filename, header, rows, *, request, module, filters) -> StreamingHttpResponse:
    """Stream ``rows`` as a UTF-8 CSV download (with a BOM, for Excel).

    - ``header``: the column titles; ``rows``: an iterable of sequences
      (consumed lazily, so pass a generator over ``qs.iterator()``).
    - Every cell goes through ``safe_cell`` (CSV injection neutralised).
    - Rows are counted while streaming; when the stream ends the export is
      audited as ``export.<module>`` with ``{"rows", "filters", "filename"}``
      (plus ``"complete": false`` if the download stopped early).
    - ``filters``: the filters the export used, as a JSON-safe dict.

    The caller checks permissions (``<module>.export``), re-auth and the
    throttle (see ``ExportViewMixin``).
    """
    filename = safe_filename(filename)
    filters = dict(filters or {})
    writer = csv.writer(_Echo())
    state = {"rows": 0, "complete": False}

    def stream():
        try:
            yield BOM + writer.writerow([safe_cell(title) for title in header])
            for row in rows:
                line = writer.writerow([safe_cell(value) for value in row])
                state["rows"] += 1
                yield line
            state["complete"] = True
        finally:
            metadata = {"rows": state["rows"], "filters": filters, "filename": filename}
            if not state["complete"]:
                metadata["complete"] = False
            record(request, action=f"export.{module}", module=module, metadata=metadata)

    response = StreamingHttpResponse(stream(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response
