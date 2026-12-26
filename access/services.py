"""Changing who has Studio access. Every change here is audited.

Use these helpers rather than touching StaffProfile / User flags directly:
they keep ``is_staff`` (and ``is_superuser`` for the owner role) in step with
the profile, enforce the staff-management rules and record audit entries.

Pass ``actor`` (the signed-in user making the change) to apply the rules for
non-owners; ``actor=None`` means a trusted internal caller. Rule breaches
raise ``StaffRuleError`` carrying the HTTP status to answer with.
Permission codes (team.add etc.) are checked by the view's permission
classes, not here.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .audit import record
from .catalogue import DEFAULT_ROLES, OWNER_ROLE_KEY, PROTECTED_ROLE_KEYS, validate_permissions
from .models import Role, StaffProfile
from .permissions import clear_cache, holds_owner_role, is_owner, role_of, staff_profile

logger = logging.getLogger(__name__)

INVITE_LINK_LIFETIME = timedelta(hours=72)


class StaffRuleError(Exception):
    """A staff-management rule was broken. ``status_code`` is 400 or 403."""

    def __init__(self, message: str, status_code: int = 403):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# --------------------------------------------------------------------------
# Roles
# --------------------------------------------------------------------------

def ensure_default_roles() -> dict:
    """Create any missing default role (existing ones are left alone)."""
    roles = {}
    for position, spec in enumerate(DEFAULT_ROLES):
        role, _ = Role.objects.get_or_create(
            key=spec["key"],
            defaults={
                "name": spec["name"],
                "description": spec["description"],
                "permissions": [] if spec["is_owner"] else list(spec["permissions"]),
                "is_owner": spec["is_owner"],
                "is_system": True,
                "position": position,
            },
        )
        roles[role.key] = role
    return roles


def resolve_role(role) -> Role:
    """A Role from a Role or a key. Raises StaffRuleError(400) if unknown."""
    if isinstance(role, Role):
        return role
    key = str(role or "").strip()
    if not key:
        raise StaffRuleError("Choose a role.", 400)
    found = Role.objects.filter(key=key).first()
    if found is None and key in {r["key"] for r in DEFAULT_ROLES}:
        found = ensure_default_roles().get(key)
    if found is None:
        raise StaffRuleError(f'There is no role "{key}".', 400)
    return found


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------

def active_owner_count(exclude=None) -> int:
    User = get_user_model()
    qs = User.objects.filter(is_active=True, suspended_at__isnull=True, archived_at__isnull=True).filter(
        Q(is_superuser=True) | Q(staff_access__role__is_owner=True)
    )
    if exclude is not None:
        qs = qs.exclude(pk=exclude.pk)
    return qs.distinct().count()


def is_last_owner(user) -> bool:
    """True if ``user`` holds the owner role and no other active owner exists."""
    return holds_owner_role(user) and active_owner_count(exclude=user) == 0


def _is_protected_role(role) -> bool:
    return role is not None and (role.is_owner or role.key in PROTECTED_ROLE_KEYS)


def ensure_can_manage(actor, *, target=None, new_role=None, overrides=False) -> None:
    """Rules for non-owners managing staff (the Owner may do anything).

    - only the Owner sets individual granted / revoked overrides
    - nobody but the Owner acts on their own access
    - only the Owner assigns the owner or manager role
    - only the Owner changes a member whose role is owner or manager
    """
    if actor is None or is_owner(actor):
        return
    if overrides:
        raise StaffRuleError("Only the Owner can change individual permissions.", 403)
    if target is not None and target.pk == actor.pk:
        raise StaffRuleError("You can't change your own Studio access.", 403)
    if new_role is not None and _is_protected_role(new_role):
        raise StaffRuleError(f"Only the Owner can assign the {new_role.name} role.", 403)
    if target is not None and (target.is_superuser or _is_protected_role(role_of(target))):
        raise StaffRuleError("Only the Owner can change an Owner or a Manager.", 403)


def ensure_owner(actor) -> None:
    if actor is not None and not is_owner(actor):
        raise StaffRuleError("Only the Owner can do this.", 403)


def _user_label(user) -> str:
    return user.email


def _profile_state(profile) -> dict:
    if profile is None:
        return {"role": None, "granted": [], "revoked": []}
    return {
        "role": profile.role.key,
        "granted": sorted(profile.granted or []),
        "revoked": sorted(profile.revoked or []),
    }


def _sync_superuser(user, role) -> list[str]:
    """The owner role and is_superuser go together. Returns changed fields."""
    wanted = bool(role.is_owner)
    if user.is_superuser != wanted:
        user.is_superuser = wanted
        return ["is_superuser"]
    return []


# --------------------------------------------------------------------------
# Staff
# --------------------------------------------------------------------------

def add_staff(user, role, *, actor=None, request=None, granted=None, revoked=None,
              invited=False) -> StaffProfile:
    """Give an account Studio access with ``role``."""
    role = resolve_role(role)
    overrides = bool(granted) or bool(revoked)
    ensure_can_manage(actor, target=user, new_role=role, overrides=overrides)
    if staff_profile(user) is not None:
        raise StaffRuleError("This person is already on the Studio team.", 400)
    try:
        granted = validate_permissions(granted or [])
        revoked = validate_permissions(revoked or [])
    except ValueError as exc:
        raise StaffRuleError(str(exc), 400) from exc

    with transaction.atomic():
        # Profile first: saving a superuser without one would make the
        # post_save hook (access.signals) create an owner profile.
        profile = StaffProfile.objects.create(
            user=user,
            role=role,
            granted=granted,
            revoked=revoked,
            created_by=actor if actor is not None and actor.pk else None,
        )
        changed = _sync_superuser(user, role)
        if changed:
            user.save(update_fields=changed)
    clear_cache(user)
    record(
        request,
        actor=actor,
        action="staff.add",
        module="team",
        target=user,
        changes={"role": {"from": None, "to": role.key}},
        metadata={"email": user.email, "invited": bool(invited),
                  "granted": granted, "revoked": revoked},
    )
    return profile


def invite_staff(*, email, role, first_name="", last_name="", actor=None, request=None):
    """Add a member by email. Returns ``(profile, invited)``.

    An existing account gets a profile. Otherwise a new active account is
    created with no usable password and sent a link to choose one (the
    password-reset flow, with a 72-hour link).
    """
    User = get_user_model()
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        raise StaffRuleError("Enter a valid email address.", 400)
    role = resolve_role(role)
    ensure_can_manage(actor, new_role=role)

    user = User.objects.filter(email__iexact=email).first()
    invited = user is None
    if user is not None:
        ensure_can_manage(actor, target=user, new_role=role)
        if staff_profile(user) is not None:
            raise StaffRuleError("This person is already on the Studio team.", 400)

    with transaction.atomic():
        if invited:
            user = User.objects.create_user(
                email=email,
                password=None,
                first_name=(first_name or "").strip()[:150],
                last_name=(last_name or "").strip()[:150],
                is_active=True,
            )
        profile = add_staff(user, role, actor=actor, request=request, invited=invited)

    if invited:
        send_invitation(user, actor=actor, role=role)
    return profile, invited


def send_invitation(user, *, actor=None, role=None) -> dict:
    """Email a one-time link to choose a password (reuses password reset)."""
    from accounts.models import PasswordResetToken
    from accounts.tasks import _send_password_reset_now

    PasswordResetToken.objects.filter(user=user, used_at__isnull=True).delete()
    token = PasswordResetToken.objects.create(
        user=user, expires_at=timezone.now() + INVITE_LINK_LIFETIME
    )
    inviter = ""
    if actor is not None:
        inviter = (getattr(actor, "full_name", "") or getattr(actor, "email", "") or "").strip()
    return _send_password_reset_now(
        user.id,
        str(token.token),
        invite=True,
        invited_by=inviter,
        role_name=role.name if role is not None else "",
    )


def update_staff(user, *, role=None, granted=None, revoked=None, actor=None,
                 request=None) -> StaffProfile:
    """Change a member's role and/or overrides (None leaves a value as is)."""
    profile = staff_profile(user)
    if profile is None:
        raise StaffRuleError("That person is not on the Studio team.", 400)
    new_role = resolve_role(role) if role is not None else None
    overrides = granted is not None or revoked is not None
    ensure_can_manage(actor, target=user, new_role=new_role, overrides=overrides)
    try:
        new_granted = validate_permissions(granted) if granted is not None else None
        new_revoked = validate_permissions(revoked) if revoked is not None else None
    except ValueError as exc:
        raise StaffRuleError(str(exc), 400) from exc

    if new_role is not None and not new_role.is_owner and is_last_owner(user):
        raise StaffRuleError(
            "This is the last active Owner. Make someone else the Owner first.", 400
        )

    before = _profile_state(profile)
    with transaction.atomic():
        fields = []
        if new_role is not None and new_role.pk != profile.role_id:
            profile.role = new_role
            fields.append("role")
            user_fields = _sync_superuser(user, new_role)
            if user_fields:
                user.save(update_fields=user_fields)
        if new_granted is not None and new_granted != sorted(profile.granted or []):
            profile.granted = new_granted
            fields.append("granted")
        if new_revoked is not None and new_revoked != sorted(profile.revoked or []):
            profile.revoked = new_revoked
            fields.append("revoked")
        if fields:
            profile.save(update_fields=fields + ["updated_at"])
    clear_cache(user)
    from .audit import diff

    changes = diff(before, _profile_state(profile))
    if changes:
        record(
            request,
            actor=actor,
            action="staff.update",
            module="team",
            target=user,
            changes=changes,
            metadata={"email": user.email},
        )
    return profile


