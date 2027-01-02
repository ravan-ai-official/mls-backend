import uuid
from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin
from django.db import models
from django.utils import timezone
from .managers import UserManager


class User(AbstractBaseUser, PermissionsMixin):
    email = models.EmailField(unique=True)
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    phone = models.CharField(max_length=20, blank=True, null=True)
    google_id = models.CharField(max_length=255, blank=True, null=True, unique=True)
    avatar_url = models.URLField(blank=True, null=True)
    facebook_id = models.CharField(max_length=255, blank=True, null=True, unique=True)
    ghl_contact_id = models.CharField(max_length=255, blank=True, null=True)
    phone_verified = models.BooleanField(default=False)
    is_active = models.BooleanField(default=False)
    is_staff = models.BooleanField(default=False)
    # Blog Studio access, deliberately SEPARATE from is_staff: a writer needs to
    # publish posts, not to reach the Django admin and the MLS tables behind it.
    can_author = models.BooleanField(
        default=False,
        help_text="May create, edit and publish blog posts in the Studio.",
    )
    date_joined = models.DateTimeField(auto_now_add=True)
    # Set when the user deletes their account. The account is switched off at
    # once (is_active=False) and erased by purge_deleted_accounts once the
    # grace period in accounts/deletion.py has passed; signing in before then
    # clears it and restores the account. Separate from is_active, which on
    # its own also means "email not verified yet".
    deletion_scheduled_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # Suspension (Studio Security, Owner only): a suspended account cannot
    # sign in, and every token it holds is refused (access.authentication).
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspended_by = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    suspension_reason = models.CharField(max_length=255, blank=True)
    # "Sign out everywhere": tokens issued before this moment are refused.
    tokens_valid_after = models.DateTimeField(null=True, blank=True)
    # Archived from Studio -> Users (accounts/archive.py): the account cannot
    # sign in, its tokens are refused, its listings are hidden from the public
    # site and no alerts or digests are sent. Nothing is erased; restoring
    # clears these two fields and everything comes back.
    archived_at = models.DateTimeField(null=True, blank=True, db_index=True)
    archived_by = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    # Sold-data access (accounts/vow.py): which Terms of Use the person agreed
    # to, when, and when they last confirmed their interest (every 90 days).
    terms_version = models.CharField(max_length=20, blank=True, default='', db_default='')
    terms_accepted_at = models.DateTimeField(null=True, blank=True)
    vow_confirmed_at = models.DateTimeField(null=True, blank=True)

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = ['first_name']

    objects = UserManager()

    def __str__(self):
        return self.email

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def is_suspended(self) -> bool:
        return self.suspended_at is not None

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None

    @property
    def can_use_studio(self) -> bool:
        """Single source of truth for Studio access.

        A Studio member holds a StaffProfile (access app, related name
        ``staff_access``) and is not suspended. What they may do there is
        decided by their role: see access.permissions.
        """
        from access.permissions import effective_permissions

        return bool(effective_permissions(self))


class PasswordResetToken(models.Model):
    """
    A one-time UUID token used to reset a forgotten password.

    Deliberately short-lived (1 hour, against the 24 of email verification):
    it grants account access, so the window to abuse a leaked link is kept
    small. `used_at` makes the token single-use even inside that window, so a
    link sitting in an inbox cannot be replayed after the password is changed.
    """
    user = models.ForeignKey(
        'accounts.User',
        on_delete=models.CASCADE,
        related_name='password_reset_tokens',
    )
    token = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', '-created_at'])]

    def save(self, *args, **kwargs):
        if not self.pk and not self.expires_at:
            self.expires_at = timezone.now() + timezone.timedelta(hours=1)
        super().save(*args, **kwargs)

    def is_expired(self) -> bool:
        return timezone.now() > self.expires_at

    def is_usable(self) -> bool:
        return self.used_at is None and not self.is_expired()


class EmailVerificationToken(models.Model):
    """
    A one-time UUID token used to verify a user's email address.
    Automatically expires 24 hours after creation.
    """
    user = models.OneToOneField(
        'accounts.User',
        on_delete=models.CASCADE,
        related_name='email_verification_token',
    )
    token = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()  # set to created_at + 24h on save

    def save(self, *args, **kwargs):
        if not self.pk and not self.expires_at:
            self.expires_at = timezone.now() + timezone.timedelta(hours=24)
        super().save(*args, **kwargs)

    def is_expired(self) -> bool:
        return timezone.now() > self.expires_at

    def __str__(self):
        return f"VerifyToken({self.user.email}, expires={self.expires_at})"

    class Meta:
        verbose_name = 'Email Verification Token'
        verbose_name_plural = 'Email Verification Tokens'


class EmailChangeRequest(models.Model):
    """
    A new email address waiting to be confirmed.

    The account keeps its current, verified address — and stays signed in —
    until the link sent to the new one is opened. Changing the address in
    place used to deactivate the account at once, so a typo in the new email
    locked the user out with no way back in.

    One pending change per user: asking again replaces the earlier request,
    which voids its link. The link uses the same /verify-email/<token> page as
    sign-up verification, so it expires after 24 hours like that one.
    """
    user = models.OneToOneField(
        'accounts.User',
        on_delete=models.CASCADE,
        related_name='email_change_request',
    )
    new_email = models.EmailField()
    token = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    def save(self, *args, **kwargs):
        if not self.pk and not self.expires_at:
            self.expires_at = timezone.now() + timezone.timedelta(hours=24)
        super().save(*args, **kwargs)

    def is_expired(self) -> bool:
        return timezone.now() > self.expires_at

    def __str__(self):
        return f"EmailChange({self.user_id} -> {self.new_email})"


class VowAccessLog(models.Model):
    """
    Who was given sold data, and when they agreed to the Terms of Use.

    TRREB / PropTx may ask for this trail, so the name and email are copied
    in: they must outlive a deleted account (accounts/vow.py LOG_RETENTION).
    """
    user = models.ForeignKey(
        'accounts.User', null=True, blank=True, on_delete=models.SET_NULL, related_name='vow_access',
    )
    email = models.EmailField(db_index=True)
    name = models.CharField(max_length=300, blank=True)
    # view, terms_accepted, reconfirmed, blocked, account_deleted
    action = models.CharField(max_length=20)
    listing_key = models.CharField(max_length=100, blank=True)
    detail = models.CharField(max_length=500, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)
    at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-at']
