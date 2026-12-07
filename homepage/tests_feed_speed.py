"""Repeat-sale rails must answer inside the site's request timeout.

AMPRE closed history takes 15-25 s a city and each AMPRE photo lookup about
2 s, so the rails resolve photos lazily and never wait on a live pull.
"""

import threading
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from homepage.services import feeds

# Never touch a configured Redis: setUp clears the cache.
LOCAL_CACHE = override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "feed-speed-tests"}}
)


def _row(key: str) -> dict:
    return {
        "listing_key": key,
        "address": f"{key} Main St",
        "city": "Brampton",
        "close_price": 900000,
        "close_date": "2026-11-01",
        "previous_close_price": 800000,
        "previous_close_date": "2025-06-01",
        "gain_amount": 100000,
        "image_url": None,
    }


@LOCAL_CACHE
class RankWithPhotosTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_stops_once_limit_is_filled(self):
        rows = [_row(f"K{i}") for i in range(40)]
        seen: list[str] = []

        def attach(batch, deadline=None):
            seen.extend(row["listing_key"] for row in batch)
            return [{**row, "image_url": "https://img.example/a.jpg"} for row in batch]

        with mock.patch.object(feeds, "_attach_sold_below_photos", side_effect=attach):
            ranked, finished = feeds._rank_with_photos(rows, 3, feeds._is_complete_profitable_row)

        self.assertEqual([row["listing_key"] for row in ranked], ["K0", "K1", "K2"])
        self.assertTrue(finished)
        # One small batch, not all 40 candidates.
        self.assertLessEqual(len(seen), 5)

    def test_skips_rows_without_photos(self):
        rows = [_row(f"K{i}") for i in range(6)]

        def attach(batch, deadline=None):
            return [
                {**row, "image_url": "https://img.example/a.jpg" if row["listing_key"] in {"K1", "K4"} else None}
                for row in batch
            ]

        with mock.patch.object(feeds, "_attach_sold_below_photos", side_effect=attach):
            ranked, _ = feeds._rank_with_photos(rows, 2, feeds._is_complete_profitable_row)

        self.assertEqual([row["listing_key"] for row in ranked], ["K1", "K4"])


@LOCAL_CACHE
class AmprePhotoCacheTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_caches_hits_and_misses(self):
        calls: list[str] = []

        def fetch(key):
            calls.append(key)
            return [{"MediaURL": f"https://img.example/{key}.jpg"}] if key != "NONE" else []

        with mock.patch.object(feeds, "_ampre_batch_primary_photos", return_value={}), mock.patch(
            "mls.services.ampre_media.fetch_ampre_photos_for_listing_id", side_effect=fetch
        ):
            first = feeds._ampre_primary_photos(["A", "B", "NONE"])
            second = feeds._ampre_primary_photos(["A", "B", "NONE"])

        self.assertEqual(first, {"A": "https://img.example/A.jpg", "B": "https://img.example/B.jpg"})
        self.assertEqual(second, first)
        self.assertEqual(sorted(calls), ["A", "B", "NONE"])  # second call served from cache

    def test_batch_first_then_singles_for_misses(self):
        with mock.patch.object(
            feeds, "_ampre_batch_primary_photos", return_value={"A": "https://img.example/A.jpg"}
        ) as batch, mock.patch(
            "mls.services.ampre_media.fetch_ampre_photos_for_listing_id",
            return_value=[{"MediaURL": "https://img.example/B.jpg"}],
        ) as single:
            out = feeds._ampre_primary_photos(["A", "B"])
        batch.assert_called_once_with(["A", "B"])
        single.assert_called_once_with("B")
        self.assertEqual(out, {"A": "https://img.example/A.jpg", "B": "https://img.example/B.jpg"})

    def test_expired_deadline_uses_cache_only(self):
        cache.set(feeds._ampre_photo_cache_key("A"), "https://img.example/A.jpg", 60)
        with mock.patch.object(feeds, "_ampre_batch_primary_photos") as batch, mock.patch(
            "mls.services.ampre_media.fetch_ampre_photos_for_listing_id"
        ) as fetch:
            out = feeds._ampre_primary_photos(["A", "B"], deadline=0)
        batch.assert_not_called()
        fetch.assert_not_called()
        self.assertEqual(out, {"A": "https://img.example/A.jpg"})


