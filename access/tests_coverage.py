"""Every Studio and admin-only route must be guarded by an access permission.

Walks the URL resolver. Every pattern whose route contains ``studio/``, plus
the known admin-only routes, must use a DRF view whose permissions include an
``access.permissions.AccessPermission`` subclass: ``ModulePermission``, a
``require(...)`` class, ``IsOwner``, ``StudioMember`` or another subclass.
Deprecated shims marked ``legacy_shim = True`` (``vlog.permissions.IsStaffUser``)
don't count: "any Studio member" is too coarse for a Studio screen.

A second test checks that every ``ModulePermission`` view names a module and
that each HTTP method it serves maps to a code in the catalogue (otherwise
everyone but the Owner would get a 403).
"""
from __future__ import annotations

from django.test import SimpleTestCase
from django.urls import URLPattern, URLResolver, get_resolver
from rest_framework import permissions as drf_permissions
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from access.catalogue import ALL_PERMISSIONS
from access.permissions import DEFAULT_METHOD_ACTIONS, AccessPermission, ModulePermission

STUDIO_MARKER = "studio/"
# Admin-only routes without "studio/" in them. Matched against the full route
# and the URL name (underscores read as hyphens).
ADMIN_ONLY_ROUTES = (
    "properties/upload-pre-conn/",
    "precon-properties/bulk-upload/",
    "fetch-properties",
    "vlog/manage",
    "vlog/team",
    "vlog/uploads",
)
METHODS = ("get", "post", "put", "patch", "delete")


def iter_routes(resolver=None, prefix=""):
    """(full route, URLPattern) for every pattern, recursively."""
    resolver = resolver or get_resolver()
    for pattern in resolver.url_patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from iter_routes(pattern, route)
        elif isinstance(pattern, URLPattern):
            yield route, pattern


def is_guarded_route(route: str, name: str | None) -> bool:
    if STUDIO_MARKER in route:
        return True
    haystack = f"{route} {(name or '').replace('_', '-')}"
    return any(marker in haystack for marker in ADMIN_ONLY_ROUTES)


def view_class_of(callback):
    return getattr(callback, "view_class", None) or getattr(callback, "cls", None)


def handled_methods(view_class) -> list[str]:
    return [m for m in METHODS if callable(getattr(view_class, m, None))]


def _is_access(cls) -> bool:
    return (
        isinstance(cls, type)
        and issubclass(cls, AccessPermission)
        and not getattr(cls, "legacy_shim", False)
    )


def guards(perm) -> bool:
    """True if a permission class/instance (or a DRF &, |, ~ composition) enforces access."""
    # Compositions: classes are OperandHolder / SingleOperandHolder, instances AND / OR / NOT.
    operator = getattr(perm, "operator_class", None)
    if operator is not None:
        if operator is drf_permissions.NOT:
            return False
        left, right = perm.op1_class, getattr(perm, "op2_class", None)
        if operator is drf_permissions.OR:
            return guards(left) and guards(right)
        return guards(left) or guards(right)
    if isinstance(perm, drf_permissions.OR):
        return guards(perm.op1) and guards(perm.op2)
    if isinstance(perm, drf_permissions.AND):
        return guards(perm.op1) or guards(perm.op2)
    if isinstance(perm, drf_permissions.NOT):
        return False
    cls = perm if isinstance(perm, type) else type(perm)
    return _is_access(cls)


def overrides_get_permissions(view_class) -> bool:
    return view_class.get_permissions is not APIView.get_permissions


def permissions_for(view_class, callback, method: str):
    """Permission instances the view would use for ``method``.

    Calls ``get_permissions()`` (which covers overrides and the
    ``method_permissions`` dict pattern) on a view set up with a dummy request.
    """
    view = view_class(**getattr(callback, "initkwargs", {}) or {})
    raw = getattr(APIRequestFactory(), method)("/coverage-probe/")
    view.args, view.kwargs = (), {}
    view.format_kwarg = None
    view.request = view.initialize_request(raw)
    view.headers = {}
    return list(view.get_permissions())


def access_problems(view_class, callback) -> list[str]:
    """Why the view is not guarded (empty if it is)."""
    if not (isinstance(view_class, type) and issubclass(view_class, APIView)):
        return ["not a DRF APIView (no permission classes to check)"]
    methods = handled_methods(view_class)
    if not overrides_get_permissions(view_class):
        classes = list(view_class.permission_classes or [])
        if not any(guards(c) for c in classes):
            names = ", ".join(getattr(c, "__name__", type(c).__name__) for c in classes) or "none"
            return [f"permission_classes = [{names}]"]
        return []
    problems = []
    for method in methods or ["get"]:
        try:
            perms = permissions_for(view_class, callback, method)
        except Exception as exc:  # noqa: BLE001 - report, don't crash the walk
            problems.append(f"{method.upper()}: get_permissions() failed ({type(exc).__name__}: {exc})")
            continue
        if not any(guards(p) for p in perms):
            names = ", ".join(type(p).__name__ for p in perms) or "none"
            problems.append(f"{method.upper()}: get_permissions() -> [{names}]")
    return problems


