"""Run best-effort side work (CRM pushes) off the request thread.

A small shared pool, so a slow third party can't hold one of gunicorn's
request threads and a burst can't spawn unbounded threads. Work submitted
here must never be needed by the response, and must swallow its own errors.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.db import close_old_connections

logger = logging.getLogger(__name__)

_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="side-work")


def _run(fn, args, kwargs):
    close_old_connections()
    try:
        fn(*args, **kwargs)
    except Exception:  # noqa: BLE001 - best effort by contract
        logger.exception("background task %s failed", getattr(fn, "__name__", fn))
    finally:
        close_old_connections()


def run_in_background(fn, *args, **kwargs) -> None:
    """Queue ``fn(*args, **kwargs)``; runs inline when tasks are eager (tests)."""
    if getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False) or getattr(settings, "RUN_SIDE_WORK_INLINE", False):
        _run(fn, args, kwargs)
        return
    _pool.submit(_run, fn, args, kwargs)
