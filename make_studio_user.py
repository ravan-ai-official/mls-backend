"""Create or update a Studio test user with a Studio role.

Usage:
    python make_studio_user.py <email> <password> [role]

``role`` is a Studio role key and defaults to ``manager``:
owner, manager, marketing, listing_data, support, analyst, developer (or a
custom role's key). The old flags still work: ``--staff`` means manager and
``--author`` means marketing.

Creates the account if it does not exist, marks it active, and gives it the
role through ``access.services`` (a StaffProfile, audited like any other
team change), replacing the role it held before.
"""
import os
import sys

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings")
django.setup()

from django.contrib.auth import get_user_model  # noqa: E402

from access import services  # noqa: E402
from access.permissions import effective_permissions  # noqa: E402

User = get_user_model()

DEFAULT_ROLE = "manager"
LEGACY_FLAGS = {"--staff": "manager", "--author": "marketing"}


def _role_from_args(args: list[str]) -> str:
    for arg in args:
        if arg in LEGACY_FLAGS:
            return LEGACY_FLAGS[arg]
        if arg.startswith("--role="):
            return arg.split("=", 1)[1].strip().lower()
        if not arg.startswith("--"):
            return arg.strip().lower()
    return DEFAULT_ROLE


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 1

    email = sys.argv[1].strip().lower()
    password = sys.argv[2]
    role_key = _role_from_args(sys.argv[3:])

    services.ensure_default_roles()
    try:
        role = services.resolve_role(role_key)
    except services.StaffRuleError as exc:
        print(f"{exc.message} Roles: {', '.join(services.Role.objects.values_list('key', flat=True))}")
        return 1

    user, created = User.objects.get_or_create(
        email=email,
        defaults={"first_name": "Studio", "last_name": "User"},
    )
    user.set_password(password)
    user.is_active = True
    user.save()

    try:
        if services.staff_profile(user) is None:
            services.add_staff(user, role)
        else:
            services.update_staff(user, role=role)
    except services.StaffRuleError as exc:
        print(f"Could not give {user.email} the {role.name} role: {exc.message}")
        return 1

    user = User.objects.get(pk=user.pk)
    print(
        f"{'Created' if created else 'Updated'}: {user.email} "
        f"(role={role.key}, permissions={len(effective_permissions(user))})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