@LOCAL_CACHE
class CachedInBackgroundTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_returns_default_then_cached_value(self):
        built = threading.Event()

        def build():
            built.set()
            return ["row"]

        self.assertEqual(feeds._cached_in_background("test:bg", 60, build, []), [])
        self.assertTrue(built.wait(5))
        for _ in range(50):
            if cache.get("test:bg") is not None:
                break
            threading.Event().wait(0.02)
        self.assertEqual(feeds._cached_in_background("test:bg", 60, build, []), ["row"])


@LOCAL_CACHE
class RepeatSaleFeedTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def _feed(self, table_rows, live_rows=(), pins=()):
        with mock.patch.object(
            feeds, "_attach_sold_below_photos",
            side_effect=lambda rows, deadline=None: [{**r, "image_url": "https://img.example/a.jpg"} for r in rows],
        ), mock.patch.object(feeds, "rail_pin_rows", return_value=list(pins)), mock.patch.object(
            feeds, "_with_brokerage_rows", side_effect=lambda rows: rows
        ):
            live = mock.Mock(return_value=list(live_rows))
            payload = feeds._repeat_sale_feed(
                rail="profitable",
                limit=3,
                preferred=[],
                from_table=lambda limit, cities: (list(table_rows), "2026-12-01T00:00:00"),
                from_local=lambda limit, cities: [],
                from_ampre=live,
                is_complete=feeds._is_complete_profitable_row,
            )
        return payload, live

    def test_full_table_skips_live_pull(self):
        payload, live = self._feed([_row(f"T{i}") for i in range(5)])
        live.assert_not_called()
        self.assertEqual([r["listing_key"] for r in payload["results"]], ["T0", "T1", "T2"])

    def test_short_table_uses_whatever_live_has_cached(self):
        payload, live = self._feed([_row("T0")], live_rows=[_row("L1"), _row("L2")])
        live.assert_called_once()
        self.assertEqual([r["listing_key"] for r in payload["results"]], ["T0", "L1", "L2"])

    def test_pins_lead(self):
        payload, _ = self._feed([_row(f"T{i}") for i in range(5)], pins=[_row("P1")])
        self.assertEqual([r["listing_key"] for r in payload["results"]], ["P1", "T0", "T1"])
        self.assertEqual(payload["pinned_count"], 1)

    def test_city_with_no_repeat_sales_falls_back_to_the_whole_gta(self):
        # e.g. an IP city outside the GTA: rows exist only for Brampton.
        def table(limit, cities):
            rows = [_row(f"T{i}") for i in range(5)]
            if cities:
                rows = [r for r in rows if r["city"].lower() in {c.lower() for c in cities}]
            return rows, "2026-12-01T00:00:00"

        with mock.patch.object(
            feeds, "_attach_sold_below_photos",
            side_effect=lambda rows, deadline=None: [{**r, "image_url": "https://img.example/a.jpg"} for r in rows],
        ), mock.patch.object(feeds, "rail_pin_rows", return_value=[]), mock.patch.object(
            feeds, "_with_brokerage_rows", side_effect=lambda rows: rows
        ):
            payload = feeds._repeat_sale_feed(
                rail="profitable",
                limit=3,
                preferred=["Dehradun"],
                from_table=table,
                from_local=lambda limit, cities: [],
                from_ampre=lambda limit, cities: [],
                is_complete=feeds._is_complete_profitable_row,
            )
        self.assertEqual([r["listing_key"] for r in payload["results"]], ["T0", "T1", "T2"])
        self.assertEqual(payload["cities"], [])
