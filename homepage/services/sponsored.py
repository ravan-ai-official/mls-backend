"""Sponsored listings: which MLS listings the Studio rules select.

A listing is sponsored when it is active and matches ANY of the configured
brokerages, agents or MLS numbers; then the transaction, property class
(residential / commercial) and city narrow it and excluded MLS numbers drop
out. Staff pins (HomepageRailPin, rail "sponsored") always lead, in position
order.
"""

from __future__ import annotations

import logging
import re

from django.db.models import Count, F, Q

from homepage.models import HomepageRailPin, SponsoredListingsConfig
from mls.models import DdfMember, Property
from mls.services.listing_classify import NON_HOME_TYPES
from mls.services.listing_search import transaction_q
from mls.services.query_helpers import _build_status_group_q, cities_match_q

logger = logging.getLogger(__name__)

MAX_ITEMS = 200
MAX_TEXT = 120
PIN_RAIL = HomepageRailPin.Rail.SPONSORED

_INACTIVE_Q = _build_status_group_q("sold,de-listed")
_MLS_RE = re.compile(r"^[A-Za-z0-9-]{3,30}$")


# ------------------------------------------------------------------ cleaning


def clean_texts(values, *, label: str, limit: int = MAX_ITEMS) -> list[str]:
    """Trimmed, de-duplicated (case-insensitive) strings. Raises ValueError."""
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError(f"{label} must be a list.")
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise ValueError(f"{label} must be text.")
        text = " ".join(value.split())[:MAX_TEXT]
        if text and text.lower() not in seen:
            seen.add(text.lower())
            out.append(text)
    if len(out) > limit:
        raise ValueError(f"{label}: at most {limit}.")
    return out


def clean_mls_numbers(values, *, label: str) -> list[str]:
    """MLS® numbers from a list or pasted text (commas, spaces, new lines)."""
    if isinstance(values, str):
        values = re.split(r"[\s,;]+", values)
    items = clean_texts(values, label=label, limit=500)
    bad = [item for item in items if not _MLS_RE.match(item)]
    if bad:
        raise ValueError(f"{label}: “{bad[0]}” doesn't look like an MLS® number.")
    return [item.upper() for item in items]


def clean_agents(values) -> list[dict]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError("Agents must be a list.")
    out: list[dict] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, dict):
            raise ValueError("Each agent needs a key and a name.")
        key = str(value.get("key") or "").strip()[:64]
        name = " ".join(str(value.get("name") or "").split())[:MAX_TEXT]
        if not key:
            raise ValueError("Each agent needs a key.")
        if key not in seen:
            seen.add(key)
            out.append({"key": key, "name": name})
    if len(out) > MAX_ITEMS:
        raise ValueError(f"Agents: at most {MAX_ITEMS}.")
    return out


# ------------------------------------------------------------------- queries


def active_listings():
    return Property.objects.filter(standard_status__iexact="active").exclude(_INACTIVE_Q)


def mls_number_q(numbers) -> Q:
    q = Q()
    for number in numbers:
        q |= Q(listing_key__iexact=number) | Q(listing_id__iexact=number)
    return q


def rule_q(config: SponsoredListingsConfig) -> Q | None:
    """The ANY-of match (brokerages, agents, MLS numbers); None when no rule is set."""
    q = Q()
    for name in config.brokerages or []:
        q |= Q(list_office_name__iexact=name)
    agent_keys = [agent.get("key") for agent in config.agents or [] if agent.get("key")]
    if agent_keys:
        q |= Q(list_agent_key__in=agent_keys)
    if config.mls_numbers:
        q |= mls_number_q(config.mls_numbers)
    return q or None


def matching_queryset(config: SponsoredListingsConfig):
    """Active listings the rules select (pins not included)."""
    rules = rule_q(config)
    if rules is None:
        return Property.objects.none()
    qs = active_listings().filter(rules)
    if config.transaction in ("sale", "rent"):
        qs = qs.filter(transaction_q(config.transaction))
    property_class = getattr(config, "property_class", None) or SponsoredListingsConfig.PropertyClass.ANY
    if property_class == SponsoredListingsConfig.PropertyClass.RESIDENTIAL:
        # Same rule as MLS search "all homes": hide commercial unless picked.
        qs = qs.exclude(home_type__in=NON_HOME_TYPES)
    elif property_class == SponsoredListingsConfig.PropertyClass.COMMERCIAL:
        qs = qs.filter(home_type="commercial")
    if config.cities:
        qs = qs.filter(cities_match_q(config.cities))
    if config.excluded_mls_numbers:
        qs = qs.exclude(mls_number_q(config.excluded_mls_numbers))
    return qs


def order_for(sort: str):
    if sort == "price_desc":
        return (F("list_price").desc(nulls_last=True), "-original_entry_timestamp", "listing_key")
    if sort == "price_asc":
        return (F("list_price").asc(nulls_last=True), "-original_entry_timestamp", "listing_key")
    return (F("original_entry_timestamp").desc(nulls_last=True), "-modification_timestamp", "listing_key")


