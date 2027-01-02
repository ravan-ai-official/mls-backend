from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from rest_framework import serializers

from .phone import canada_us_phone_error

User = get_user_model()

# Notification keys accepted on register (HomeAtlasUI AuthModal checkboxes).
# Kept here so RegisterSerializer.create and the view tests share one list.
REGISTER_ALERT_PREF_FIELDS = (
    "email_recommend",
    "email_watched_property",
    "email_watched_community",
    "email_watched_area",
    "push_watched_property",
)


class RegisterSerializer(serializers.Serializer):
    name = serializers.CharField()
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, validators=[validate_password])
    phone = serializers.CharField()
    # Required so signup cannot skip Terms & Privacy (UI checkbox).
    agree_terms = serializers.BooleanField()
    # Optional; omit → model defaults (all True). Signup UI sends the accordion state.
    email_recommend = serializers.BooleanField(required=False, default=True)
    email_watched_property = serializers.BooleanField(required=False, default=True)
    email_watched_community = serializers.BooleanField(required=False, default=True)
    email_watched_area = serializers.BooleanField(required=False, default=True)
    push_watched_property = serializers.BooleanField(required=False, default=True)

    def validate_email(self, value):
        existing = User.objects.filter(email=value.lower()).first()
        if existing is not None:
            if existing.deletion_scheduled_at is not None:
                raise serializers.ValidationError(
                    'This email belongs to an account that is being deleted. '
                    'Sign in to restore it instead.'
                )
            raise serializers.ValidationError('A user with this email already exists.')
        return value.lower()

    def validate_phone(self, value):
        # Canadian and US numbers only, like every phone field (accounts/phone.py).
        error = canada_us_phone_error(value)
        if error:
            raise serializers.ValidationError(error)
        return value.strip()

    def validate_agree_terms(self, value):
        if value is not True:
            raise serializers.ValidationError(
                "You must agree to the Terms & Conditions and Privacy Policy."
            )
        return value

    def create(self, validated_data):
        # Lazy import: accounts must not pull mls at module load (circular apps).
        from mls.models import UserAlertPreference

        prefs = {
            field: validated_data.pop(field, True)
            for field in REGISTER_ALERT_PREF_FIELDS
        }
        validated_data.pop("agree_terms", None)  # validated above; recorded below

        name_parts = validated_data['name'].strip().split(' ', 1)
        first_name = name_parts[0]
        last_name = name_parts[1] if len(name_parts) > 1 else ''
        user = User.objects.create_user(
            email=validated_data['email'],
            password=validated_data['password'],
            first_name=first_name,
            last_name=last_name,
            phone=validated_data.get('phone'),
        )
        from .vow import accept_terms

        accept_terms(user, self.context.get("request"))
        # Persist signup choices immediately — the account is inactive until
        # email verify, so the authenticated prefs endpoint is not available yet.
        email_any = any(
            prefs[field]
            for field in REGISTER_ALERT_PREF_FIELDS
            if field.startswith("email_")
        )
        UserAlertPreference.objects.create(
            user=user,
            email_enabled=email_any,
            **prefs,
        )
        return user


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)


class GoogleAuthSerializer(serializers.Serializer):
    id_token = serializers.CharField(required=False, allow_blank=True)
    code = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        id_token = (attrs.get("id_token") or "").strip()
        code = (attrs.get("code") or "").strip()
        if not id_token and not code:
            raise serializers.ValidationError("Either id_token or code is required.")
        return attrs


class FacebookAuthSerializer(serializers.Serializer):
    code = serializers.CharField(required=True, allow_blank=False)
    redirect_uri = serializers.CharField(required=False, allow_blank=True)


