"""Backfill listing Rooms from AMPRE PropertyRooms when DDF omitted them.

Washrooms often arrive via flat TRREB fields (WashroomsType1..5 → washrooms_json).
Room dimensions only live on the PropertyRooms child resource. DDF sometimes
sends empty Rooms[]; AMPRE overlay previously never fetched them, so the
detail page showed Washroom Info but no Rooms table.
"""
from __future__ import annotations

import logging
from typing import Any

from django.db import transaction

from mls.models import Property, Room
from mls.services.ampre_client import AmpreClientError, fetch_rooms_page
from mls.services.ampre_media import _trreb_keys_for, is_trreb_property
from mls.services.ddf.converters import safe_decimal, safe_str

logger = logging.getLogger(__name__)

ROOM_SELECT_FIELDS = [
    "ListingKey",
    "RoomKey",
    "RoomType",
    "RoomLevel",
    "RoomLength",
    "RoomWidth",
    "RoomDimensions",
    "RoomDescription",
    "RoomLengthWidthUnits",
]

# Narrower select if AMPRE rejects optional columns.
ROOM_SELECT_CORE = [
    "ListingKey",
    "RoomType",
    "RoomLevel",
    "RoomLength",
    "RoomWidth",
    "RoomDimensions",
    "RoomDescription",
    "RoomLengthWidthUnits",
]


def _room_filter(listing_id: str) -> str:
    safe = listing_id.replace("'", "''")
    # RESO PropertyRooms is keyed by ListingKey (MLS number on TRREB/AMPRE).
    return f"ListingKey eq '{safe}'"


def fetch_ampre_rooms_for_listing_id(listing_id: str) -> list[dict[str, Any]]:
    filt = _room_filter(listing_id)
    try:
        return fetch_rooms_page(
            filter_expression=filt,
            select_fields=ROOM_SELECT_FIELDS,
            top=100,
            max_rows=200,
        )
    except AmpreClientError as exc:
        msg = str(exc).lower()
        if "400" not in msg and "bad request" not in msg and "select" not in msg:
            raise
        logger.warning(
            "AMPRE PropertyRooms extended $select rejected for %s; retrying core: %s",
            listing_id,
            exc,
        )
        return fetch_rooms_page(
            filter_expression=filt,
            select_fields=ROOM_SELECT_CORE,
            top=100,
            max_rows=200,
        )


def _normalized_rooms(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple] = set()
    for row in rows:
        room_type = safe_str(row.get("RoomType"))
        if not room_type:
            continue
        level = safe_str(row.get("RoomLevel")) or None
        length = safe_decimal(row.get("RoomLength"))
        width = safe_decimal(row.get("RoomWidth"))
        dims = safe_str(row.get("RoomDimensions")) or None
        desc = safe_str(row.get("RoomDescription")) or None
        units = safe_str(row.get("RoomLengthWidthUnits")) or "Meters"
        key = (room_type.lower(), (level or "").lower(), str(length), str(width), dims or "")
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "room_type": room_type,
                "room_level": level,
                "room_length": length,
                "room_width": width,
                "room_dimensions": dims,
                "room_description": desc,
                "room_length_width_units": units,
            }
        )
    return out


def replace_property_rooms(prop: Property, rooms: list[dict[str, Any]]) -> int:
    """Replace all Room rows for ``prop`` with the AMPRE payload."""
    with transaction.atomic():
        Room.objects.filter(property_id=prop.id).delete()
        rows = [
            Room(
                property=prop,
                room_type=room["room_type"],
                room_level=room.get("room_level"),
                room_length=room.get("room_length"),
                room_width=room.get("room_width"),
                room_dimensions=room.get("room_dimensions"),
                room_description=room.get("room_description"),
                room_length_width_units=room.get("room_length_width_units") or "Meters",
            )
            for room in rooms
        ]
        if rows:
            Room.objects.bulk_create(rows)
    return len(rows)


def refresh_property_rooms_from_ampre(
    prop: Property,
    *,
    only_if_empty: bool = True,
) -> int:
    """Fetch AMPRE PropertyRooms and persist Room rows.

    By default only fills when the listing has zero rooms so we never wipe a
    good DDF room set. Returns the number of rooms written.
    """
    if not is_trreb_property(prop):
        return 0
    if only_if_empty and prop.rooms.exists():
        return 0

    keys = _trreb_keys_for(prop)
    if not keys:
        return 0

    raw: list[dict[str, Any]] = []
    used_key = keys[0]
    for key in keys:
        try:
            raw = fetch_ampre_rooms_for_listing_id(key)
        except AmpreClientError as exc:
            logger.warning("AMPRE rooms fetch failed for %s: %s", key, exc)
            continue
        if raw:
            used_key = key
            break
    rooms = _normalized_rooms(raw)
    if not rooms:
        return 0

    written = replace_property_rooms(prop, rooms)
    logger.info("Wrote %s room row(s) for %s from AMPRE", written, used_key)
    return written
