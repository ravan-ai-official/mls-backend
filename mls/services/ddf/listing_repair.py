"""
Re-download whole DDF records for listings stored without them.

The open-house refresh used to create a missing parent listing from a
compact 14-field DDF record and never saved its photos. When the regular
sync had missed that listing (DDF can publish a listing with a
ModificationTimestamp older than our resume point), nothing ever replaced
the stub, so the site showed it with no photos, remarks or details.

``refetch_ddf_listings`` downloads the complete records and writes them with
the regular sync's writer, so photos, rooms and every field land the same
way they do for any other listing.

Agriculture / Industrial (and Farm) are excluded from the catalogue sync, so
a returned row of those subtypes is never written. Photo-less local stubs of
those types are deleted instead — otherwise Open House keeps an empty Active
card on the site forever.
"""
from __future__ import annotations

from django.db.models import Exists, OuterRef, Q

from mls.models import Media, Property
from mls.services.ddf.client import fetch_all_properties
from mls.services.sync_filters import EXCLUDED_PROPERTY_SUBTYPES

# Listings per DDF request: each adds one OData clause, and one page of 100
# rows always covers the chunk.
REFETCH_CHUNK = 10


def incomplete_listings(queryset=None):
    """DDF rows with no photos that DDF has not said are photo-less.

    A row written from a full DDF record has ``photos_count`` (0 when the
    listing really has no photos), so a NULL count with no Media rows marks a
    row that never received its full record; a positive count with no Media
    rows means its photos were lost.
    """
    qs = Property.objects.all() if queryset is None else queryset
    return (
        qs.filter(category_type=Property.DDF)
        .annotate(
            _has_media=Exists(Media.objects.filter(property_id=OuterRef("pk")))
        )
        .filter(_has_media=False)
        .filter(Q(photos_count__isnull=True) | Q(photos_count__gt=0))
    )


def _clause(key: str, mls: str) -> str | None:
    # DDF keys are numeric and DDF answers HTTP 500 when ListingKey is
    # compared with a value like 'C14130898' (rows AMPRE wrote first store
    # the MLS number as the key), so those are looked up by ListingId.
    key = (key or "").strip()
    mls = (mls or "").strip()
    if key.isdigit():
        return f"ListingKey eq '{key}'"
    value = mls or key
    if value:
        return "ListingId eq '" + value.replace("'", "''") + "'"
    return None


def targets_for(props) -> list[tuple[str, str]]:
    """(key, MLS number) pairs to look up for local Property rows."""
    return [(prop.listing_key or "", prop.listing_id or "") for prop in props]


def _is_excluded_subtype(value: str | None) -> bool:
    return (value or "").strip().lower() in EXCLUDED_PROPERTY_SUBTYPES


def purge_excluded_incomplete(queryset=None) -> int:
    """Delete photo-less Active-catalogue stubs of excluded subtypes.

    These rows cannot be repaired by the regular writer (it refuses Ag /
    Industrial), so leaving them only produces empty cards.
    """
    qs = incomplete_listings(queryset).filter(
        property_sub_type__iregex=r"^(Agriculture|Farm|Industrial)$"
    )
    count = qs.count()
    if count:
        qs.delete()
    return count


def _purge_excluded_from_rows(rows) -> int:
    """Delete local incomplete stubs for excluded subtypes in ``rows``."""
    keys = []
    mls_ids = []
    for row in rows:
        if not _is_excluded_subtype(row.get("PropertySubType")):
            continue
        key = str(row.get("ListingKey") or "").strip()
        mls = str(row.get("ListingId") or "").strip()
        if key:
            keys.append(key)
        if mls:
            mls_ids.append(mls)
    if not keys and not mls_ids:
        return 0
    match = Q()
    if keys:
        match |= Q(listing_key__in=keys)
    if mls_ids:
        match |= Q(listing_id__in=mls_ids)
    return purge_excluded_incomplete(Property.objects.filter(match))


def refetch_ddf_listings(headers, targets, progress_callback=None, enrich=True):
    """Download full DDF records for ``targets`` and write them.

    ``targets`` are ``(listing_key, listing_id)`` pairs. Returns
    ``{"requested", "returned", "written", "removed"}``; a listing DDF no
    longer carries is simply not returned. Excluded subtypes (Agriculture /
    Industrial / Farm) are never written; matching photo-less local stubs are
    removed instead.
    """
    # Local import: the command module imports this package's client.
    from mls.management.commands.sync_ddf_properties import Command

    clauses = []
    seen = set()
    for key, mls in targets:
        clause = _clause(key, mls)
        if clause and clause not in seen:
            seen.add(clause)
            clauses.append(clause)

    writer = Command()
    returned = 0
    removed = 0
    written: set[str] = set()
    for start in range(0, len(clauses), REFETCH_CHUNK):
        chunk = clauses[start:start + REFETCH_CHUNK]
        rows, _ = fetch_all_properties(
            headers=headers,
            filter_expression=" or ".join(chunk),
            max_pages=1,
        )
        returned += len(rows)
        if rows:
            removed += _purge_excluded_from_rows(rows)
            keep = [
                row
                for row in rows
                if not _is_excluded_subtype(row.get("PropertySubType"))
            ]
            if keep:
                written |= set(writer.process_batch(keep, force=True) or ())
        if progress_callback:
            progress_callback(
                f"Re-downloaded DDF listings {start + len(chunk):,}/{len(clauses):,} "
                f"({returned:,} returned)."
            )

    if written and enrich:
        # TRREB-only facts (kitchens, washrooms, brokerage...) the same way
        # the regular sync fills them. Soft-fails: DDF data is already saved.
        try:
            from mls.services.listing_merge import enrich_from_ampre

            enrich_from_ampre(list(Property.objects.filter(listing_key__in=written)))
        except Exception as exc:
            if progress_callback:
                progress_callback(f"AMPRE enrichment skipped: {exc}")

    return {
        "requested": len(clauses),
        "returned": returned,
        "written": len(written),
        "removed": removed,
    }
