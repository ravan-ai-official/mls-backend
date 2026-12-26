"""Record catalog sync snapshots for listing price/status history (not sold data)."""

import logging
from collections.abc import Iterable
from datetime import datetime, timezone as dt_timezone

from django.utils import timezone

logger = logging.getLogger(__name__)


def _aware_utc(value):
    """Coerce snapshot timestamps to timezone-aware UTC (or None)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            return timezone.make_aware(value, dt_timezone.utc)
        return value.astimezone(dt_timezone.utc)
    return value


def record_property_snapshot(property_instance) -> None:
    """
    Append a PropertySnapshot when list price or status differs from the latest
    row for this listing_key.

    Board ModificationTimestamp-only bumps must not create history rows — those
    produced duplicate identical Buy/Sell History lines in the UI.

    For writers that don't know the row's earlier values; feed syncs use
    mls/services/listing_events.py (EventBuffer) with the before-state.
    """
    from mls.services.listing_events import EVENT_FIELDS, EventBuffer, latest_snapshots, tracked_state

    try:
        key = property_instance.listing_key
        if not key:
            return
        last = latest_snapshots([key]).get(key)
        before = None
        if last is not None:
            before = tracked_state(property_instance)
            before.update({field: getattr(last, field, None) for field in EVENT_FIELDS})
            before["modification_timestamp"] = last.source_modification_timestamp
        buffer = EventBuffer("legacy")
        buffer.add(property_instance, before)
        buffer.save()
    except Exception as e:
        logger.warning("record_property_snapshot failed: %s", e)


def record_listing_first_seen(listing_key: str, source_modification_timestamp=None) -> None:
    """Insert listing first-seen marker if it does not yet exist."""
    from mls.models import ListingFirstSeen

    try:
        if not listing_key:
            return
        ListingFirstSeen.objects.get_or_create(
            listing_key=listing_key,
            defaults={
                "first_source_modification_timestamp": source_modification_timestamp,
            },
        )
    except Exception as e:
        logger.warning("record_listing_first_seen failed for %s: %s", listing_key, e)


def bulk_record_listing_first_seen(rows: Iterable[tuple[str, object]]) -> None:
    """
    Bulk insert listing first-seen rows.

    Each row is `(listing_key, source_modification_timestamp)`.
    Existing listing keys are ignored.
    """
    from mls.models import ListingFirstSeen

    try:
        to_create = []
        seen = set()
        for listing_key, source_ts in rows:
            key = (listing_key or "").strip()
            if not key or key in seen:
                continue
            seen.add(key)
            to_create.append(
                ListingFirstSeen(
                    listing_key=key,
                    first_source_modification_timestamp=_aware_utc(source_ts),
                )
            )
        if not to_create:
            return
        ListingFirstSeen.objects.bulk_create(to_create, ignore_conflicts=True)
    except Exception as e:
        logger.warning("bulk_record_listing_first_seen failed: %s", e)


def bulk_record_property_snapshots(rows: Iterable[tuple[str, object, str, object]]) -> None:
    """
    Bulk-create PropertySnapshot rows.

    Each row is:
        (
            listing_key,
            list_price,
            standard_status,
            source_modification_timestamp,
        )

    The caller is responsible for including only listings whose tracked
    values actually changed, plus newly-created listings.
    """
    from mls.models import PropertySnapshot

    try:
        snapshots = []
        seen = set()

        for listing_key, list_price, standard_status, source_ts in rows:
            key = (listing_key or "").strip()

            if not key or key in seen:
                continue

            seen.add(key)

            snapshots.append(
                PropertySnapshot(
                    listing_key=key,
                    list_price=list_price,
                    standard_status=(standard_status or "").strip(),
                    source_modification_timestamp=_aware_utc(source_ts),
                )
            )

        if snapshots:
            PropertySnapshot.objects.bulk_create(
                snapshots,
                batch_size=1000,
            )

    except Exception as exc:
        logger.warning(
            "bulk_record_property_snapshots failed: %s",
            exc,
        )