"""The client's per-home-type pre-construction form, stored as JSON meta.

Two meta keys carry the structured parts of the form:

* ``home_collections_json`` – one record per home type (pricing, size,
  closing, ownership, lot, garage, incentives, key features, and the title of
  its gated floor plan attachment).
  The public page already renders this key as one column per type.
* ``deposit_plans_json`` – any number of deposit schedules, each titled with
  a home type or a custom name.

``clean_form_meta`` validates and normalises both before they are stored, so
the public page and the search index can trust their shape.
"""

from __future__ import annotations

import json
import re

HOME_COLLECTIONS_KEY = "home_collections_json"
DEPOSIT_PLANS_KEY = "deposit_plans_json"

MAX_HOME_TYPES = 10
MAX_DEPOSIT_PLANS = 10
MAX_INSTALLMENTS = 20
MAX_LIST_ITEMS = 40

# field -> max length. Numbers stay strings ("3", "2.5", "1,850") as typed.
_HOME_TYPE_TEXT = {
    "name": 120,
    "home_type": 60,
    "starting_price": 20,
    "price_notes": 120,
    "bedrooms_min": 12,
    "bedrooms_max": 12,
    "bathrooms_min": 12,
    "bathrooms_max": 12,
    "area_min": 12,
    "area_max": 12,
    "lot_size": 80,
    "garage": 80,
    "parking": 80,
    "stories": 40,
    "basement": 80,
    "ownership": 60,
    "locker": 80,
    "maintenance_fee": 80,
    "signing_amount": 20,
    "closing": 80,
    "notes": 600,
    # Title of this type's floor plan attachment. Never a URL: floor plans are
    # gated, and this JSON is public.
    "floor_plan": 255,
    # Older records (and the public parser) use these single values.
    "bedrooms": 20,
    "bathrooms": 20,
    "area": 40,
}
_HOME_TYPE_LISTS = ("incentives", "key_features")
_INSTALLMENT_TEXT = {"milestone": 120, "timing": 160, "percentage": 12, "amount": 20}
_NUMBERISH = re.compile(r"^[\d.,\s$%+-]*$")


class FormMetaError(ValueError):
    def __init__(self, key: str, message: str):
        self.key = key
        super().__init__(message)


def _text(value, limit: int, where: str, key: str) -> str:
    if value is None:
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        raise FormMetaError(key, f"{where}: enter text.")
    text = " ".join(value.split()) if "\n" not in value else value.strip()
    if len(text) > limit:
        raise FormMetaError(key, f"{where}: keep this to {limit} characters.")
    return text


def _load_list(raw: str, key: str, label: str) -> list:
    try:
        rows = json.loads(raw)
    except (TypeError, ValueError):
        raise FormMetaError(key, f"{label} could not be read. Re-enter them and save again.")
    if not isinstance(rows, list):
        raise FormMetaError(key, f"{label} must be a list.")
    return rows


def clean_home_collections(raw: str) -> str:
    key = HOME_COLLECTIONS_KEY
    rows = _load_list(raw, key, "Home types")
    if len(rows) > MAX_HOME_TYPES:
        raise FormMetaError(key, f"Use at most {MAX_HOME_TYPES} home types.")
    cleaned = []
    names: set[str] = set()
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise FormMetaError(key, f"Home type {index} is not valid.")
        where = f"Home type {index}"
        out = {field: _text(row.get(field), limit, f"{where} {field.replace('_', ' ')}", key)
               for field, limit in _HOME_TYPE_TEXT.items()}
        if not out["name"]:
            raise FormMetaError(key, f"{where}: add a name, e.g. 36' Detached Homes.")
        if out["name"].lower() in names:
            raise FormMetaError(key, f"{where}: \"{out['name']}\" is listed twice.")
        names.add(out["name"].lower())
        for field in ("starting_price", "signing_amount", "bedrooms_min", "bedrooms_max",
                      "bathrooms_min", "bathrooms_max", "area_min", "area_max"):
            if out[field] and not _NUMBERISH.match(out[field]):
                raise FormMetaError(key, f"{where} {field.replace('_', ' ')}: enter a number.")
        for field in _HOME_TYPE_LISTS:
            items = row.get(field) or []
            if not isinstance(items, list):
                raise FormMetaError(key, f"{where} {field.replace('_', ' ')}: must be a list.")
            if len(items) > MAX_LIST_ITEMS:
                raise FormMetaError(key, f"{where}: use at most {MAX_LIST_ITEMS} {field.replace('_', ' ')}.")
            out[field] = [t for t in (_text(item, 300, where, key) for item in items) if t]
        cleaned.append({field: value for field, value in out.items() if value not in ("", [])})
    return json.dumps(cleaned, ensure_ascii=False) if cleaned else ""


