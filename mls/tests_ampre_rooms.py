from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from mls.models import Property, Room
from mls.services.ampre_rooms import (
    _normalized_rooms,
    refresh_property_rooms_from_ampre,
    replace_property_rooms,
)


AMPRE_ROOMS = [
    {
        "ListingKey": "W14235618",
        "RoomKey": "1",
        "RoomType": "Living",
        "RoomLevel": "Main",
        "RoomLength": 5.4,
        "RoomWidth": 3.6,
        "RoomDimensions": "5.40 x 3.60",
        "RoomDescription": "Hardwood",
        "RoomLengthWidthUnits": "Meters",
        "RoomOrder": 1,
    },
    {
        "ListingKey": "W14235618",
        "RoomKey": "2",
        "RoomType": "Kitchen",
        "RoomLevel": "Main",
        "RoomLength": 3.2,
        "RoomWidth": 2.8,
        "RoomDimensions": None,
        "RoomDescription": None,
        "RoomLengthWidthUnits": "Meters",
        "RoomOrder": 2,
    },
    {
        "ListingKey": "W14235618",
        "RoomKey": "3",
        "RoomType": "",
        "RoomLevel": "Main",
        "RoomLength": 1,
        "RoomWidth": 1,
        "RoomOrder": 3,
    },
]


class AmpreRoomsNormalizeTests(SimpleTestCase):
    def test_drops_empty_types_and_sorts(self):
        rows = _normalized_rooms(AMPRE_ROOMS)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["room_type"], "Living")
        self.assertEqual(rows[0]["room_length"], Decimal("5.4"))
        self.assertEqual(rows[1]["room_type"], "Kitchen")


class AmpreRoomsPersistTests(TestCase):
    def setUp(self):
        self.prop = Property.objects.create(
            listing_key="W14235618",
            listing_id="W14235618",
            category_type=Property.DDF,
            standard_status="Active",
        )

    def test_replace_writes_room_rows(self):
        written = replace_property_rooms(self.prop, _normalized_rooms(AMPRE_ROOMS))
        self.assertEqual(written, 2)
        self.assertEqual(self.prop.rooms.count(), 2)
        living = self.prop.rooms.get(room_type="Living")
        self.assertEqual(living.room_level, "Main")
        self.assertEqual(living.room_length, Decimal("5.4"))

    @patch(
        "mls.services.ampre_rooms.fetch_ampre_rooms_for_listing_id",
        return_value=AMPRE_ROOMS,
    )
    def test_refresh_only_if_empty(self, _fetch):
        Room.objects.create(
            property=self.prop,
            room_type="Existing",
            room_level="Main",
        )
        self.assertEqual(
            refresh_property_rooms_from_ampre(self.prop, only_if_empty=True),
            0,
        )
        self.assertEqual(self.prop.rooms.count(), 1)

        written = refresh_property_rooms_from_ampre(self.prop, only_if_empty=False)
        self.assertEqual(written, 2)
        self.assertEqual(self.prop.rooms.count(), 2)
        self.assertFalse(self.prop.rooms.filter(room_type="Existing").exists())
