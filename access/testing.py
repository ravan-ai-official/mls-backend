"""Test helpers for code guarded by access permissions.

Studio access now comes from a StaffProfile, not ``is_staff`` / ``can_author``
alone. Tests that used ``create_user(..., is_staff=True)`` can give that user
a role with ``grant_role(user, "manager")`` or create one with ``make_staff``.
"""
from __future__ import annotations

from django.contrib.auth import get_user_model

from . import services


def grant_role(user, role="manager", *, granted=None, revoked=None):
    """Give ``user`` a Studio role (seeding default roles if needed).

    Returns a fresh copy of the user, so no stale permission cache is kept.
    It does not activate the account: ``User.is_active`` defaults to False
    and an inactive account has no permissions, so create test users with
    ``is_active=True`` (``make_staff`` does).
    """
    services.ensure_default_roles()
    if services.staff_profile(user) is not None:
        services.update_staff(user, role=role, granted=granted, revoked=revoked)
    else:
        services.add_staff(user, role, granted=granted, revoked=revoked)
    return get_user_model().objects.get(pk=user.pk)


def make_staff(email, role="manager", *, password="pw-123456789", **fields):
    """Create an active account holding ``role``."""
    fields.setdefault("is_active", True)
    user = get_user_model().objects.create_user(email=email, password=password, **fields)
    if services.staff_profile(user) is not None:  # superusers already get Owner
        if role == "owner":
            return get_user_model().objects.get(pk=user.pk)
    return grant_role(user, role)
