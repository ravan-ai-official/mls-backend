"""Read pre-construction projects from the client's WordPress site.

The client keeps their projects on a WordPress site (ACF "property" posts,
the same source their PreconDashboard reads). Studio lists those projects and
turns one into our editor's payload, so staff can review it and save it as a
project here. This is a Python port of PreconDashboard's ``toLoaded``.

Nothing is written here. Photos and floor plans stay on the client's host
until :func:`copy_source_assets` copies them into our storage, which the
editor does just before saving an import.
"""

from __future__ import annotations

import html
import json
import logging
import mimetypes
import re
import tempfile
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import requests
from django.conf import settings
from django.core.cache import cache
from django.core.files import File

from mls.models import ContentMeta, PreComProperty
from mls.services.precon_assets import PreconAssetStorageError, upload_precon_asset
from mls.services.precon_search_index import normalize_ownership

logger = logging.getLogger(__name__)

SOURCE_ID_META_KEY = "source_wp_id"
SOURCE_LINK_META_KEY = "source_wp_link"
MAX_TYPES = 10
MAX_ROWS = 10
TIMEOUT = (5, 20)
MAX_PAGES = 20
MAX_COPY = 40
# Give up on one file before the web server's request timeout (120 s).
COPY_DEADLINE_SECONDS = 90
DOWNLOAD_TIMEOUT = (5, 30)
_CACHE_KEY = "precon_wp_source:posts:v1"
_FIELDS = "id,slug,link,status,title,class_list,acf"

# Values the client's site uses for "no value".
_PLACEHOLDERS = {"contact us", "tbd", "tba", "n/a", "na", "-", "—", "coming soon", "none"}
_NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")
_PROVINCES = {"on", "ontario"}


class SourceError(Exception):
    """The client's site could not be read (or returned something unusable)."""


# --------------------------------------------------------------------------
# Small text helpers (mirroring the dashboard's)
# --------------------------------------------------------------------------


def _str(value) -> str:
    if value is None or isinstance(value, bool):
        return ""
    return html.unescape(str(value)).strip()


def _value(value) -> str:
    """Text with the site's placeholders ("Contact us", "TBD") treated as empty."""
    text = _str(value)
    return "" if text.lower().rstrip(".!") in _PLACEHOLDERS else text


def _numbers(text: str) -> list[str]:
    return [n.replace(",", "") for n in _NUM_RE.findall(text or "")]


def _first_number(text: str) -> str:
    found = _numbers(text)
    return found[0] if found else ""


def _span(text: str) -> tuple[str, str]:
    """'1,495 - 1,995 sq ft' → ('1495', '1995'); '3' → ('3', '')."""
    found = _numbers(text)
    low = found[0] if found else ""
    high = found[1] if len(found) > 1 and found[1] != low else ""
    return low, high


def _collect(group) -> list[str]:
    """ACF repeater-ish groups ({"incentive_1": "...", ...}) → unique non-empty values."""
    if not isinstance(group, dict):
        return []
    out: list[str] = []
    for value in group.values():
        text = _value(value)
        if text and text not in out:
            out.append(text)
    return out


