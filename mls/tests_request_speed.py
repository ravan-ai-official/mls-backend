"""Work that used to run inside every request now runs at most once."""

from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings

from mls.models import Property
from mls.services import listing_refresh
from mls.services.background import run_in_background


class AmpreOverlayThrottleTests(TestCase):
    def setUp(self):
        cache.clear()
        # No office / garages etc.: looks like a thin DDF row on every view.
        self.prop = Property.objects.create(listing_key="X1", listing_id="W1234567", standard_status="Sold")

    def test_unforced_overlay_is_tried_once_per_window(self):
        with mock.patch.object(listing_refresh, "refresh_listing_from_ampre", return_value=None) as refresh:
            for _ in range(3):
                listing_refresh.maybe_refresh_stale_listing(self.prop)
        self.assertEqual(refresh.call_count, 1)

    def test_forced_overlay_always_runs(self):
        with mock.patch.object(listing_refresh, "refresh_listing_from_ampre", return_value=None) as refresh:
            listing_refresh.maybe_refresh_stale_listing(self.prop)
            listing_refresh.maybe_refresh_stale_listing(self.prop, force=True)
        self.assertEqual(refresh.call_count, 2)


class BackgroundWorkTests(TestCase):
    @override_settings(RUN_SIDE_WORK_INLINE=True)
    def test_errors_are_swallowed(self):
        calls = []

        def boom(value):
            calls.append(value)
            raise RuntimeError("CRM down")

        run_in_background(boom, 7)
        self.assertEqual(calls, [7])
