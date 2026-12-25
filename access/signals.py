"""Keep superusers on the Studio team as Owners."""
from __future__ import annotations

import logging

from django.db import transaction

logger = logging.getLogger(__name__)


def superuser_saved(sender, instance, raw=False, **kwargs):
    """A superuser saved without a StaffProfile gets the owner role.

    Covers ``createsuperuser`` and the Django admin, so no account can hold
    every permission without appearing on the team page.
    """
    if raw or not getattr(instance, "is_superuser", False):
        return
    try:
        with transaction.atomic():
            from .services import ensure_superuser_profile

            ensure_superuser_profile(instance)
    except Exception:
        logger.exception("Could not give superuser %s an owner profile", instance.pk)