def _cap(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _builder(class_list) -> str:
    for item in class_list or []:
        if isinstance(item, str) and item.startswith("tag-builder-"):
            words = item[len("tag-builder-"):].split("-")
            return " ".join(word[:1].upper() + word[1:] for word in words if word)
    return ""


def _city(address: str, community: str) -> str:
    """'Weston Rd & Teston Rd, Woodbridge, Ontario' → 'Woodbridge'."""
    parts = [part.strip() for part in address.split(",") if part.strip()]
    for index, part in enumerate(parts):
        if part.lower() in _PROVINCES or part.lower().startswith(("on ", "ontario ")):
            return parts[index - 1] if index > 0 else community
    return parts[-1] if len(parts) > 1 else community


def _coordinate(value, limit: int) -> str:
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return ""
    if number == 0 or abs(number) > limit:
        return ""
    return str(number.quantize(Decimal("0.0000001")))


# --------------------------------------------------------------------------
# Mapping one post
# --------------------------------------------------------------------------


def _deposit_rows(group) -> list[dict]:
    rows = []
    if not isinstance(group, dict):
        return rows
    for n in range(1, MAX_ROWS + 1):
        when = _value(group.get(f"duration_{n}"))
        raw = _value(group.get(f"deposit_{n}"))
        if not when and not raw:
            continue
        number = _first_number(raw)
        row = {"milestone": _cap(when or f"Payment {n}", 120)}
        if "%" in raw:
            row["percentage"] = number
        elif number:
            row["amount"] = number
        # "Balance of 2.5%" carries words worth keeping next to the milestone.
        words = re.sub(r"[\d.,$%\s]", "", raw)
        if words:
            row["milestone"] = _cap(f"{row['milestone']} ({raw})", 120)
        rows.append({k: v for k, v in row.items() if v})
    return rows


def _home_type(raw: dict) -> dict:
    name = _cap(_value(raw.get("property_type_name")), 120)
    beds = _value(raw.get("property_type_bedrooms"))
    baths = _value(raw.get("property_type_washrooms"))
    size = _value(raw.get("property_type_size"))
    bed_min, bed_max = _span(beds)
    bath_min, bath_max = _span(baths)
    area_min, area_max = _span(size)
    ownership_raw = _value(raw.get("property_type_type"))
    add_ons = _collect(raw.get("add-ons"))
    record = {
        "name": name,
        "starting_price": _first_number(_value(raw.get("property_type_starting_price"))),
        "bedrooms": _cap(beds, 20),
        "bedrooms_min": bed_min,
        "bedrooms_max": bed_max,
        "bathrooms": _cap(baths, 20),
        "bathrooms_min": bath_min,
        "bathrooms_max": bath_max,
        "area": _cap(size, 40),
        "area_min": area_min,
        "area_max": area_max,
        "closing": _cap(_value(raw.get("property_type_closing_date")), 80),
        # Our vocabulary when it maps, the site's words otherwise.
        "ownership": normalize_ownership(ownership_raw) or _cap(ownership_raw, 60),
        "garage": _cap(_value(raw.get("property_type_garage")), 80),
        "parking": _cap(_value(raw.get("property_type_parking_spots")), 80),
        "lot_size": _cap(_value(raw.get("property_type_lot_size")), 80),
        "signing_amount": _first_number(_value(raw.get("property_type_signing_amount"))),
        "incentives": [_cap(t, 300) for t in _collect(raw.get("incentives"))],
        "key_features": [_cap(t, 300) for t in _collect(raw.get("key_features"))],
        "notes": _cap(f"Upgrade packages: {', '.join(add_ons)}", 600) if add_ons else "",
    }
    return {
        "record": {k: v for k, v in record.items() if v not in ("", [])},
        "deposits": _deposit_rows(raw.get("deposit_structure")),
        "amenities": _collect(raw.get("amenities")),
        "floorplan": raw.get("floorplan") if isinstance(raw.get("floorplan"), int) else None,
    }


def map_post(post: dict) -> dict:
    """One WordPress post → a neutral project dict (media still as WP ids)."""
    acf = post.get("acf") if isinstance(post.get("acf"), dict) else {}
    types = []
    for n in range(1, MAX_TYPES + 1):
        raw = acf.get(f"property_type_{n}")
        if isinstance(raw, dict) and _value(raw.get("property_type_name")):
            types.append(_home_type(raw))
    # Names must be unique in our form; the site sometimes repeats one.
    seen: dict[str, int] = {}
    for item in types:
        name = item["record"]["name"]
        count = seen.get(name.lower(), 0)
        seen[name.lower()] = count + 1
        if count:
            item["record"]["name"] = _cap(f"{name} ({count + 1})", 120)

    images = [v for v in (acf.get("images") or {}).values() if isinstance(v, int)] if isinstance(
        acf.get("images"), dict
    ) else []
    address = _value(acf.get("property_address"))
    community = _value(acf.get("community_label"))
    amenities: list[str] = []
    for item in types:
        for text in item["amenities"]:
            if text not in amenities:
                amenities.append(text)
    return {
        "wp_id": post.get("id"),
        "title": _cap(_str((post.get("title") or {}).get("rendered")) or _value(acf.get("property_title")), 500),
        "slug": _str(post.get("slug")),
        "link": _str(post.get("link")),
        "published": post.get("status") == "publish",
        "builder": _builder(post.get("class_list")),
        "move_in_ready": _str(acf.get("move-in-ready_home")).lower() == "yes",
        "price": _first_number(_value(acf.get("starting_from_price"))),
        "overview": _str(acf.get("overview_text")),
        "bedrooms": _value(acf.get("bedrooms")),
        "bathrooms": _value(acf.get("washrooms")),
        "area": _value(acf.get("living_area")),
        "garage": _value(acf.get("garage")),
        "last_updated": _value(acf.get("last_updated")),
        "address": address,
        "community": community,
        "city": _city(address, community),
        "latitude": _coordinate(acf.get("map_latitude"), 90),
        "longitude": _coordinate(acf.get("map_longitude"), 180),
        "types": types,
        "amenities": amenities,
        "images": images,
    }


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------


def source_base() -> str:
    base = getattr(settings, "PRECON_WP_SOURCE_URL", "")
    parsed = urlparse(base)
    if parsed.scheme != "https" or not parsed.netloc:
        raise SourceError("The website source is not configured.")
    return base


def source_host() -> str:
    return urlparse(source_base()).netloc.lower()


def _get_json(url: str, params: dict) -> tuple[object, requests.structures.CaseInsensitiveDict]:
    try:
        response = requests.get(url, params=params, timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException as error:
        logger.warning("Precon website source unreachable: %s", error.__class__.__name__)
        raise SourceError("The website could not be reached. Try again in a minute.") from None
    if response.status_code != 200:
        logger.warning("Precon website source returned HTTP %s", response.status_code)
        raise SourceError(f"The website answered with an error ({response.status_code}).")
    try:
        return response.json(), response.headers
    except ValueError:
        raise SourceError("The website returned something that is not project data.") from None


def fetch_posts(*, refresh: bool = False) -> list[dict]:
    """Every property post (cached; ``refresh`` re-reads the site)."""
    if not refresh:
        cached = cache.get(_CACHE_KEY)
        if cached is not None:
            return cached
    url = f"{source_base()}/property"
    posts: list[dict] = []
    page, pages = 1, 1
    while page <= min(pages, MAX_PAGES):
        data, headers = _get_json(url, {"per_page": 100, "page": page, "_fields": _FIELDS})
        if not isinstance(data, list):
            raise SourceError("The website returned something that is not project data.")
        posts.extend(item for item in data if isinstance(item, dict))
        try:
            pages = int(headers.get("X-WP-TotalPages") or 1)
        except ValueError:
            pages = 1
        page += 1
    cache.set(_CACHE_KEY, posts, getattr(settings, "PRECON_WP_SOURCE_CACHE_SECONDS", 600))
    return posts


def fetch_media(ids: list[int]) -> dict[int, dict]:
    """WP media ids → {url, mime_type, slug}; only files on the source host."""
    host = source_host()
    out: dict[int, dict] = {}
    unique = list(dict.fromkeys(i for i in ids if isinstance(i, int)))
    for start in range(0, len(unique), 100):
        chunk = unique[start:start + 100]
        try:
            data, _ = _get_json(
                f"{source_base()}/media",
                {"per_page": 100, "include": ",".join(map(str, chunk)), "_fields": "id,source_url,mime_type,slug"},
            )
        except SourceError:
            continue
        for item in data if isinstance(data, list) else []:
            url = _str(item.get("source_url"))
            parsed = urlparse(url)
            if parsed.scheme == "https" and parsed.netloc.lower() == host and isinstance(item.get("id"), int):
                out[item["id"]] = {"url": url, "mime_type": _str(item.get("mime_type")), "slug": _str(item.get("slug"))}
    return out


def imported_projects() -> dict[int, int]:
    """WP id → our PreComProperty id, for projects already imported."""
    rows = ContentMeta.objects.filter(key=SOURCE_ID_META_KEY).values_list("value", "content_id")
    by_content: dict[int, int] = {}
    for value, content_id in rows:
        if str(value).strip().isdigit():
            by_content[content_id] = int(str(value).strip())
    if not by_content:
        return {}
    projects = PreComProperty.objects.filter(content_id__in=by_content).values_list("content_id", "id")
    return {by_content[content_id]: pk for content_id, pk in projects}


# --------------------------------------------------------------------------
# What Studio sees
# --------------------------------------------------------------------------


def list_source_projects(*, refresh: bool = False) -> list[dict]:
    projects = [map_post(post) for post in fetch_posts(refresh=refresh)]
    covers = fetch_media([p["images"][0] for p in projects if p["images"]])
    imported = imported_projects()
    out = []
    for project in projects:
        cover = covers.get(project["images"][0]) if project["images"] else None
        out.append(
            {
                "wp_id": project["wp_id"],
                "title": project["title"],
                "builder": project["builder"],
                "community": project["community"] or project["city"],
                "address": project["address"],
                "price": project["price"],
                "home_type_count": len(project["types"]),
                "image_url": cover["url"] if cover else "",
                "last_updated": project["last_updated"],
                "link": project["link"],
                "imported_id": imported.get(project["wp_id"]),
            }
        )
    out.sort(key=lambda item: item["title"].lower())
    return out


def _plan_title(type_name: str) -> str:
    # "floor" in the title is what keeps an attachment gated on the public page.
    return _cap(f"{type_name} Floor Plans", 255)


def _years(types: list[dict]) -> tuple[int | None, int | None]:
    years = [int(y) for item in types for y in _YEAR_RE.findall(item["record"].get("closing", ""))]
    return (min(years), max(years)) if years else (None, None)


def editor_payload(project: dict, media: dict[int, dict]) -> dict:
    """A mapped project → the Studio write payload (assets still on the source host)."""
    types = project["types"]
    records = [item["record"] for item in types]
    attachments = []
    for index, media_id in enumerate(project["images"]):
        item = media.get(media_id)
        if item and item["mime_type"].startswith("image/"):
            title = project["title"] if index == 0 else item["slug"].replace("-", " ")
            attachments.append({"url": item["url"], "title": _cap(title, 255), "mime_type": item["mime_type"]})
    # Floor plans go to Documents & files (section 09 of the client's form),
    # labelled and tied to their home type; the URLs stay gated.
    documents = []
    for item in types:
        plan = media.get(item["floorplan"]) if item["floorplan"] else None
        if plan:
            documents.append({
                "group": "plans",
                "label": _plan_title(item["record"]["name"]),
                "home_type": item["record"]["name"],
                "url": plan["url"],
                "mime_type": plan["mime_type"],
            })

    plans = [
        {"title": item["record"]["name"], "installments": item["deposits"]} for item in types if item["deposits"]
    ]
    incentives: list[str] = []
    for record in records:
        for text in record.get("incentives", []):
            if text not in incentives:
                incentives.append(text)
    ownership = [value for value in ("Freehold", "Condominium", "Leasehold", "POTL")
                 if any(r.get("ownership") == value for r in records)]
    first, last = _years(types)
    prices = [Decimal(r["starting_price"]) for r in records if r.get("starting_price")]
    price = min(prices) if prices else (Decimal(project["price"]) if project["price"] else None)
    signing = next((r["signing_amount"] for r in records if r.get("signing_amount")), "")
    overview = project["overview"]
    body = overview if "<" in overview else "".join(
        f"<p>{html.escape(part.strip())}</p>" for part in overview.split("\n\n") if part.strip()
    )

    meta = {
        SOURCE_ID_META_KEY: str(project["wp_id"]),
        SOURCE_LINK_META_KEY: project["link"],
        "city": project["city"],
        "neighbourhood": project["community"],
        "property_types": ", ".join(r["name"] for r in records),
        "ownership_type": ", ".join(ownership),
        "occupancy_year": (f"{first}–{last}" if first and last and first != last else str(first or "")),
        "signing_amount": f"${int(Decimal(signing)):,}" if signing else "",
        "incentives": "|".join(incentives),
        "amenities": "|".join(project["amenities"]),
        "home_collections_json": json.dumps(records, ensure_ascii=False) if records else "",
        "deposit_plans_json": json.dumps(plans, ensure_ascii=False) if plans else "",
        "documents_json": json.dumps(documents, ensure_ascii=False) if documents else "",
        "closing_min": str(first or ""),
        "closing_max": str(last or ""),
        "province": "Ontario",
        "last_updated": project["last_updated"],
    }
    beds_low, beds_high = _span(project["bedrooms"])
    baths_low, baths_high = _span(project["bathrooms"])
    area_low, area_high = _span(project["area"])
    garage_low, garage_high = _span(project["garage"])
    meta.update({
        "bedrooms_max": beds_high,
        "bathrooms_max": baths_high,
        "area_max": area_high,
        "garages_max": garage_high,
    })

    payload = {
        "title": project["title"],
        "slug": project["slug"],
        "status": "draft",
        "body": body,
        "address": project["address"],
        "developer_name": project["builder"],
        "sales_stage": PreComProperty.SALES_STAGE_MOVE_IN_READY if project["move_in_ready"] else "",
        "price": str(price) if price is not None else None,
        "bedrooms": int(Decimal(beds_low)) if beds_low else None,
        "bathrooms": str(Decimal(baths_low).quantize(Decimal("0.1"))) if baths_low else None,
        "garages": int(Decimal(garage_low)) if garage_low else None,
        "area": str(Decimal(area_low)) if area_low else None,
        "latitude": project["latitude"] or None,
        "longitude": project["longitude"] or None,
        "attachments": attachments,
        "meta": {key: value for key, value in meta.items() if value},
    }
    return payload


def source_project(wp_id: int, *, refresh: bool = False) -> dict | None:
    """Everything Studio needs to open one website project in the editor."""
    post = next((p for p in fetch_posts(refresh=refresh) if p.get("id") == wp_id), None)
    if post is None:
        return None
    project = map_post(post)
    media_ids = project["images"] + [item["floorplan"] for item in project["types"] if item["floorplan"]]
    payload = editor_payload(project, fetch_media(media_ids))
    return {
        "wp_id": wp_id,
        "link": project["link"],
        "last_updated": project["last_updated"],
        "imported_id": imported_projects().get(wp_id),
        "payload": payload,
    }


# --------------------------------------------------------------------------
# Copying media into our storage
# --------------------------------------------------------------------------


def is_source_asset(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return parsed.scheme == "https" and parsed.netloc.lower() == source_host()
    except SourceError:
        return False


class SkipFile(Exception):
    """One file could not be copied; the others still are."""


def _download(url: str, max_bytes: int):
    """Stream ``url`` into a temporary file (memory first, then disk)."""
    started = time.monotonic()
    buffer = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    try:
        with requests.get(url, timeout=DOWNLOAD_TIMEOUT, stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise SkipFile(f"the website returned {response.status_code}")
            declared = response.headers.get("Content-Length") or ""
            if declared.isdigit() and int(declared) > max_bytes:
                raise SkipFile(_too_large(max_bytes))
            mime = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            size = 0
            for chunk in response.iter_content(256 * 1024):
                buffer.write(chunk)
                size += len(chunk)
                if size > max_bytes:
                    raise SkipFile(_too_large(max_bytes))
                if time.monotonic() - started > COPY_DEADLINE_SECONDS:
                    raise SkipFile("the website was too slow to send it")
            buffer.seek(0)
            return buffer, mime
    except requests.RequestException:
        buffer.close()
        raise SkipFile("it could not be downloaded from the website") from None
    except SkipFile:
        buffer.close()
        raise


def _too_large(max_bytes: int) -> str:
    return f"it is larger than {max_bytes // (1024 * 1024)} MB"


def copy_source_assets(urls: list[str]) -> tuple[dict[str, dict], dict[str, str]]:
    """Copy website files into our storage.

    Returns ``(copied, skipped)``: ``{source url: {url, mime_type}}`` and
    ``{source url: reason}``. A file that cannot be copied (too large, too
    slow, not an image or PDF) is skipped, not fatal: the editor keeps its
    website link and says so. Only https files on the source host are taken.
    """
    if not all(is_source_asset(url) for url in urls):
        raise SourceError("Only files from the website can be copied.")
    max_bytes = settings.PRECON_IMPORT_MAX_UPLOAD_MB * 1024 * 1024
    copied: dict[str, dict] = {}
    skipped: dict[str, str] = {}
    for url in list(dict.fromkeys(urls))[:MAX_COPY]:
        try:
            buffer, mime = _download(url, max_bytes)
        except SkipFile as reason:
            skipped[url] = str(reason)
            continue
        with buffer:
            guessed = mimetypes.guess_type(urlparse(url).path)[0] or ""
            mime = mime if mime.startswith("image/") or mime == "application/pdf" else guessed
            if not (mime.startswith("image/") or mime == "application/pdf"):
                skipped[url] = "only images and PDFs are copied"
                continue
            name = urlparse(url).path.rsplit("/", 1)[-1][:120] or "asset"
            try:
                stored = upload_precon_asset(File(buffer, name=name), folder="precon/imported")
            except PreconAssetStorageError:
                logger.exception("Storing a website file failed url=%s", url)
                skipped[url] = "our storage did not accept it"
                continue
        copied[url] = {"url": stored, "mime_type": mime}
    return copied, skipped
