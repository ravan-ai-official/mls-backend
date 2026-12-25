"""JSON shapes for /api/access/ (see RBAC_SPEC.md section 4)."""
from __future__ import annotations

from .catalogue import ALL_PERMISSIONS
from .permissions import effective_permissions, holds_owner_role


def _iso(value):
    return value.isoformat() if value is not None else None


def role_ref(role):
    if role is None:
        return None
    return {"key": role.key, "name": role.name}


def role_data(role, member_count=None):
    if member_count is None:
        member_count = getattr(role, "member_count", None)
        if member_count is None:
            member_count = role.members.count()
    return {
        "key": role.key,
        "name": role.name,
        "description": role.description,
        "permissions": sorted(ALL_PERMISSIONS) if role.is_owner else sorted(role.permissions or []),
        "is_owner": role.is_owner,
        "is_system": role.is_system,
        "member_count": member_count,
        "updated_at": _iso(role.updated_at),
    }


def member_data(profile, *, with_permissions=False):
    from .mfa import device_enrolled

    user = profile.user
    perms = effective_permissions(user)
    data = {
        "id": user.pk,
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "role": role_ref(profile.role),
        "granted": sorted(profile.granted or []),
        "revoked": sorted(profile.revoked or []),
        "is_owner": holds_owner_role(user),
        "is_suspended": user.suspended_at is not None,
        "suspended_at": _iso(user.suspended_at),
        "suspension_reason": user.suspension_reason,
        "last_login": _iso(user.last_login),
        "date_joined": _iso(user.date_joined),
        "permissions_count": len(perms),
        "mfa_enrolled": device_enrolled(user),
    }
    if with_permissions:
        data["permissions"] = sorted(perms)
    return data


def account_data(user):
    return {
        "id": user.pk,
        "email": user.email,
        "is_suspended": user.suspended_at is not None,
        "suspended_at": _iso(user.suspended_at),
        "suspension_reason": user.suspension_reason,
    }


ENTRY_FIELDS = (
    "id", "created_at", "actor_id", "actor_email", "actor_role", "action", "module",
    "target_type", "target_id", "target_repr", "changes", "metadata", "ip",
    "user_agent", "outcome",
)


def entry_data(entry):
    data = {name: getattr(entry, name) for name in ENTRY_FIELDS}
    data["created_at"] = _iso(entry.created_at)
    return data


def login_event_data(event):
    return {
        "id": event.pk,
        "created_at": _iso(event.created_at),
        "email": event.email,
        "ip": event.ip,
        "user_agent": event.user_agent,
        "method": event.method,
        "outcome": event.outcome,
        "mfa": event.mfa,
    }
