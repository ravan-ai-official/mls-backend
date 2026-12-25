"""Roles, Studio staff profiles and the append-only audit log."""
from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone


class Role(models.Model):
    """A named bundle of permission codes (see access/catalogue.py).

    The owner role (``is_owner``) always has every permission; its
    ``permissions`` list is ignored and kept empty.
    """

    key = models.SlugField(max_length=40, unique=True)
    name = models.CharField(max_length=80)
    description = models.TextField(blank=True)
    permissions = models.JSONField(default=list, blank=True)
    is_owner = models.BooleanField(default=False)
    is_system = models.BooleanField(default=False)
    position = models.SmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["position", "name"]

    def __str__(self):
        return self.name


class StaffProfile(models.Model):
    """Studio access for one account: a role plus per-person overrides.

    Holding a profile is what makes an account Studio staff. ``user.is_staff``
    is kept in step with it: saving a profile sets it, deleting one clears it
    (unless the account is a superuser). Prefer the helpers in
    ``access.services`` (add_staff / update_staff / remove_staff), which also
    audit the change.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="staff_access",
    )
    role = models.ForeignKey(Role, on_delete=models.PROTECT, related_name="members")
    granted = models.JSONField(default=list, blank=True)
    revoked = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["role__position", "user__email"]

    def __str__(self):
        return f"{self.user} ({self.role.key})"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        sync_is_staff(self.user, True)

    def delete(self, *args, **kwargs):
        user = self.user
        result = super().delete(*args, **kwargs)
        sync_is_staff(user, False)
        return result


def sync_is_staff(user, has_profile: bool) -> None:
    """Keep ``user.is_staff`` matching whether the account holds a profile."""
    wanted = True if has_profile else bool(user.is_superuser)
    if user.is_staff != wanted:
        user.is_staff = wanted
        type(user).objects.filter(pk=user.pk).update(is_staff=wanted)
    # The cached permission set (access.permissions) is now stale.
    if hasattr(user, "_access_perms"):
        del user._access_perms


class AppendOnlyError(Exception):
    """Raised on any attempt to change or remove an audit log entry."""


class AuditLogQuerySet(models.QuerySet):
    def delete(self):
        raise AppendOnlyError("audit log is append-only")

    delete.queryset_only = True

    def update(self, **kwargs):
        raise AppendOnlyError("audit log is append-only")

    update.queryset_only = True

    def bulk_update(self, objs, fields, batch_size=None):
        raise AppendOnlyError("audit log is append-only")

    def _raw_delete(self, using):
        raise AppendOnlyError("audit log is append-only")


class AuditLogEntry(models.Model):
    """One audited event. Rows are chained by hash and never change.

    Write through ``access.audit.record()``, which computes the hash chain
    under a lock. A database trigger (migration 0002) rejects UPDATE and
    DELETE on Postgres as well.
    """

    OUTCOME_SUCCESS = "success"
    OUTCOME_DENIED = "denied"
    OUTCOME_FAILED = "failed"
    OUTCOMES = (OUTCOME_SUCCESS, OUTCOME_DENIED, OUTCOME_FAILED)

    id = models.BigAutoField(primary_key=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    # Not a foreign key: deleting a user must never touch audit rows.
    actor_id = models.BigIntegerField(null=True, blank=True)
    actor_email = models.CharField(max_length=254, blank=True)
    actor_role = models.CharField(max_length=40, blank=True)
    action = models.CharField(max_length=64, db_index=True)
    module = models.CharField(max_length=32, db_index=True, blank=True)
    target_type = models.CharField(max_length=64, blank=True)
    target_id = models.CharField(max_length=64, blank=True)
    target_repr = models.CharField(max_length=255, blank=True)
    changes = models.JSONField(default=dict, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    outcome = models.CharField(max_length=16, default=OUTCOME_SUCCESS)
    prev_hash = models.CharField(max_length=64, blank=True)
    hash = models.CharField(max_length=64, unique=True)

    objects = AuditLogQuerySet.as_manager()

    class Meta:
        ordering = ["-id"]
        verbose_name = "audit log entry"
        verbose_name_plural = "audit log entries"

    def __str__(self):
        who = self.actor_email or "system"
        return f"#{self.pk} {self.action} by {who}"

    def save(self, *args, **kwargs):
        if self.pk is not None or not self._state.adding:
            raise AppendOnlyError("audit log is append-only")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyError("audit log is append-only")


# --------------------------------------------------------------------------
# Two-step verification (Phase 2)
# --------------------------------------------------------------------------

class MfaDevice(models.Model):
    """An authenticator app (TOTP) registered to an account.

    ``secret_encrypted`` holds the base32 secret encrypted with Fernet (see
    access.mfa). The device counts only once ``confirmed_at`` is set, i.e. the
    user has typed a code from it. A confirmed user setting up a new app keeps
    the old secret until the new one is confirmed: the new one waits in
    ``pending_secret_encrypted``.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="mfa_device",
    )
    secret_encrypted = models.TextField(blank=True)
    pending_secret_encrypted = models.TextField(blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    # The last accepted TOTP time step: codes at or before it are replays.
    last_used_step = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "two-step verification device"

    def __str__(self):
        state = "confirmed" if self.confirmed_at else "unconfirmed"
        return f"Authenticator for {self.user} ({state})"

    @property
    def is_confirmed(self) -> bool:
        return self.confirmed_at is not None


class MfaBackupCode(models.Model):
    """A one-time backup code (``xxxx-xxxx``), stored hashed."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="mfa_backup_codes",
    )
    code_hash = models.CharField(max_length=255)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"Backup code #{self.pk} for {self.user} ({'used' if self.used_at else 'unused'})"


class LoginEvent(models.Model):
    """One staff sign-in attempt (login history)."""

    METHOD_PASSWORD = "password"
    METHOD_GOOGLE = "google"
    METHOD_FACEBOOK = "facebook"
    METHOD_EMAIL_LINK = "email_link"
    METHOD_MFA = "mfa"
    METHOD_REFRESH_DENIED = "refresh_denied"
    METHOD_CHOICES = [
        (METHOD_PASSWORD, "Password"),
        (METHOD_GOOGLE, "Google"),
        (METHOD_FACEBOOK, "Facebook"),
        (METHOD_EMAIL_LINK, "Email link"),
        (METHOD_MFA, "Two-step verification"),
        (METHOD_REFRESH_DENIED, "Session refresh refused"),
    ]

    OUTCOME_SUCCESS = "success"
    OUTCOME_FAILED = "failed"
    OUTCOME_MFA_REQUIRED = "mfa_required"
    OUTCOME_MFA_FAILED = "mfa_failed"
    OUTCOME_BLOCKED_SUSPENDED = "blocked_suspended"
    OUTCOME_LOCKED_OUT = "locked_out"
    OUTCOME_SESSION_EXPIRED = "session_expired"
    OUTCOME_CHOICES = [
        (OUTCOME_SUCCESS, "Signed in"),
        (OUTCOME_FAILED, "Wrong password"),
        (OUTCOME_MFA_REQUIRED, "Asked for two-step code"),
        (OUTCOME_MFA_FAILED, "Wrong two-step code"),
        (OUTCOME_BLOCKED_SUSPENDED, "Blocked: suspended"),
        (OUTCOME_LOCKED_OUT, "Locked out"),
        (OUTCOME_SESSION_EXPIRED, "Session expired"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="login_events",
    )
    email = models.CharField(max_length=254, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    method = models.CharField(max_length=20, choices=METHOD_CHOICES)
    outcome = models.CharField(max_length=24, choices=OUTCOME_CHOICES)
    mfa = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["user", "-created_at"], name="access_login_user_created")]

    def __str__(self):
        return f"{self.email or 'unknown'} {self.method} {self.outcome} at {self.created_at:%Y-%m-%d %H:%M}"
