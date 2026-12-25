"""Permissions for the Blog Studio, on top of Studio roles (``access`` app).

Studio access comes from the person's role (a ``StaffProfile``), not from
``is_staff`` or ``can_author``. New views should use
``access.permissions.ModulePermission`` with ``access_module`` (or
``require(...)``) directly. The class names below stay importable for older
code and are re-implemented on ``access.permissions``:

- ``CanAuthorPosts``: blog permission by request method (GET blog.view,
  POST blog.add, PUT/PATCH blog.edit, DELETE blog.delete). Publishing a post
  also needs ``blog.publish``; the views check that.
- ``CanAuthorPostsOrReadOnly``: anyone may read, writes as ``CanAuthorPosts``.
- ``ModulePermissionOrReadOnly``: anyone may read, writes need
  ``<view.access_module>.<action>``.
- ``IsStaffUser``: deprecated. Any Studio member. Too coarse for a Studio
  endpoint, so ``access/tests_coverage.py`` does not accept it.
"""
from rest_framework.permissions import SAFE_METHODS

from access.permissions import DEFAULT_METHOD_ACTIONS, ModulePermission, StudioMember


class CanAuthorPosts(ModulePermission):
    """Blog posts: the request method picks the ``blog.*`` permission."""

    message = "You don't have access to the Blog Studio."
    module = "blog"

    def required_codes(self, request, view):
        method = (request.method or "").upper()
        action = DEFAULT_METHOD_ACTIONS.get(method)
        if action is None:
            return [f"{self.module}.__unmapped_{method.lower()}"]
        return [f"{self.module}.{action}"]


class CanAuthorPostsOrReadOnly(CanAuthorPosts):
    """Public reads; writes need the matching ``blog.*`` permission.

    Used for categories, whose list feeds the public blog filter chips.
    """

    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return super().has_permission(request, view)


class ModulePermissionOrReadOnly(ModulePermission):
    """Public reads; writes need ``<view.access_module>.<action>``."""

    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return super().has_permission(request, view)


class IsStaffUser(StudioMember):
    """Deprecated: anyone holding at least one Studio permission.

    Kept so older imports keep working. Use ``ModulePermission`` with the
    view's ``access_module`` instead: "any Studio member" would let, say, a
    Customer Support member reach every screen guarded by this class.
    """

    legacy_shim = True
    message = "You don't have access to the Studio."
