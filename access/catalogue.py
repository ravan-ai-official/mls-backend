"""The Studio permission catalogue: every module, action and default role.

A permission code is ``"<module>.<action>"``, e.g. ``"precon.publish"``.
``roles`` is deliberately not a module: creating or changing roles and
assigning per-person overrides is hard-coded to the Owner (``is_owner``).

This file is the single source of truth. The frontend reads it through
``GET /api/access/catalogue/`` and the data migration seeds ``DEFAULT_ROLES``.
"""
from __future__ import annotations

from collections.abc import Iterable

# --------------------------------------------------------------------------
# Actions
# --------------------------------------------------------------------------

ACTION_KEYS = (
    "view",
    "add",
    "edit",
    "publish",
    "unpublish",
    "archive",
    "delete",
    "export",
    "permanent_delete",
)

# Phase 2 will require re-authentication for these.
SENSITIVE_ACTIONS = frozenset({"export", "permanent_delete"})

_ACTION_TEXT = {
    "view": ("View", "See records and screens in this area."),
    "add": ("Add", "Create new records."),
    "edit": ("Edit", "Change existing records."),
    "publish": ("Publish", "Make records live on the website, or approve them."),
    "unpublish": ("Unpublish", "Take live records off the website, or hide them."),
    "archive": ("Archive", "Archive records, and restore them from the archive."),
    "delete": ("Delete", "Delete records."),
    "export": ("Export", "Download records, e.g. as CSV."),
    "permanent_delete": ("Permanently delete", "Erase records for good, with no way back."),
}

# How an action reads inside a sentence ("You don't have permission to ...").
ACTION_VERBS = {
    "view": "view",
    "add": "add",
    "edit": "edit",
    "publish": "publish",
    "unpublish": "unpublish",
    "archive": "archive",
    "delete": "delete",
    "export": "export",
    "permanent_delete": "permanently delete",
}

ACTIONS = [
    {
        "key": key,
        "label": _ACTION_TEXT[key][0],
        "description": _ACTION_TEXT[key][1],
        "sensitive": key in SENSITIVE_ACTIONS,
    }
    for key in ACTION_KEYS
]

# --------------------------------------------------------------------------
# Modules
# --------------------------------------------------------------------------

_ALL = ACTION_KEYS

_MODULE_ROWS = (
    # key, label, description, actions
    ("dashboard", "Dashboard & analytics",
     "The Studio dashboard, activity reports and analytics.",
     ("view", "export")),
    ("listings", "MLS listings & curation",
     "Featured, high return and homepage rail pins.",
     ("view", "edit", "publish", "unpublish")),
    ("precon", "Pre-construction projects & builders",
     "Pre-construction projects, builders, assets and bulk uploads.",
     _ALL),
    ("submissions", "Listing submissions, assignments & withdrawals",
     "The submissions queue, decisions, assignments and withdrawals.",
     _ALL),
    ("site_content", "Website pages, sections & banners",
     "Website pages, sections, banners, revisions and keywords.",
     ("view", "edit", "publish", "unpublish")),
    ("blog", "Blog posts & categories",
     "Blog posts and their categories.",
     _ALL),
    ("news", "News feed & sources",
     "News articles and the sources they come from.",
     ("view", "add", "edit", "publish", "unpublish", "archive", "delete")),
    ("resources", "Resources & research",
     "Resources, guides and research articles.",
     _ALL),
    ("promotions", "Partners, incentives & sponsored",
     "Partners, incentives and sponsored brokerages and agents.",
     _ALL),
    ("media", "Images & media library",
     "Site and community images, uploads and the media library.",
     ("view", "add", "edit", "delete", "permanent_delete")),
    ("customers", "Customer accounts",
     "Customer accounts, profiles and activity timelines.",
     ("view", "edit", "delete", "export", "permanent_delete")),
    ("enquiries", "Enquiries & leads",
     "Enquiries and leads sent through the website.",
     ("view", "add", "edit", "archive", "delete", "export", "permanent_delete")),
    ("subscribers", "Newsletter subscribers",
     "Newsletter and alert subscribers.",
     ("view", "export", "delete")),
    ("integrations", "Integrations, APIs & technical settings",
     "Connections to outside services, API keys and technical settings.",
     ("view", "edit")),
    ("team", "Staff accounts",
     "Studio staff accounts and the roles they hold.",
     ("view", "add", "edit", "delete")),
    ("audit", "Audit log & activity",
     "The tamper-evident audit log of every sign-in and change.",
     ("view", "export")),
    ("security", "Security settings",
     "Sign-in and account security settings.",
     ("view", "edit")),
    ("backups", "Backups",
     "Database backups and restores.",
     ("view", "add")),

)

MODULES = [
    {
        "key": key,
        "label": label,
        "description": description,
        # Keep the catalogue's action order whatever order the row lists.
        "actions": [a for a in ACTION_KEYS if a in actions],
    }
    for key, label, description, actions in _MODULE_ROWS
]

MODULES_BY_KEY = {m["key"]: m for m in MODULES}
MODULE_KEYS = tuple(m["key"] for m in MODULES)

ALL_PERMISSIONS = frozenset(
    f"{m['key']}.{action}" for m in MODULES for action in m["actions"]
)