def remove_staff(user, *, actor=None, request=None) -> bool:
    """Take away Studio access. The account itself stays.

    Deletes the profile, clears is_staff, is_superuser and can_author, ends
    any temporary access it was granted, and signs the account out
    everywhere. Returns False if it had no profile.
    """
    profile = staff_profile(user)
    if profile is None and not user.is_superuser:
        return False
    ensure_can_manage(actor, target=user)
    if is_last_owner(user):
        raise StaffRuleError(
            "This is the last active Owner. Make someone else the Owner first.", 400
        )
    before = _profile_state(profile)
    with transaction.atomic():
        user.is_superuser = False
        user.can_author = False
        user.tokens_valid_after = timezone.now()
        user.save(update_fields=["is_superuser", "can_author", "tokens_valid_after"])
        if profile is not None:
            profile.delete()  # clears is_staff (StaffProfile.delete)
        elif user.is_staff:
            user.is_staff = False
            user.save(update_fields=["is_staff"])
    try:
        del user._state.fields_cache["staff_access"]
    except (AttributeError, KeyError):
        pass
    clear_cache(user)
    record(
        request,
        actor=actor,
        action="staff.remove",
        module="team",
        target=user,
        changes={"role": {"from": before["role"], "to": None}},
        metadata={"email": user.email},
    )
    return True


