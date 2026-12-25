"""Read-only Django admin views. Changes go through /api/access/ (audited)."""
from django.contrib import admin

from .models import AuditLogEntry, LoginEvent, MfaDevice, Role, StaffProfile


class _ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Role)
class RoleAdmin(_ReadOnlyAdmin):
    list_display = ("name", "key", "is_owner", "is_system", "position", "updated_at")
    search_fields = ("name", "key")


@admin.register(StaffProfile)
class StaffProfileAdmin(_ReadOnlyAdmin):
    list_display = ("user", "role", "created_at", "updated_at")
    list_filter = ("role",)
    search_fields = ("user__email",)
    list_select_related = ("user", "role")


@admin.register(AuditLogEntry)
class AuditLogEntryAdmin(_ReadOnlyAdmin):
    list_display = ("id", "created_at", "actor_email", "action", "module", "outcome", "target_repr", "ip")
    list_filter = ("outcome", "module")
    search_fields = ("action", "actor_email", "target_repr")
    date_hierarchy = "created_at"

    def get_actions(self, request):
        return {}


@admin.register(MfaDevice)
class MfaDeviceAdmin(_ReadOnlyAdmin):
    # Never show the (encrypted) secrets. Resets go through
    # POST /api/access/accounts/<id>/reset-mfa/.
    list_display = ("user", "confirmed_at", "created_at")
    fields = ("user", "confirmed_at", "last_used_step", "created_at")
    search_fields = ("user__email",)
    list_select_related = ("user",)


@admin.register(LoginEvent)
class LoginEventAdmin(_ReadOnlyAdmin):
    list_display = ("created_at", "email", "method", "outcome", "mfa", "ip")
    list_filter = ("outcome", "method", "mfa")
    search_fields = ("email", "ip")
    date_hierarchy = "created_at"