def _ordered(codes: Iterable[str]) -> list[str]:
    return sorted(set(codes))


def validate_permissions(codes) -> list[str]:
    """Check codes against the catalogue; return them sorted and de-duplicated.

    Raises ``ValueError`` naming every unknown code (or if ``codes`` is not a
    list of strings).
    """
    if codes is None:
        return []
    if isinstance(codes, (str, bytes)) or not isinstance(codes, Iterable):
        raise ValueError("Permissions must be a list of permission codes.")
    codes = list(codes)
    unknown = sorted({str(c) for c in codes if not isinstance(c, str) or c not in ALL_PERMISSIONS})
    if unknown:
        raise ValueError("Unknown permission codes: " + ", ".join(unknown))
    return _ordered(codes)


def module_label(module: str) -> str:
    row = MODULES_BY_KEY.get(module)
    return row["label"] if row else module


def describe(code: str) -> str:
    """'precon.publish' -> 'publish Pre-construction projects & builders'."""
    module, _, action = code.partition(".")
    return f"{ACTION_VERBS.get(action, action.replace('_', ' '))} {module_label(module)}"


# --------------------------------------------------------------------------
# Default roles (seeded by access/migrations/0003_seed_default_roles.py)
# --------------------------------------------------------------------------

CONTENT_MODULES = ("precon", "submissions", "site_content", "blog", "news", "resources", "promotions", "media")
MARKETING_MODULES = ("site_content", "blog", "news", "resources", "promotions", "media")


def _grant(modules: Iterable[str], actions: Iterable[str]) -> set[str]:
    """Every ``module.action`` pair the module supports."""
    actions = tuple(actions)
    out = set()
    for module in modules:
        supported = MODULES_BY_KEY[module]["actions"]
        out.update(f"{module}.{a}" for a in actions if a in supported)
    return out


_EDITORIAL = ("view", "add", "edit", "publish", "unpublish", "archive")

DEFAULT_ROLES = [
    {
        "key": "owner",
        "name": "Owner",
        "description": "Full access. Manages roles, permissions, security, audit logs and backups.",
        "is_owner": True,
        # Computed, never stored: the owner always has every permission.
        "permissions": [],
    },
    {
        "key": "manager",
        "name": "Manager / Administrator",
        "description": (
            "Runs day-to-day Studio work: all content, listings, customers, enquiries and the team. "
            "No exports, permanent deletes, audit, security or backups."
        ),
        "is_owner": False,
        "permissions": _ordered(
            _grant(CONTENT_MODULES, _EDITORIAL + ("delete",))
            | _grant(["listings"], ("view", "edit", "publish", "unpublish"))
            | _grant(["customers"], ("view", "edit"))
            | _grant(["enquiries"], ("view", "add", "edit", "archive", "delete"))
            | _grant(["subscribers"], ("view",))
            | _grant(["team"], ("view", "add", "edit", "delete"))
            | _grant(["dashboard", "integrations"], ("view",))
        ),
    },
    {
        "key": "marketing",
        "name": "Marketing Manager",
        "description": "Creates and publishes website content, blog posts, news, resources and promotions. No deleting.",
        "is_owner": False,
        "permissions": _ordered(
            _grant(MARKETING_MODULES, _EDITORIAL)
            | _grant(["dashboard"], ("view",))
        ),
    },
    {
        "key": "listing_data",
        "name": "Listing / Data Manager",
        "description": "Curates MLS listings, pre-construction projects and listing submissions.",
        "is_owner": False,
        "permissions": _ordered(
            _grant(["listings"], ("view", "edit", "publish", "unpublish"))
            | _grant(["precon"], _EDITORIAL)
            | _grant(["submissions"], ("view", "edit", "publish", "unpublish", "archive"))
            | _grant(["media"], ("view", "add"))
            | _grant(["dashboard"], ("view",))
        ),
    },
    {
        "key": "support",
        "name": "Customer Support",
        "description": "Answers enquiries and looks up customer accounts.",
        "is_owner": False,
        "permissions": _ordered(
            _grant(["enquiries"], ("view", "edit"))
            | _grant(["customers", "dashboard"], ("view",))
        ),
    },
    {
        "key": "analyst",
        "name": "Analyst / Viewer",
        "description": "Read-only access to the dashboard, listings and content.",
        "is_owner": False,
        "permissions": _ordered(
            _grant(
                ["dashboard", "listings", "precon", "submissions", "blog", "news", "resources", "promotions"],
                ("view",),
            )
        ),
    },
    {
        "key": "developer",
        "name": "Developer / Technical Administrator",
        "description": (
            "Maintains integrations and technical settings, and reads the audit log."
        ),
        "is_owner": False,
        "permissions": _ordered(
            _grant(["integrations"], ("view", "edit"))
            | _grant(["dashboard", "audit"], ("view",))
        ),
    },
]

DEFAULT_ROLE_KEYS = tuple(r["key"] for r in DEFAULT_ROLES)
OWNER_ROLE_KEY = "owner"
MANAGER_ROLE_KEY = "manager"
# Roles a non-owner can never hand out, nor change a holder of.
PROTECTED_ROLE_KEYS = frozenset({OWNER_ROLE_KEY, MANAGER_ROLE_KEY})