# --------------------------------------------------------------------------
# Accounts (Owner only)
# --------------------------------------------------------------------------

def suspend_account(user, *, reason, actor=None, request=None):
    """Suspend any account (staff or customer) and end its sessions."""
    ensure_owner(actor)
    reason = (reason or "").strip()
    if not reason:
        raise StaffRuleError("Give a reason for the suspension.", 400)
    if len(reason) > 255:
        raise StaffRuleError("Keep the reason under 255 characters.", 400)
    if actor is not None and actor.pk == user.pk:
        raise StaffRuleError("You can't suspend your own account.", 400)
    if user.suspended_at is not None:
        raise StaffRuleError("This account is already suspended.", 400)
    if is_owner(user) and active_owner_count(exclude=user) == 0:
        raise StaffRuleError("You can't suspend the last active Owner.", 400)
    now = timezone.now()
    user.suspended_at = now
    user.suspended_by = actor if actor is not None and actor.pk else None
    user.suspension_reason = reason
    user.tokens_valid_after = now
    user.save(update_fields=["suspended_at", "suspended_by", "suspension_reason", "tokens_valid_after"])
    clear_cache(user)
    record(
        request,
        actor=actor,
        action="account.suspend",
        module="security",
        target=user,
        changes={"is_suspended": {"from": False, "to": True}},
        metadata={"email": user.email, "reason": reason},
    )
    return user


def reinstate_account(user, *, actor=None, request=None):
    """Lift a suspension. Sessions ended by the suspension stay ended."""
    ensure_owner(actor)
    if user.suspended_at is None:
        raise StaffRuleError("This account is not suspended.", 400)
    previous_reason = user.suspension_reason
    user.suspended_at = None
    user.suspended_by = None
    user.suspension_reason = ""
    user.save(update_fields=["suspended_at", "suspended_by", "suspension_reason"])
    clear_cache(user)
    record(
        request,
        actor=actor,
        action="account.reinstate",
        module="security",
        target=user,
        changes={"is_suspended": {"from": True, "to": False}},
        metadata={"email": user.email, "previous_reason": previous_reason},
    )
    return user


def revoke_sessions(user, *, actor=None, request=None):
    """Sign the account out everywhere: every token issued before now fails."""
    ensure_owner(actor)
    user.tokens_valid_after = timezone.now()
    user.save(update_fields=["tokens_valid_after"])
    record(
        request,
        actor=actor,
        action="account.revoke_sessions",
        module="security",
        target=user,
        metadata={"email": user.email},
    )
    return user


def ensure_superuser_profile(user) -> None:
    """A superuser always appears on the team as an Owner."""
    if not user.is_superuser or staff_profile(user) is not None:
        return
    owner = Role.objects.filter(key=OWNER_ROLE_KEY).first() or ensure_default_roles()[OWNER_ROLE_KEY]
    StaffProfile.objects.create(user=user, role=owner)