class UserProfileSerializer(serializers.ModelSerializer):
    # ``name`` is a legacy read-only convenience; writers should use
    # first_name/last_name so we do not have to guess at how to split.
    name = serializers.SerializerMethodField()
    first_name = serializers.CharField(required=False, allow_blank=True, max_length=150)
    last_name = serializers.CharField(required=False, allow_blank=True, max_length=150)
    email = serializers.EmailField(required=False)
    avatar = serializers.URLField(source="avatar_url", read_only=True, allow_null=True)
    can_use_studio = serializers.BooleanField(read_only=True)
    # A requested new email waiting for its confirmation link; the account
    # keeps using ``email`` until then.
    pending_email = serializers.SerializerMethodField()
    # False for Google / Facebook accounts that never set one: the account
    # page then offers "Set a password" without asking for a current one.
    has_password = serializers.SerializerMethodField()
    # Studio access (access app): role, effective permission codes, Owner
    # flag and suspension. All read-only.
    studio_role = serializers.SerializerMethodField()
    studio_permissions = serializers.SerializerMethodField()
    is_owner = serializers.SerializerMethodField()
    is_suspended = serializers.SerializerMethodField()
    # "ok", "terms" (must accept the Terms of Use) or "reconfirm" (90 days
    # passed): what stands between this account and sold data (accounts/vow.py).
    sold_access = serializers.SerializerMethodField()

    class Meta:
        model = User
        # `is_staff` / `can_author` are exposed so the frontend knows whether to
        # offer the Studio. They are READ-ONLY here: privilege is granted through
        # the team endpoints or Django admin, never by a user PATCHing their own
        # profile.
        fields = (
            'id', 'name', 'first_name', 'last_name', 'email',
            'phone', 'phone_verified', 'avatar', 'date_joined',
            'is_staff', 'can_author', 'can_use_studio',
            'pending_email', 'has_password',
            'studio_role', 'studio_permissions', 'is_owner', 'is_suspended', 'sold_access',
        )
        read_only_fields = (
            'id', 'phone_verified', 'avatar', 'date_joined',
            'is_staff', 'can_author', 'can_use_studio',
            'pending_email', 'has_password',
            'studio_role', 'studio_permissions', 'is_owner', 'is_suspended', 'sold_access',
        )

    def get_sold_access(self, obj) -> str:
        from .vow import access_state

        return access_state(obj)

    def get_name(self, obj) -> str:
        return obj.full_name

    def get_pending_email(self, obj) -> str | None:
        from .models import EmailChangeRequest

        try:
            pending = obj.email_change_request
        except EmailChangeRequest.DoesNotExist:
            return None
        return None if pending.is_expired() else pending.new_email

    def get_has_password(self, obj) -> bool:
        return obj.has_usable_password()

    def get_studio_role(self, obj) -> dict | None:
        from access.permissions import role_of

        role = role_of(obj)
        return {"key": role.key, "name": role.name} if role is not None else None

    def get_studio_permissions(self, obj) -> list[str]:
        from access.permissions import effective_permissions

        return sorted(effective_permissions(obj))

    def get_is_owner(self, obj) -> bool:
        from access.permissions import is_owner

        return is_owner(obj)

    def get_is_suspended(self, obj) -> bool:
        return obj.suspended_at is not None

    def validate_phone(self, value):
        # Canadian and US numbers only. A stored number sent back unchanged
        # still saves, so an older account can edit its name.
        phone = (value or "").strip()
        if self.instance is not None and phone == (self.instance.phone or "").strip():
            return value
        error = canada_us_phone_error(phone)
        if error:
            raise serializers.ValidationError(error)
        return value

    def validate_email(self, value):
        normalized = (value or "").strip().lower()
        if not normalized:
            raise serializers.ValidationError("Email is required.")
        # If unchanged, allow it through without a uniqueness check.
        if self.instance and normalized == (self.instance.email or "").lower():
            return normalized
        if User.objects.exclude(pk=getattr(self.instance, 'pk', None)).filter(email__iexact=normalized).exists():
            raise serializers.ValidationError('A user with this email already exists.')
        return normalized


class ResendVerificationSerializer(serializers.Serializer):
    email = serializers.EmailField()


class PasswordResetRequestSerializer(serializers.Serializer):
    """Step 1 of the reset flow: who is asking."""
    email = serializers.EmailField()


class PasswordResetConfirmSerializer(serializers.Serializer):
    """
    Step 2: the token from the email plus the new password.

    `validate_password` applies the same Django password policy as
    registration, so a reset cannot be used to set a weaker password than
    signup would have allowed.
    """
    token = serializers.UUIDField()
    password = serializers.CharField(write_only=True, validators=[validate_password])


class ChangePasswordSerializer(serializers.Serializer):
    """
    Signed-in password change.

    ``current_password`` is required whenever the account has a usable
    password, so a session left open on a shared computer cannot be used to
    take the account over. Accounts created with Google / Facebook have none
    and may set their first password without it. The new password goes
    through the same Django policy as sign-up.
    """
    current_password = serializers.CharField(write_only=True, required=False, allow_blank=True)
    new_password = serializers.CharField(write_only=True)

    def validate(self, attrs):
        user = self.context["user"]
        current = attrs.get("current_password") or ""
        if user.has_usable_password():
            if not current:
                raise serializers.ValidationError({"current_password": "Enter your current password."})
            if not user.check_password(current):
                raise serializers.ValidationError({"current_password": "Your current password is incorrect."})
            if current == attrs["new_password"]:
                raise serializers.ValidationError(
                    {"new_password": "Choose a password different from your current one."}
                )
        try:
            validate_password(attrs["new_password"], user)
        except Exception as exc:
            messages = getattr(exc, "messages", None) or [str(exc)]
            raise serializers.ValidationError({"new_password": list(messages)})
        return attrs


class DeleteAccountSerializer(serializers.Serializer):
    """The user types their account email to confirm deleting it."""

    confirm = serializers.CharField()

    def validate_confirm(self, value):
        user = self.context["user"]
        if value.strip().lower() != (user.email or "").lower():
            raise serializers.ValidationError("Type your account email exactly to confirm.")
        return value