def pinned_listings() -> list[Property]:
    """Pinned listings still active, in position order."""
    pins = list(
        HomepageRailPin.objects.filter(rail=PIN_RAIL).order_by(F("order").asc(nulls_last=True), "-created_at")
    )
    by_key = {p.listing_key: p for p in active_listings().filter(listing_key__in=[pin.listing_key for pin in pins])}
    return [by_key[pin.listing_key] for pin in pins if pin.listing_key in by_key]


def sponsored_page(config: SponsoredListingsConfig, *, offset: int, limit: int) -> tuple[list[Property], int, int]:
    """(listings, total, pinned_count): pins first, then rule matches in the configured order."""
    pinned = pinned_listings()
    pinned_ids = [p.id for p in pinned]
    rest = matching_queryset(config).exclude(id__in=pinned_ids).order_by(*order_for(config.sort))
    total = len(pinned) + rest.count()
    rows: list[Property] = pinned[offset: offset + limit]
    if len(rows) < limit:
        start = max(0, offset - len(pinned))
        rows += list(rest[start: start + (limit - len(rows))])
    return rows, total, len(pinned)


# -------------------------------------------------------- studio pickers


def brokerage_suggestions(query: str, limit: int = 20) -> list[dict]:
    """Brokerage (office) names with their active listing counts."""
    qs = active_listings().exclude(list_office_name__isnull=True).exclude(list_office_name="")
    if query:
        qs = qs.filter(list_office_name__icontains=query)
    rows = qs.values("list_office_name").annotate(n=Count("id")).order_by("-n", "list_office_name")[:limit]
    return [{"name": row["list_office_name"], "count": row["n"]} for row in rows]


def agent_suggestions(query: str = "", brokerage: str = "", limit: int = 25) -> list[dict]:
    """Agents with active listings: by name (cached DDF names), agent key, or brokerage.

    Agent keys found by brokerage that have no cached name are looked up in
    DDF on the spot (best effort), so names show the first time.
    """
    qs = active_listings().exclude(list_agent_key__isnull=True).exclude(list_agent_key="")
    if brokerage:
        qs = qs.filter(list_office_name__iexact=brokerage)
    if query:
        name_keys = DdfMember.objects.filter(full_name__icontains=query).values_list("member_key", flat=True)[:500]
        qs = qs.filter(Q(list_agent_key__in=list(name_keys)) | Q(list_agent_key__iexact=query))
    elif not brokerage:
        return []
    rows = list(
        qs.values("list_agent_key")
        .annotate(n=Count("id"), office=F("list_office_name"))
        .order_by("-n")[: limit * 3]
    )
    # One row per agent: the office with the most listings.
    merged: dict[str, dict] = {}
    for row in rows:
        key = row["list_agent_key"]
        current = merged.get(key)
        if current is None:
            merged[key] = {"key": key, "count": row["n"], "brokerage": row["office"] or ""}
        else:
            current["count"] += row["n"]
    agents = sorted(merged.values(), key=lambda a: -a["count"])[:limit]
    names = ensure_member_names([a["key"] for a in agents])
    for agent in agents:
        agent["name"] = names.get(agent["key"], "")
    return agents


# ------------------------------------------------------------ DDF names


def _member_name(record: dict) -> str:
    full = " ".join(str(record.get("MemberFullName") or "").split())
    if full:
        return full
    parts = [record.get("MemberFirstName"), record.get("MemberLastName")]
    return " ".join(" ".join(str(p or "").split()) for p in parts if p).strip()


def ensure_member_names(keys, *, fetch_limit: int = 100) -> dict[str, str]:
    """Names for agent keys: cached ones, plus a DDF lookup for up to ``fetch_limit`` unknown keys."""
    keys = [k for k in dict.fromkeys(str(k).strip() for k in keys if k) if k]
    if not keys:
        return {}
    known = {m.member_key: m for m in DdfMember.objects.filter(member_key__in=keys)}
    unknown = [k for k in keys if k not in known][:fetch_limit]
    if unknown:
        try:
            fetch_and_store_members(unknown)
            known = {m.member_key: m for m in DdfMember.objects.filter(member_key__in=keys)}
        except Exception:  # noqa: BLE001 — names are a convenience; never break the picker
            logger.warning("DDF member lookup failed for %s keys", len(unknown), exc_info=True)
    return {key: member.full_name for key, member in known.items() if member.full_name}


def fetch_and_store_members(keys) -> int:
    """Look agents up in DDF and cache them; unknown keys are marked missing. Returns names saved."""
    from mls.helpers import get_access_token
    from mls.services.ddf.client import fetch_members_by_keys

    token = get_access_token()
    if not token:
        raise RuntimeError("No DDF access token.")
    access = getattr(token, "access_token", token)
    records = fetch_members_by_keys({"Authorization": f"Bearer {access}"}, keys)
    found: dict[str, dict] = {}
    for record in records:
        key = str(record.get("MemberKey") or "").strip()
        if key:
            found[key] = record
    saved = 0
    for key in keys:
        record = found.get(key)
        name = _member_name(record) if record else ""
        DdfMember.objects.update_or_create(
            member_key=key,
            defaults={
                "full_name": name[:200],
                "office_key": str((record or {}).get("OfficeKey") or "")[:64],
                "missing": record is None,
            },
        )
        saved += bool(name)
    return saved
