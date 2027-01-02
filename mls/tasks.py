from celery import shared_task
from celery.signals import worker_ready

from mls.services.newsletter_notifications import send_daily_listing_newsletters


@shared_task
def run_daily_listing_newsletters() -> dict:
    return send_daily_listing_newsletters()


@shared_task
def warm_sold_trends_cache() -> dict:
    from mls.views_market import warm_sold_trends

    return warm_sold_trends()


@shared_task
def warm_search_counts_cache() -> dict:
    from mls.services.listing_search import warm_search_counts

    return warm_search_counts()


@shared_task
def warm_listing_facets_cache() -> dict:
    from mls.services.listing_search import warm_listing_facets

    return warm_listing_facets()


@shared_task
def warm_catalog_stats_cache() -> dict:
    from mls.views_market import warm_catalog_stats

    return warm_catalog_stats()


# Nightly cap: the first run after deploy may meet thousands of unnamed agents;
# the rest are picked up the following nights.
AGENT_NAMES_NIGHTLY_LIMIT = 5000


@shared_task
def sync_listing_agent_names() -> dict:
    """Name agents new to active listings, for the Sponsored listings agent search."""
    from homepage.services.sponsored import sync_agent_names

    result: dict = {}

    def run() -> None:
        result.update(sync_agent_names(limit=AGENT_NAMES_NIGHTLY_LIMIT))

    outcome = _run_exclusive("sync_listing_agent_names", 60 * 60 * 2, run)
    return {**outcome, **result}


@shared_task
def sync_board_statuses(full: bool = False) -> dict:
    """TRREB's detailed status (New, Price Change, Sold Conditional...) onto
    active listings: hourly for recent changes, nightly in full."""
    from mls.services.board_status import sync_board_statuses as run_sync

    result: dict = {}

    def run() -> None:
        result.update(run_sync(full=full))

    outcome = _run_exclusive("sync_board_statuses", 2 * 60 * 60, run)
    return {**outcome, **result}


@shared_task
def run_saved_search_alerts() -> dict:
    from mls.services.saved_search_alerts import send_saved_search_alerts

    return send_saved_search_alerts()


# Every lock _run_exclusive takes. Kept here so a restarting worker can clear them.
EXCLUSIVE_LOCKS = (
    "sync_ddf_listing_cache",
    "refresh_ddf_open_houses",
    "reconcile_ddf_listings",
    "sync_ampre_inactive_listings",
    "sync_listing_agent_names",
    "sync_board_statuses",
)


@worker_ready.connect
def _clear_stale_task_locks(**_kwargs) -> None:
    """Drop locks left by a worker that was killed mid-task.

    The worker runs the solo pool, one task at a time, and production has a
    single worker: when it starts, nothing can be running. A run killed by
    the OOM killer never reaches ``finally``, so its lock used to block that
    task for its full timeout (3 hours for the DDF sync).
    """
    from django.core.cache import cache

    try:
        cache.delete_many([f"task-lock:{name}" for name in EXCLUSIVE_LOCKS])
    except Exception:  # never stop the worker from starting
        pass


def _run_exclusive(lock_name: str, timeout_seconds: int, fn) -> dict:
    """Skip a run while the previous one is still going.

    Hourly beats can overlap a long catch-up run (e.g. the first sync after
    an outage); two writers on the same rows waste the worker's 400 MB and
    race on bulk_update. The lock expires on its own if a worker dies.
    """
    from django.core.cache import cache

    key = f"task-lock:{lock_name}"
    if not cache.add(key, "1", timeout_seconds):
        return {"ok": False, "skipped": "previous run still in progress"}
    try:
        fn()
        return {"ok": True}
    finally:
        cache.delete(key)


@shared_task
def sync_ddf_listing_cache() -> dict:
    """Incremental DDF sync, resuming from the stored DDF watermark.

    Runs hourly via DDF_SYNC_BEAT_ENABLED=1. The old version fetched a fixed
    24h window in 10,000-row batches: one failed or OOM-killed run (the
    worker is capped at 400 MB) silently lost a day of changes, which is how
    the catalogue went stale. Now each run resumes from the newest DDF
    ModificationTimestamp a successful run stored, in small batches, then
    fills TRREB-only facts from AMPRE and refreshes open houses.
    """
    import os

    from django.core.management import call_command

    return _run_exclusive(
        "sync_ddf_listing_cache",
        3 * 60 * 60,
        lambda: call_command(
            "sync_ddf_properties",
            # 300, not 1000: a 1000-row batch plus its photos and AMPRE
            # enrichment pushed the 400 MB worker into the OOM killer.
            batch_size=int(os.environ.get("DDF_SYNC_BATCH_SIZE", "300")),
            # AMPRE has its own beat task (sync_ampre_inactive_listings).
            skip_ampre=True,
        ),
    )


@shared_task
def refresh_ddf_open_houses() -> dict:
    """Hourly open-house refresh, independent of the property sync."""
    from django.core.management import call_command

    return _run_exclusive(
        "refresh_ddf_open_houses",
        60 * 60,
        lambda: call_command("refresh_open_house_cache"),
    )


@shared_task
def reconcile_ddf_listings() -> dict:
    """Daily: stop advertising listings that have left the DDF feed."""
    from django.core.management import call_command

    return _run_exclusive(
        "reconcile_ddf_listings",
        3 * 60 * 60,
        lambda: call_command("reconcile_ddf_listings", apply=True),
    )


@shared_task
def sync_ampre_inactive_listings() -> dict:
    """Daily AMPRE sync of all statuses modified in the last 26 hours.

    Enable via AMPRE_CLOSED_BEAT_ENABLED=1. Uses ModificationTimestamp so
    both new sales and status edits are covered; the 2h overlap means a
    late or slow run does not leave a gap. Append-only, never deletes rows.
    """
    from django.core.management import call_command

    return _run_exclusive(
        "sync_ampre_inactive_listings",
        6 * 60 * 60,
        lambda: call_command(
            "sync_ampre_closed",
            window_hours=26,
            max_rows_per_city=5000,
        ),
    )


@shared_task(bind=True, max_retries=6)
def fetch_nearby_place_cell(self, key: str) -> dict:
    """Fetch one map cell of OpenStreetMap places a page view found missing.
    Overpass outages are usually short, so retry with backoff (2, 4, 8… min)."""
    from mls.services.nearby_amenities import fetch_cells
    from mls.services.overpass import OverpassUnavailable

    try:
        count = fetch_cells([key])
    except OverpassUnavailable as exc:
        raise self.retry(exc=exc, countdown=120 * 2 ** self.request.retries)
    return {"cell": key, "places": count}


@shared_task
def refresh_nearby_place_cells() -> dict:
    """Hourly: fill OpenStreetMap place cells for active listings and refresh
    the ones older than a month (mls/services/nearby_amenities.py)."""
    from mls.services.nearby_amenities import refresh_cells

    result: dict = {}

    def run() -> None:
        result.update(refresh_cells())

    outcome = _run_exclusive("refresh_nearby_place_cells", 60 * 60, run)
    return {**outcome, **result}
