"""Permission checks the homepage Studio views share.

The view's ``ModulePermission`` covers the HTTP method (POST add, PATCH edit
...). Making a record live or taking it down is decided by the request body,
so the views call these helpers before saving.
"""
from __future__ import annotations

from access.permissions import check


def check_live_change(request, module: str, was_live: bool, live) -> None:
    """Going live needs ``<module>.publish``; coming down needs ``<module>.unpublish``.

    ``live`` is None when the request does not touch the state.
    """
    if live is None or bool(live) == bool(was_live):
        return
    check(request, f"{module}.publish" if live else f"{module}.unpublish")


def check_active_change(request, module: str, instance, validated_data: dict) -> None:
    """An ``is_active`` toggle (or creating an active record) in a serializer save."""
    if instance is None:
        # A new record is live unless it is created inactive (model default True).
        check_live_change(request, module, False, validated_data.get("is_active", True))
    elif "is_active" in validated_data:
        check_live_change(request, module, instance.is_active, validated_data["is_active"])


def check_hidden_change(request, module: str, was_hidden: bool, hidden) -> None:
    """Hiding needs ``<module>.unpublish``; showing again needs ``<module>.publish``."""
    if hidden is None:
        return
    check_live_change(request, module, not was_hidden, not hidden)
