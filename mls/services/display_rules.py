"""What a seller allows us to show.

The feeds carry two permissions per listing:

* ``InternetAddressDisplayYN`` false: the home may be shown, its address not.
* ``InternetEntireListingDisplayYN`` false: the listing may not be shown at all.

CREA (DDF) and TRREB (AMPRE) each send their own; the stricter one wins. The
rules are applied to the row itself, by :func:`enforce_display_rules`, which
``classify_property`` runs before every sync save. Pages, search, the map,
emails and the sitemap all read those columns, so none of them can show what is
not allowed. The real values are kept in ``private_location``, for matching
copies of a home only: never return that field from an API.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.db.models import Q

# Like "Duplicate": no status filter matches it, so the listing shows nowhere.
WITHHELD_STATUS = "Withheld"

_TEXT_FIELDS = (
    "unparsed_address",
    "street_number",
    "street_name",
    "street_suffix",
    "street_dir_prefix",
    "street_dir_suffix",
    "unit_number",
    "tax_legal_description",
)
# TRREB / PropTx: a hidden address also hides the postal code and the map pin.
_PLACE_FIELDS = ("postal_code", "latitude", "longitude")
_PIN = Decimal("0.01")

DISPLAY_FIELDS = (
    *_TEXT_FIELDS,
    "postal_code",
    "latitude",
    "longitude",
    "standard_status",
    "private_location",
)
FLAG_FIELDS = (
    "board_hide_address",
    "board_hide_listing",
    "internet_address_display_yn",
    "internet_entire_listing_display_yn",
)

# CREA's flag counts only next to its "may be shown": rows CREA never sent
# have both columns at their default False, which says nothing.
CREA_HIDES_ADDRESS = Q(internet_address_display_yn=False, internet_entire_listing_display_yn=True)
HIDES_ADDRESS = Q(board_hide_address=True) | Q(board_hide_listing=True) | CREA_HIDES_ADDRESS


def hides_listing(prop) -> bool:
    return bool(prop.board_hide_listing)


def hides_address(prop) -> bool:
    return bool(
        prop.board_hide_address
        or prop.board_hide_listing
        or (prop.internet_address_display_yn is False and prop.internet_entire_listing_display_yn is True)
    )


def _public_value(field: str) -> Any:
    return None if field in ("latitude", "longitude") else ""


def _was_coarse(field: str, value: Any, real: Any) -> bool:
    """``value`` is what we showed before 2027: the first half of the postal
    code, a pin rounded to about 1 km. Never the real value, so never kept."""
    if field == "postal_code":
        return str(value).strip() == str(real).strip()[:3]
    if field in ("latitude", "longitude"):
        return Decimal(str(value)) == Decimal(str(real)).quantize(_PIN)
    return False


def enforce_display_rules(prop) -> list[str]:
    """Bring the public columns level with the permissions; returns the fields
    changed. Repeatable, and undoes itself when the seller allows display."""
    if not hasattr(prop, "board_hide_address") or getattr(prop, "is_manual", False):
        return []
    private = dict(prop.private_location or {})
    changed: list[str] = []

    def put(field: str, value) -> None:
        if getattr(prop, field) != value:
            setattr(prop, field, value)
            changed.append(field)

    fields = (*_TEXT_FIELDS, *_PLACE_FIELDS)
    if hides_address(prop):
        for field in fields:
            value = getattr(prop, field)
            if value in (None, ""):
                continue
            if field not in private or not _was_coarse(field, value, private[field]):
                private[field] = str(value)
            put(field, _public_value(field))
    else:
        for field in fields:
            if field not in private:
                continue
            real, value = private.pop(field), getattr(prop, field)
            # A value the feed has just written again is newer than ours.
            if value in (None, "") or _was_coarse(field, value, real):
                put(field, Decimal(real) if field in ("latitude", "longitude") else real)

    if hides_listing(prop):
        if prop.standard_status != WITHHELD_STATUS:
            private["standard_status"] = prop.standard_status or ""
            put("standard_status", WITHHELD_STATUS)
    else:
        real = private.pop("standard_status", None)
        if prop.standard_status == WITHHELD_STATUS:
            put("standard_status", real or None)

    put("private_location", private or None)
    return changed


def with_private(row: dict) -> dict:
    """``row`` (a ``.values()`` dict) with its real address, for matching."""
    private = row.get("private_location")
    if not private:
        return row
    return {**row, **{k: v for k, v in private.items() if k in row and k != "standard_status"}}


def apply_board_flags(flags: dict[str, tuple[bool, bool]]) -> int:
    """Store TRREB's permissions (MLS number -> hide address, hide listing) on
    the rows we have, and act on those that changed."""
    from mls.models import Property

    keys, touched = list(flags), 0
    for start in range(0, len(keys), 1000):
        chunk = keys[start : start + 1000]
        wrong: dict[int, tuple[bool, bool]] = {}
        for pk, mls, address, listing in Property.objects.filter(listing_id__in=chunk).values_list(
            "pk", "listing_id", "board_hide_address", "board_hide_listing"
        ):
            if (address, listing) != flags[mls]:
                wrong[pk] = flags[mls]
        touched += _enforce(wrong)
    return touched


def _enforce(wrong: dict[int, tuple[bool, bool]]) -> int:
    from mls.models import Property

    pks = list(wrong)
    for start in range(0, len(pks), 200):
        rows = list(
            Property.objects.filter(pk__in=pks[start : start + 200]).only("is_manual", *DISPLAY_FIELDS, *FLAG_FIELDS)
        )
        for prop in rows:
            prop.board_hide_address, prop.board_hide_listing = wrong[prop.pk]
            enforce_display_rules(prop)
        Property.objects.bulk_update(
            rows, [*DISPLAY_FIELDS, "board_hide_address", "board_hide_listing"], batch_size=200
        )
    return len(pks)


def enforce_all() -> int:
    """Safety net: rows whose address may not show but does, however it was
    written (a backfill, an edit, a sync that skipped the rules)."""
    from mls.models import Property

    shows = (
        (~Q(unparsed_address="") & Q(unparsed_address__isnull=False))
        | (~Q(postal_code="") & Q(postal_code__isnull=False))
        | Q(latitude__isnull=False)
        | Q(longitude__isnull=False)
    )
    listed = Q(board_hide_listing=True) & ~Q(standard_status=WITHHELD_STATUS)
    rows = Property.objects.filter(is_manual=False).filter((HIDES_ADDRESS & shows) | listed)
    return _enforce({pk: (a, b) for pk, a, b in rows.values_list("pk", "board_hide_address", "board_hide_listing")})


def redact_feed_rows(rows: list[dict]) -> list[dict]:
    """The same rules for AMPRE rows shown without being saved."""
    out = []
    for row in rows:
        if row.get("InternetEntireListingDisplayYN") is False:
            continue
        if row.get("InternetAddressDisplayYN") is False:
            row = dict(row)
            for field in (
                "UnparsedAddress", "StreetNumber", "StreetName", "StreetSuffix", "StreetSuffixCode",
                "StreetDirPrefix", "StreetDirSuffix", "UnitNumber", "ApartmentNumber", "PostalCode",
                "TaxLegalDescription",
            ):
                if field in row:
                    row[field] = ""
            for field in ("Latitude", "Longitude"):
                if field in row:
                    row[field] = None
        out.append(row)
    return out
