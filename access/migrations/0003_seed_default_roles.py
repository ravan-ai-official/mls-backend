"""Seed the seven default roles and give existing team accounts a profile.

- superuser -> owner
- else is_staff -> manager
- else can_author -> marketing

Every member keeps (or gets) is_staff=True.
"""
from django.db import migrations

from access.catalogue import DEFAULT_ROLES


def initial_role_key(is_superuser, is_staff, can_author):
    """The role an existing account starts with, or None for customers."""
    if is_superuser:
        return "owner"
    if is_staff:
        return "manager"
    if can_author:
        return "marketing"
    return None


def seed(apps, schema_editor):
    Role = apps.get_model("access", "Role")
    StaffProfile = apps.get_model("access", "StaffProfile")
    User = apps.get_model("accounts", "User")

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

    existing = set(StaffProfile.objects.values_list("user_id", flat=True))
    candidates = User.objects.filter(is_superuser=True) | User.objects.filter(is_staff=True) | User.objects.filter(can_author=True)
    member_ids = []
    for user in candidates.distinct().only("id", "is_superuser", "is_staff", "can_author"):
        key = initial_role_key(user.is_superuser, user.is_staff, user.can_author)
        if key is None:
            continue
        member_ids.append(user.pk)
        if user.pk in existing:
            continue
        StaffProfile.objects.create(user_id=user.pk, role=roles[key])
    if member_ids:
        User.objects.filter(pk__in=member_ids).update(is_staff=True)


def unseed(apps, schema_editor):
    StaffProfile = apps.get_model("access", "StaffProfile")
    Role = apps.get_model("access", "Role")
    StaffProfile.objects.all().delete()
    Role.objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ("access", "0002_auditlog_append_only_trigger"),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
