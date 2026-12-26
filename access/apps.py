from django.apps import AppConfig


def _owner_only_admin(request):
    """Django admin is for the Owner: an active, unsuspended superuser."""
    user = request.user
    return bool(
        user.is_active
        and user.is_superuser
        and not getattr(user, "suspended_at", None)
        and not getattr(user, "archived_at", None)
    )


class AccessConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "access"
    verbose_name = "Studio access"

    def ready(self):
        from django.contrib import admin
        from django.contrib.auth import get_user_model
        from django.db.models.signals import post_save

        from .signals import superuser_saved

        admin.site.has_permission = _owner_only_admin
        post_save.connect(
            superuser_saved,
            sender=get_user_model(),
            dispatch_uid="access.superuser_saved",
        )
