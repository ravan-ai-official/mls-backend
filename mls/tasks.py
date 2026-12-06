from celery import shared_task

from mls.services.newsletter_notifications import send_daily_listing_newsletters


@shared_task
def run_daily_listing_newsletters() -> dict:
    return send_daily_listing_newsletters()


@shared_task
def warm_sold_trends_cache() -> dict:
    from mls.views_market import warm_sold_trends

    return warm_sold_trends()


@shared_task
def run_saved_search_alerts() -> dict:
    from mls.services.saved_search_alerts import send_saved_search_alerts

    return send_saved_search_alerts()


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
            batch_size=int(os.environ.get("DDF_SYNC_BATCH_SIZE", "1000")),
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