def guarded_views():
    """(route, url name, view class, callback) for every route the test covers."""
    seen = set()
    for route, pattern in iter_routes():
        if not is_guarded_route(route, pattern.name):
            continue
        callback = pattern.callback
        key = (route, id(callback))
        if key in seen:
            continue
        seen.add(key)
        yield route, pattern.name, view_class_of(callback), callback


def describe(route, name, view_class, callback) -> str:
    label = getattr(view_class, "__qualname__", None) or getattr(callback, "__qualname__", repr(callback))
    module = getattr(view_class, "__module__", None) or getattr(callback, "__module__", "?")
    return f"/{route}  ->  {module}.{label}" + (f"  (name={name})" if name else "")


def _module_permission_classes(view_class):
    return [
        c for c in (view_class.permission_classes or [])
        if isinstance(c, type) and issubclass(c, ModulePermission)
        # Subclasses that compute their own codes (e.g. CanAuthorPosts) don't read access_module.
        and c.required_codes is ModulePermission.required_codes
    ]


class StudioRouteCoverageTests(SimpleTestCase):
    def test_the_walk_finds_studio_routes(self):
        routes = [route for route, *_ in guarded_views()]
        self.assertTrue(any("api/home/studio/" in r for r in routes), routes)
        self.assertTrue(any("api/vlog/team/" in r for r in routes), routes)

    def test_every_studio_and_admin_route_uses_an_access_permission(self):
        offenders = []
        for route, name, view_class, callback in guarded_views():
            problems = access_problems(view_class, callback)
            if problems:
                offenders.append(f"{describe(route, name, view_class, callback)}: {'; '.join(problems)}")
        if offenders:
            self.fail(
                f"{len(offenders)} Studio/admin route(s) are not guarded by an access permission "
                "(use ModulePermission + access_module, or require(...)):\n  "
                + "\n  ".join(sorted(offenders))
            )

    def test_module_permission_views_map_to_catalogue_codes(self):
        offenders = []
        for route, name, view_class, callback in guarded_views():
            if not (isinstance(view_class, type) and issubclass(view_class, APIView)):
                continue
            if not _module_permission_classes(view_class):
                continue
            if callable(getattr(view_class, "get_required_permissions", None)):
                continue  # computed per request
            module = getattr(view_class, "access_module", None)
            label = describe(route, name, view_class, callback)
            if not module:
                offenders.append(f"{label}: ModulePermission without access_module")
                continue
            actions = dict(DEFAULT_METHOD_ACTIONS)
            for method, action in (getattr(view_class, "access_actions", None) or {}).items():
                actions[str(method).upper()] = action
            for method in handled_methods(view_class):
                action = actions.get(method.upper())
                values = action if isinstance(action, (list, tuple)) else [action]
                codes = [v if v and "." in v else f"{module}.{v}" for v in values]
                unknown = [c for c in codes if c not in ALL_PERMISSIONS]
                if unknown:
                    offenders.append(f"{label}: {method.upper()} needs {', '.join(unknown)} (not in the catalogue)")
        if offenders:
            self.fail(
                "ModulePermission views asking for codes the catalogue doesn't have "
                "(only the Owner could use them; map the method in access_actions):\n  "
                + "\n  ".join(sorted(offenders))
            )


class GuardsHelperTests(SimpleTestCase):
    """The checker itself: what counts as guarded."""

    def test_access_classes_count_and_plain_drf_classes_do_not(self):
        from access.permissions import IsOwner, StudioMember, require

        self.assertTrue(guards(ModulePermission))
        self.assertTrue(guards(require("blog.view")))
        self.assertTrue(guards(IsOwner))
        self.assertTrue(guards(StudioMember))
        self.assertFalse(guards(drf_permissions.IsAdminUser))
        self.assertFalse(guards(drf_permissions.AllowAny))
        self.assertFalse(guards(drf_permissions.IsAuthenticated))

    def test_legacy_shims_do_not_count(self):
        from vlog.permissions import IsStaffUser

        self.assertFalse(guards(IsStaffUser))

    def test_compositions(self):
        self.assertTrue(guards(ModulePermission & drf_permissions.IsAuthenticated))
        self.assertFalse(guards(ModulePermission | drf_permissions.AllowAny))
        self.assertTrue(guards(ModulePermission | ModulePermission))
        self.assertFalse(guards(~ModulePermission))

    def test_admin_only_routes_match_by_route_or_name(self):
        self.assertTrue(is_guarded_route("api/mls/properties/", "fetch_properties"))
        self.assertTrue(is_guarded_route("api/vlog/manage/<slug:slug>/", "vlog-manage-detail"))
        self.assertTrue(is_guarded_route("api/home/studio/news/", "studio-news"))
        self.assertFalse(is_guarded_route("api/vlog/<slug:slug>/", "vlog-detail"))