def clean_deposit_plans(raw: str) -> str:
    key = DEPOSIT_PLANS_KEY
    plans = _load_list(raw, key, "Deposit structures")
    if len(plans) > MAX_DEPOSIT_PLANS:
        raise FormMetaError(key, f"Use at most {MAX_DEPOSIT_PLANS} deposit structures.")
    cleaned = []
    for index, plan in enumerate(plans, start=1):
        if not isinstance(plan, dict):
            raise FormMetaError(key, f"Deposit structure {index} is not valid.")
        where = f"Deposit structure {index}"
        title = _text(plan.get("title"), 120, where, key)
        rows = plan.get("installments") or []
        if not isinstance(rows, list) or len(rows) > MAX_INSTALLMENTS:
            raise FormMetaError(key, f"{where}: use at most {MAX_INSTALLMENTS} payments.")
        installments = []
        for n, row in enumerate(rows, start=1):
            if not isinstance(row, dict):
                raise FormMetaError(key, f"{where} payment {n} is not valid.")
            item = {
                field: _text(row.get(field, row.get("percent") if field == "percentage" else None), limit,
                             f"{where} payment {n}", key)
                for field, limit in _INSTALLMENT_TEXT.items()
            }
            if not any(item.values()):
                continue
            for field in ("percentage", "amount"):
                if item[field] and not _NUMBERISH.match(item[field]):
                    raise FormMetaError(key, f"{where} payment {n} {field}: enter a number.")
            installments.append({field: value for field, value in item.items() if value})
        if title or installments:
            cleaned.append({"title": title or f"Deposit structure {index}", "installments": installments})
    return json.dumps(cleaned, ensure_ascii=False) if cleaned else ""


DOCUMENTS_KEY = "documents_json"
MAX_DOCUMENTS = 60
# The client form's two document groups: "Price list & floor plans" and
# "Features, finishes & site plan".
DOCUMENT_GROUPS = ("plans", "finishes")
_DOCUMENT_TEXT = {"label": 160, "home_type": 120, "mime_type": 100}


def clean_documents(raw: str) -> str:
    """``documents_json``: [{group, label, home_type, url, mime_type}].

    The URLs are gated: the public serializer drops this key and lists the
    documents without them; each file is released through `document-intent/`.
    """
    key = DOCUMENTS_KEY
    rows = _load_list(raw, key, "Documents")
    if len(rows) > MAX_DOCUMENTS:
        raise FormMetaError(key, f"Use at most {MAX_DOCUMENTS} documents.")
    cleaned = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise FormMetaError(key, f"Document {index} is not valid.")
        where = f"Document {index}"
        out = {field: _text(row.get(field), limit, where, key) for field, limit in _DOCUMENT_TEXT.items()}
        url = _text(row.get("url"), 2000, where, key)
        if not url:
            continue
        if not url.lower().startswith(("https://", "http://")):
            raise FormMetaError(key, f"{where}: the file link must start with https://.")
        group = str(row.get("group") or "plans")
        if group not in DOCUMENT_GROUPS:
            raise FormMetaError(key, f"{where}: unknown document group.")
        cleaned.append({
            "group": group,
            "label": out["label"] or url.split("?")[0].rstrip("/").split("/")[-1][:160] or where,
            **({"home_type": out["home_type"]} if out["home_type"] else {}),
            "url": url,
            **({"mime_type": out["mime_type"]} if out["mime_type"] else {}),
        })
    return json.dumps(cleaned, ensure_ascii=False) if cleaned else ""


def parse_documents(raw) -> list[dict]:
    """Stored ``documents_json`` → list (lenient; bad JSON gives [])."""
    try:
        rows = json.loads(raw or "")
    except (TypeError, ValueError):
        return []
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict) and str(row.get("url") or "").strip()]


_CLEANERS = {
    HOME_COLLECTIONS_KEY: clean_home_collections,
    DEPOSIT_PLANS_KEY: clean_deposit_plans,
    DOCUMENTS_KEY: clean_documents,
}


def clean_form_meta(meta: dict) -> dict:
    """Validate the structured keys in a Studio meta payload (others pass through)."""
    out = dict(meta)
    for key, cleaner in _CLEANERS.items():
        value = out.get(key)
        if value is None or str(value).strip() == "":
            continue
        out[key] = cleaner(str(value)) or None
    return out
