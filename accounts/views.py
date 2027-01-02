from django.contrib.auth.models import update_last_login
import logging
import requests
from django.contrib.auth import get_user_model, authenticate
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.throttling import ScopedRateThrottle
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from drf_spectacular.utils import (
    OpenApiResponse,
    OpenApiTypes,
    extend_schema,
    extend_schema_view,
    inline_serializer,
)
from google.oauth2 import id_token as google_id_token
from google.auth.transport import requests as google_requests
from django.conf import settings
try:
    from twilio.rest import Client as TwilioClient
    from twilio.base.exceptions import TwilioRestException
    _twilio_available = True
except ImportError:
    _twilio_available = False

from .models import EmailChangeRequest, EmailVerificationToken, PasswordResetToken
from .phone import normalize_phone, otp_phone_error
from .tasks import send_terms_confirmation
from .vow import accept_terms, renew_with_password
from .serializers import (
    RegisterSerializer,
    LoginSerializer,
    GoogleAuthSerializer,
    FacebookAuthSerializer,
    UserProfileSerializer,
    ResendVerificationSerializer,
    PasswordResetRequestSerializer,
    PasswordResetConfirmSerializer,
    ChangePasswordSerializer,
    DeleteAccountSerializer,
)
from .deletion import can_self_delete, restore_if_pending, schedule_deletion
from .services import create_ghl_contact, update_ghl_contact
from .tasks import _send_now as _send_verification_email
from .tasks import _send_password_reset_now

logger = logging.getLogger(__name__)
User = get_user_model()

# Max resend attempts per email per hour (anti-spam).
_RESEND_RATE_LIMIT = 3
_RESEND_WINDOW_SECONDS = 3600

# Password-reset requests per email per hour. Lower than the resend limit
# because each one sends a link that can take over an account.
_RESET_RATE_LIMIT = 3
_RESET_WINDOW_SECONDS = 3600


def _facebook_allowed_redirect_uris():
    """URIs that may be used in the OAuth dialog and token exchange (must match exactly)."""
    uris = set()
    default = (getattr(settings, "FACEBOOK_REDIRECT_URI", "") or "").strip()
    if default:
        uris.add(default)
    extra = (getattr(settings, "FACEBOOK_ALLOWED_REDIRECT_URIS", "") or "").strip()
    for part in extra.split(","):
        u = part.strip()
        if u:
            uris.add(u)
    return uris


def _is_studio_staff(user) -> bool:
    """Staff for audit purposes: is_staff, or a Studio profile (access app)."""
    if user is None:
        return False
    if user.is_staff or user.is_superuser:
        return True
    from django.core.exceptions import ObjectDoesNotExist

    try:
        user.staff_access
    except ObjectDoesNotExist:
        return False
    return True


def _audit_failed_login(request, email, reason, user=None, method='password'):
    """auth.login_failed for an email that belongs to a staff (or suspended) account.

    The actor stays empty: a failed sign-in proves nothing about who tried.
    Staff accounts also get a LoginEvent (Studio login history).
    """
    from access.audit import record

    email = (email or '').strip().lower()
    if user is None and email:
        user = User.objects.filter(email__iexact=email).first()
    if user is None:
        return
    if reason != 'suspended' and not _is_studio_staff(user):
        return
    record(
        request,
        action='auth.login_failed',
        module='security',
        target=user,
        metadata={'email': email or user.email, 'reason': reason},
        outcome='failed',
    )
    if _is_studio_staff(user):
        from access.mfa import log_login_event

        log_login_event(
            request,
            user=user,
            email=email or user.email,
            method=method,
            outcome='blocked_suspended' if reason == 'suspended' else 'failed',
        )


SUSPENDED_DETAIL = {'detail': 'This account is suspended.', 'code': 'account_suspended'}


def refuse_suspended(user, request=None, method='password'):
    """403 for a suspended (``account_suspended``) or archived
    (``account_archived``, accounts/archive.py) account, audited.

    Every sign-in route reaches this before tokens are issued.
    """
    if getattr(user, 'suspended_at', None) is not None:
        _audit_failed_login(request, user.email, 'suspended', user=user, method=method)
        raise PermissionDenied(dict(SUSPENDED_DETAIL), code='account_suspended')
    if getattr(user, 'archived_at', None) is not None:
        from .archive import ARCHIVED_CODE, ARCHIVED_DETAIL

        _audit_failed_login(request, user.email, 'archived', user=user, method=method)
        raise PermissionDenied(dict(ARCHIVED_DETAIL), code=ARCHIVED_CODE)


def get_tokens_for_user(user, request=None, *, mfa=False, method='password', first_factor=None):
    # Every sign-in route (password, Google, Facebook, email link, two-step
    # verification) issues tokens here, so this is where "last sign-in" is
    # recorded for Studio user tracking. SimpleJWT does not update last_login
    # on its own. access.tokens.issue_tokens adds the mfa / auth_time /
    # session_start claims.
    from access.tokens import issue_tokens

    refuse_suspended(user, request, method)
    try:
        update_last_login(None, user)
    except Exception:  # never block a sign-in on bookkeeping
        pass
    tokens = issue_tokens(user, mfa=mfa, method=method)
    if _is_studio_staff(user):
        from access.mfa import record_sign_in

        record_sign_in(request, user, mfa=mfa, method=method, first_factor=first_factor)
    return tokens


def token_payload(user, request=None, *, mfa=False, method='password', first_factor=None, extra=None):
    """The sign-in body: {"user", "superadmin", "refresh", "access", **extra}."""
    tokens = get_tokens_for_user(
        user, request=request, mfa=mfa, method=method, first_factor=first_factor
    )
    data = {
        'user': UserProfileSerializer(user).data,
        'superadmin': bool(user.is_staff),
        **tokens,
    }
    if extra:
        data.update(extra)
    return data


def _staff_mfa_challenge(user, request, method):
    """Studio members get no tokens until two-step verification (access.mfa).

    Returns the 200 {"mfa_required", "mfa_token", "enrolled", "email"} response,
    or None when the user signs in directly (customers, or ACCESS_REQUIRE_MFA off).
    """
    from access.mfa import mfa_required_for, start_challenge

    if not mfa_required_for(user):
        return None
    refuse_suspended(user, request, method)
    return Response(start_challenge(request, user, method))


def _issue_token_and_respond(user, extra: dict = None, request=None, method='password'):
    """Return a 200 response with JWT pair + user profile (or the MFA challenge)."""
    challenge = _staff_mfa_challenge(user, request, method)
    if challenge is not None:
        return challenge
    return Response(token_payload(user, request, method=method, extra=extra))


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

@extend_schema_view(post=extend_schema(tags=["Authentication"], summary="Register an account", request=RegisterSerializer, responses={201: OpenApiResponse(description="Account created; email verification is required."), 400: OpenApiResponse(description="Invalid registration request.")}, auth=[]))
class RegisterView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = RegisterSerializer(data=request.data, context={'request': request})
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        # Creates user with is_active=False (default in model).
        user = serializer.save()

        # Create GHL contact immediately (per confirmed requirement).
        contact_id = create_ghl_contact(
            first_name=user.first_name,
            last_name=user.last_name,
            email=user.email,
            phone=user.phone,
            source="HomeAtlas sign-up",
            tags=["account"],
            note_title="HomeAtlas sign-up",
            note_body="This person signed up for a HomeAtlas account.",
        )
        if contact_id:
            user.ghl_contact_id = contact_id
            user.save(update_fields=['ghl_contact_id'])

        # Create a 24-hour verification token and fire the async email.
        token_obj = EmailVerificationToken.objects.create(user=user)
        # Send verification email synchronously (like Twilio OTP — no broker needed).
        _send_verification_email(user.id, str(token_obj.token))

        return Response(
            {'detail': 'Registration successful. Check your email to verify your account.'},
            status=status.HTTP_201_CREATED,
        )


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------

@extend_schema_view(post=extend_schema(tags=["Authentication"], summary="Sign in", request=LoginSerializer, responses={200: OpenApiTypes.OBJECT, 400: OpenApiResponse(description="Invalid login request."), 401: OpenApiResponse(description="Invalid credentials."), 403: OpenApiResponse(description="Email verification is required.")}, auth=[]))
class LoginView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        user = authenticate(
            request,
            username=serializer.validated_data['email'].lower(),
            password=serializer.validated_data['password'],
        )
        if not user:
            # A closed account inside its grace period: the right password
            # signs in and cancels the deletion.
            pending = User.objects.filter(
                email=serializer.validated_data['email'].lower(),
                deletion_scheduled_at__isnull=False,
            ).first()
            if pending and pending.check_password(serializer.validated_data['password']):
                restore_if_pending(pending)
                return _issue_token_and_respond(
                    pending,
                    extra={'detail': 'Welcome back. Your account has been restored.', 'account_restored': True},
                    request=request,
                )
            # Studio Security wants to see failed sign-ins to team accounts.
            _audit_failed_login(request, serializer.validated_data['email'], 'invalid_credentials')
            # Distinguish "wrong password" from "not verified" for UX.
            unverified = User.objects.filter(
                email=serializer.validated_data['email'].lower(),
                is_active=False,
                deletion_scheduled_at__isnull=True,
            ).first()
            if unverified:
                return Response(
                    {
                        'detail': 'Please verify your email address before logging in.',
                        'code': 'email_not_verified',
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
            return Response(
                {'detail': 'Invalid email or password.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        return _issue_token_and_respond(user, request=request)


# ---------------------------------------------------------------------------
# Email Verification
# ---------------------------------------------------------------------------

@extend_schema_view(get=extend_schema(tags=["Authentication"], summary="Verify an email address", responses={200: OpenApiTypes.OBJECT, 404: OpenApiResponse(description="Verification token was not found."), 410: OpenApiResponse(description="Verification token expired.")}, auth=[]))
class VerifyEmailView(APIView):
    """
    GET /api/auth/verify-email/<uuid:token>/

    Validates the token:
      - Valid & not expired → activates user, deletes token, returns JWT pair (auto-login).
      - Expired           → 410 Gone.
      - Not found         → 404.
    """
    permission_classes = [AllowAny]

    def get(self, request, token):
        try:
            token_obj = EmailVerificationToken.objects.select_related('user').get(token=token)
        except EmailVerificationToken.DoesNotExist:
            change = EmailChangeRequest.objects.select_related('user').filter(token=token).first()
            if change is not None:
                return self._confirm_email_change(change)
            return Response(
                {'detail': 'Verification link is invalid or has already been used.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if token_obj.is_expired():
            token_obj.delete()
            return Response(
                {
                    'detail': (
                        'This verification link has expired. '
                        'Please request a new one.'
                    ),
                    'resend_required': True,
                },
                status=status.HTTP_410_GONE,
            )

        user = token_obj.user
        user.is_active = True
        user.deletion_scheduled_at = None
        user.save(update_fields=['is_active', 'deletion_scheduled_at'])
        token_obj.delete()

        logger.info("Email verified for user %s (id=%s)", user.email, user.pk)

        # Auto-login: return JWT pair.
        return _issue_token_and_respond(
            user, extra={'detail': 'Email verified successfully.'}, request=request, method='email_link'
        )

    def _confirm_email_change(self, change):
        """A link sent to a requested new address: switch the account to it."""
        if change.is_expired():
            change.delete()
            return Response(
                {
                    'detail': 'This link has expired. Change your email again from your account page.',
                    'resend_required': True,
                },
                status=status.HTTP_410_GONE,
            )
        user = change.user
        new_email = change.new_email.lower()
        # Someone may have registered the address since the change was asked for.
        if User.objects.exclude(pk=user.pk).filter(email__iexact=new_email).exists():
            change.delete()
            return Response(
                {'detail': 'That email address is now used by another account.'},
                status=status.HTTP_409_CONFLICT,
            )
        user.email = new_email
        # Opening the link proves the mailbox, as at sign-up.
        user.is_active = True
        user.deletion_scheduled_at = None
        user.save(update_fields=['email', 'is_active', 'deletion_scheduled_at'])
        change.delete()
        # Fresh instance: the one loaded with the request still caches it.
        user = User.objects.get(pk=user.pk)
        if user.ghl_contact_id:
            update_ghl_contact(user.ghl_contact_id, email=new_email)
        logger.info("Email changed for user id=%s", user.pk)
        return _issue_token_and_respond(
            user,
            extra={'detail': 'Your new email address is confirmed.', 'email_changed': True},
            request=self.request,
            method='email_link',
        )


# ---------------------------------------------------------------------------
# Resend Verification
# ---------------------------------------------------------------------------

@extend_schema_view(post=extend_schema(tags=["Authentication"], summary="Resend email verification", request=ResendVerificationSerializer, responses={200: OpenApiResponse(description="Verification request accepted."), 400: OpenApiResponse(description="Invalid request.")}, auth=[]))
class ResendVerificationView(APIView):
    """
    POST /api/auth/resend-verification/   Body: {"email": "..."}

    Rate-limited to 3 resends per email per hour.
    Always returns 200 to avoid user enumeration.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = ResendVerificationSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        email = serializer.validated_data['email'].lower()
        cache_key = f"resend_verify:{email}"

        # --- Rate-limit check ---
        attempts = cache.get(cache_key, 0)
        if attempts >= _RESEND_RATE_LIMIT:
            # Still return 200 to avoid enumeration, but do nothing.
            logger.warning("Resend verification rate-limited for %s", email)
            return Response(
                {'detail': 'If an unverified account exists, a new link has been sent.'},
                status=status.HTTP_200_OK,
            )

        try:
            # A closed account is not "unverified": it is restored by signing in.
            user = User.objects.get(email=email, is_active=False, deletion_scheduled_at__isnull=True)
        except User.DoesNotExist:
            # No unverified user — return 200 silently.
            return Response(
                {'detail': 'If an unverified account exists, a new link has been sent.'},
                status=status.HTTP_200_OK,
            )

        # Invalidate any existing token.
        EmailVerificationToken.objects.filter(user=user).delete()

        # Create fresh token and send email.
        token_obj = EmailVerificationToken.objects.create(user=user)
        _send_verification_email(user.id, str(token_obj.token))

        # Increment rate-limit counter.
        cache.set(cache_key, attempts + 1, timeout=_RESEND_WINDOW_SECONDS)

        logger.info("Verification email resent to %s", email)
        return Response(
            {'detail': 'If an unverified account exists, a new link has been sent.'},
            status=status.HTTP_200_OK,
        )


# ---------------------------------------------------------------------------
# Google OAuth
# ---------------------------------------------------------------------------

@extend_schema_view(post=extend_schema(tags=["Authentication"], summary="Authenticate with Google", request=GoogleAuthSerializer, responses={200: OpenApiTypes.OBJECT, 400: OpenApiResponse(description="Google authentication failed.")}, auth=[]))
class GoogleAuthView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = GoogleAuthSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        raw_token = (serializer.validated_data.get('id_token') or '').strip()
        auth_code = (serializer.validated_data.get('code') or '').strip()

        # OAuth code flow: exchange auth code for id_token on backend
        if auth_code and not raw_token:
            client_secret = (getattr(settings, "GOOGLE_CLIENT_SECRET", "") or "").strip()
            if not client_secret:
                return Response(
                    {'detail': 'GOOGLE_CLIENT_SECRET is not configured.'},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

            try:
                token_response = requests.post(
                    "https://oauth2.googleapis.com/token",
                    data={
                        "code": auth_code,
                        "client_id": settings.GOOGLE_CLIENT_ID,
                        "client_secret": client_secret,
                        "redirect_uri": "postmessage",
                        "grant_type": "authorization_code",
                    },
                    timeout=10,
                )
                token_response.raise_for_status()
                token_data = token_response.json()
                raw_token = token_data.get("id_token", "").strip()
                if not raw_token:
                    logger.warning("Google code exchange succeeded without id_token.")
                    return Response(
                        {'detail': 'Failed to obtain id_token from Google.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            except requests.RequestException as e:
                logger.warning(f"Google code exchange failed: {e}")
                return Response(
                    {'detail': 'Google OAuth code exchange failed.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        try:
            id_info = google_id_token.verify_oauth2_token(
                raw_token,
                google_requests.Request(),
                settings.GOOGLE_CLIENT_ID,
            )
        except ValueError as e:
            logger.warning(f'Google token verification failed: {e}')
            return Response({'detail': 'Invalid Google token.'}, status=status.HTTP_400_BAD_REQUEST)

        google_id = id_info['sub']
        email = id_info.get('email', '').lower()
        first_name = id_info.get('given_name', '')
        last_name = id_info.get('family_name', '')
        avatar_url = id_info.get('picture', '')

        # Try to find by google_id first, then by email
        user = User.objects.filter(google_id=google_id).first()
        is_new = False

        if not user:
            user = User.objects.filter(email=email).first()
            if user:
                # Existing email user — link Google account; also activate if not yet active.
                update_fields = ['google_id']
                user.google_id = google_id
                if avatar_url and user.avatar_url != avatar_url:
                    user.avatar_url = avatar_url
                    update_fields.append('avatar_url')
                if not user.is_active:
                    user.is_active = True
                    update_fields.append('is_active')
                    # Clean up any pending verification token.
                    EmailVerificationToken.objects.filter(user=user).delete()
                user.save(update_fields=update_fields)
            else:
                # Brand new user via Google — email is provider-verified → is_active=True.
                user = User.objects.create_user(
                    email=email,
                    first_name=first_name,
                    last_name=last_name,
                    google_id=google_id,
                    avatar_url=avatar_url or None,
                    is_active=True,   # skip email verification for OAuth
                )
                is_new = True

                # Create GHL contact with name + email (no phone yet)
                contact_id = create_ghl_contact(
                    first_name=first_name,
                    last_name=last_name,
                    email=email,
                    source="Google sign-up",
                    tags=["account", "google"],
                    note_title="Google sign-up",
                    note_body="This person signed up with Google.",
                )
                if contact_id:
                    user.ghl_contact_id = contact_id
                    user.save(update_fields=['ghl_contact_id'])

        elif avatar_url and user.avatar_url != avatar_url:
            user.avatar_url = avatar_url
            user.save(update_fields=['avatar_url'])

        restored = restore_if_pending(user)
        challenge = _staff_mfa_challenge(user, request, 'google')
        if challenge is not None:
            return challenge
        tokens = get_tokens_for_user(user, request=request, method='google')
        return Response({
            'user': UserProfileSerializer(user).data,
            'is_new_user': is_new,
            'account_restored': restored,
            **tokens,
        })


# ---------------------------------------------------------------------------
# Facebook OAuth
# ---------------------------------------------------------------------------

@extend_schema_view(post=extend_schema(tags=["Authentication"], summary="Authenticate with Facebook", request=FacebookAuthSerializer, responses={200: OpenApiTypes.OBJECT, 400: OpenApiResponse(description="Facebook authentication failed.")}, auth=[]))
class FacebookAuthView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = FacebookAuthSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        auth_code = (serializer.validated_data.get("code") or "").strip()
        redirect_uri_override = (serializer.validated_data.get("redirect_uri") or "").strip()

        app_id = (getattr(settings, "FACEBOOK_APP_ID", "") or "").strip()
        app_secret = (getattr(settings, "FACEBOOK_APP_SECRET", "") or "").strip()
        graph_version = (getattr(settings, "FACEBOOK_GRAPH_VERSION", "v19.0") or "v19.0").strip().lstrip("/")

        if not app_id or not app_secret:
            return Response(
                {"detail": "Facebook OAuth is not configured."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        allowed = _facebook_allowed_redirect_uris()
        if not allowed:
            return Response(
                {"detail": "FACEBOOK_REDIRECT_URI is not configured."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        default_redirect = (getattr(settings, "FACEBOOK_REDIRECT_URI", "") or "").strip()
        if redirect_uri_override:
            redirect_uri = redirect_uri_override
        elif default_redirect and default_redirect in allowed:
            redirect_uri = default_redirect
        else:
            redirect_uri = sorted(allowed)[0]

        if redirect_uri not in allowed:
            return Response(
                {"detail": "Invalid redirect_uri."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        token_url = f"https://graph.facebook.com/{graph_version}/oauth/access_token"
        try:
            token_response = requests.get(
                token_url,
                params={
                    "client_id": app_id,
                    "redirect_uri": redirect_uri,
                    "client_secret": app_secret,
                    "code": auth_code,
                },
                timeout=10,
            )
            token_response.raise_for_status()
            token_data = token_response.json()
        except requests.RequestException as e:
            logger.warning("Facebook code exchange failed: %s", e)
            return Response(
                {"detail": "Facebook OAuth code exchange failed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        access_token = (token_data.get("access_token") or "").strip()
        if not access_token:
            logger.warning("Facebook code exchange returned no access_token: %s", token_data)
            return Response(
                {"detail": "Facebook OAuth code exchange failed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        me_url = f"https://graph.facebook.com/{graph_version}/me"
        try:
            me_response = requests.get(
                me_url,
                params={
                    "fields": "id,email,first_name,last_name",
                    "access_token": access_token,
                },
                timeout=10,
            )
            me_response.raise_for_status()
            profile = me_response.json()
        except requests.RequestException as e:
            logger.warning("Facebook /me request failed: %s", e)
            return Response(
                {"detail": "Failed to fetch Facebook profile."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        facebook_id = str(profile.get("id") or "").strip()
        email = (profile.get("email") or "").strip().lower()
        first_name = (profile.get("first_name") or "").strip()
        last_name = (profile.get("last_name") or "").strip()

        if not facebook_id:
            return Response(
                {"detail": "Invalid Facebook profile response."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not email:
            return Response(
                {
                    "detail": (
                        "Facebook did not return an email. Please grant email permission and try again."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = User.objects.filter(facebook_id=facebook_id).first()
        is_new = False

        if not user:
            user = User.objects.filter(email=email).first()
            if user:
                update_fields = ["facebook_id"]
                user.facebook_id = facebook_id
                if not user.is_active:
                    user.is_active = True
                    update_fields.append('is_active')
                    EmailVerificationToken.objects.filter(user=user).delete()
                user.save(update_fields=update_fields)
            else:
                # Brand new user via Facebook — email is provider-verified → is_active=True.
                user = User.objects.create_user(
                    email=email,
                    first_name=first_name,
                    last_name=last_name,
                    facebook_id=facebook_id,
                    is_active=True,   # skip email verification for OAuth
                )
                is_new = True

                contact_id = create_ghl_contact(
                    first_name=first_name,
                    last_name=last_name,
                    email=email,
                    source="Facebook sign-up",
                    tags=["account", "facebook"],
                    note_title="Facebook sign-up",
                    note_body="This person signed up with Facebook.",
                )
                if contact_id:
                    user.ghl_contact_id = contact_id
                    user.save(update_fields=["ghl_contact_id"])

        restored = restore_if_pending(user)
        challenge = _staff_mfa_challenge(user, request, 'facebook')
        if challenge is not None:
            return challenge
        tokens = get_tokens_for_user(user, request=request, method='facebook')
        return Response(
            {
                "user": UserProfileSerializer(user).data,
                "is_new_user": is_new,
                "account_restored": restored,
                **tokens,
            }
        )


# ---------------------------------------------------------------------------
# Twilio OTP helpers
# ---------------------------------------------------------------------------

def _get_twilio_client():
    sid = getattr(settings, 'TWILIO_ACCOUNT_SID', '')
    token = getattr(settings, 'TWILIO_AUTH_TOKEN', '')
    service = getattr(settings, 'TWILIO_VERIFY_SERVICE_SID', '')
    if not _twilio_available:
        return None, None, 'twilio package is not installed'

    missing = [
        name
        for name, value in (
            ('TWILIO_ACCOUNT_SID', sid),
            ('TWILIO_AUTH_TOKEN', token),
            ('TWILIO_VERIFY_SERVICE_SID', service),
        )
        if not value
    ]
    if missing:
        return None, None, f"missing {', '.join(missing)}"

    return TwilioClient(sid, token), service, ''


def _twilio_error_response(error, action: str):
    """A message a visitor can act on, instead of Twilio's own text.

    Account problems (wrong auth token, missing Verify service) are ours to
    fix, so they log as errors and the visitor sees "unavailable"; problems
    with the number or the code tell the visitor what to change.
    """
    code = getattr(error, 'code', None)
    http_status = getattr(error, 'status', None)
    # 20404 on send means the Verify service is missing; on verify it means no pending code.
    if http_status == 401 or code in (20003, 20008) or (code == 20404 and action == 'send'):
        logger.error('Twilio %s failed: account credentials rejected (code %s): %s', action, code, error)
        return Response(
            {'detail': 'Phone verification is temporarily unavailable. Please try again later or contact us.'},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    if code in (60200, 21211, 21614, 60205, 60410, 21408):
        message = 'Enter a valid mobile number that can receive text messages.'
    elif code in (60203, 60202, 20429):
        message = 'Too many attempts. Please wait a few minutes and try again.'
    elif action == 'verify':
        message = 'That code is invalid or has expired. Request a new one.'
    else:
        message = 'We could not send a code to that number. Please check it and try again.'
    logger.warning('Twilio %s failed (code %s): %s', action, code, error)
    return Response({'detail': message}, status=status.HTTP_400_BAD_REQUEST)


@extend_schema_view(post=extend_schema(tags=["Authentication"], summary="Send a phone verification code", request=inline_serializer(name="SendOtpRequest", fields={"phone": serializers.CharField()}), responses={200: OpenApiResponse(description="Verification code sent."), 400: OpenApiResponse(description="Invalid phone request."), 401: OpenApiResponse(description="Authentication is required."), 503: OpenApiResponse(description="SMS service is unavailable.")}))
class SendOtpView(APIView):
    permission_classes = [IsAuthenticated]
    # Every call costs a Twilio SMS; ScopedRateThrottle keys on the user id,
    # so one account cannot run up the bill (rate: DEFAULT_THROTTLE_RATES['otp_send']).
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'otp_send'

    def post(self, request):
        phone = normalize_phone(request.data.get('phone') or '')
        if not phone:
            return Response({'detail': 'Phone number is required.'}, status=status.HTTP_400_BAD_REQUEST)
        # Codes go to Canadian and US numbers only (accounts/phone.py).
        phone_error = otp_phone_error(phone)
        if phone_error:
            return Response({'detail': phone_error}, status=status.HTTP_400_BAD_REQUEST)

        client, service_sid, config_error = _get_twilio_client()
        if not client:
            logger.error('Twilio send OTP is not configured: %s', config_error)
            return Response({'detail': 'SMS service is not configured.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        try:
            client.verify.v2.services(service_sid).verifications.create(
                to=phone,
                channel='sms',
            )
        except TwilioRestException as e:
            return _twilio_error_response(e, 'send')

        return Response({'detail': 'Verification code sent.'})


@extend_schema_view(post=extend_schema(tags=["Authentication"], summary="Verify a phone code", request=inline_serializer(name="VerifyOtpRequest", fields={"phone": serializers.CharField(), "code": serializers.CharField()}), responses={200: UserProfileSerializer, 400: OpenApiResponse(description="Invalid or expired verification code."), 401: OpenApiResponse(description="Authentication is required."), 503: OpenApiResponse(description="SMS service is unavailable.")}))
class VerifyOtpView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        phone = normalize_phone(request.data.get('phone') or '')
        code = (request.data.get('code') or '').strip()
        if not phone or not code:
            return Response({'detail': 'Phone and code are required.'}, status=status.HTTP_400_BAD_REQUEST)
        phone_error = otp_phone_error(phone)
        if phone_error:
            return Response({'detail': phone_error}, status=status.HTTP_400_BAD_REQUEST)

        client, service_sid, config_error = _get_twilio_client()
        if not client:
            logger.error('Twilio verify OTP is not configured: %s', config_error)
            return Response({'detail': 'SMS service is not configured.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        try:
            check = client.verify.v2.services(service_sid).verification_checks.create(
                to=phone,
                code=code,
            )
        except TwilioRestException as e:
            return _twilio_error_response(e, 'verify')

        if check.status != 'approved':
            return Response({'detail': 'Invalid or expired code.'}, status=status.HTTP_400_BAD_REQUEST)

        user = request.user
        user.phone = phone
        user.phone_verified = True
        user.save(update_fields=['phone', 'phone_verified'])

        return Response(UserProfileSerializer(user).data)


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

@extend_schema_view(
    get=extend_schema(tags=["Authentication"], summary="Retrieve the account profile", responses={200: UserProfileSerializer, 401: OpenApiResponse(description="Authentication is required.")}),
    put=extend_schema(tags=["Authentication"], summary="Update the account profile", request=UserProfileSerializer, responses={200: UserProfileSerializer, 400: OpenApiResponse(description="Invalid profile request."), 401: OpenApiResponse(description="Authentication is required.")}),
)
class ProfileView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(UserProfileSerializer(request.user).data)

    def patch(self, request):
        # Same handler as PUT — both accept partial profile updates.
        return self.put(request)

    def put(self, request):
        user = request.user
        serializer = UserProfileSerializer(user, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        # Detect which fields changed so we only push real updates to GHL
        changed = {
            field: serializer.validated_data[field]
            for field in serializer.validated_data
            if getattr(user, field) != serializer.validated_data[field]
        }

        # A new email is not applied here: it waits in an EmailChangeRequest
        # until the link sent to it is opened (VerifyEmailView), so the
        # account keeps its verified address and stays signed in meanwhile.
        new_email = changed.pop("email", None)
        serializer.validated_data.pop("email", None)
        email_changed = new_email is not None

        serializer.save()

        # A new number must be confirmed again by SMS code (verify-otp/).
        if "phone" in changed:
            user.phone_verified = False
            user.save(update_fields=["phone_verified"])

        if email_changed:
            EmailChangeRequest.objects.filter(user=user).delete()
            change = EmailChangeRequest.objects.create(user=user, new_email=new_email)
            _send_verification_email(user.id, str(change.token), to_email=new_email)

        # Sync any changed fields to GHL
        if changed and user.ghl_contact_id:
            update_ghl_contact(user.ghl_contact_id, **changed)
        elif changed and not user.ghl_contact_id:
            # Contact was never created — try creating it now
            contact_id = create_ghl_contact(
                first_name=user.first_name,
                last_name=user.last_name,
                email=user.email,
                phone=user.phone,
                source="HomeAtlas account",
                tags=["account"],
                note_title="HomeAtlas account",
                note_body="This person saved their HomeAtlas profile. No contact existed in the CRM yet.",
            )
            if contact_id:
                user.ghl_contact_id = contact_id
                user.save(update_fields=['ghl_contact_id'])

        response_body = UserProfileSerializer(user).data
        if email_changed:
            response_body["email_verification_sent"] = True
        return Response(response_body)


@extend_schema(
    tags=["Authentication"],
    summary="Request a password-reset link",
    request=PasswordResetRequestSerializer,
    responses={200: OpenApiResponse(description="A link was sent if the account exists.")},
    auth=[],
)
class PasswordResetRequestView(APIView):
    """
    POST /api/auth/password-reset/   Body: {"email": "..."}

    Always answers 200 with the same message, whether or not the address is
    registered: a different response for a known address would turn this
    endpoint into a way to test which emails have accounts.

    Rate-limited per email, for the same reason as resend-verification — each
    call sends mail to an address the caller does not have to own.
    """
    permission_classes = [AllowAny]

    GENERIC_RESPONSE = {
        "detail": "If an account exists for that address, a reset link has been sent."
    }

    def post(self, request):
        serializer = PasswordResetRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        email = serializer.validated_data["email"].lower().strip()
        cache_key = f"password_reset:{email}"

        attempts = cache.get(cache_key, 0)
        if attempts >= _RESET_RATE_LIMIT:
            logger.warning("Password reset rate-limited for %s", email)
            return Response(self.GENERIC_RESPONSE, status=status.HTTP_200_OK)

        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            # Unknown address: answer identically and send nothing.
            return Response(self.GENERIC_RESPONSE, status=status.HTTP_200_OK)

        # Any earlier link becomes invalid the moment a new one is issued.
        PasswordResetToken.objects.filter(user=user, used_at__isnull=True).delete()
        token_obj = PasswordResetToken.objects.create(user=user)
        _send_password_reset_now(user.id, str(token_obj.token))

        cache.set(cache_key, attempts + 1, timeout=_RESET_WINDOW_SECONDS)
        return Response(self.GENERIC_RESPONSE, status=status.HTTP_200_OK)


@extend_schema(
    tags=["Authentication"],
    summary="Set a new password using a reset token",
    request=PasswordResetConfirmSerializer,
    responses={
        200: OpenApiResponse(description="Password changed; the user can sign in."),
        400: OpenApiResponse(description="Token missing, expired, already used, or weak password."),
    },
    auth=[],
)
class PasswordResetConfirmView(APIView):
    """
    POST /api/auth/password-reset/confirm/
    Body: {"token": "<uuid>", "password": "<new password>"}

    Unlike the request step, this one reports a bad token plainly: the caller
    already holds a token, so there is nothing left to enumerate, and silently
    accepting an expired link would leave the user unable to sign in with no
    idea why.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        token = serializer.validated_data["token"]
        token_obj = (
            PasswordResetToken.objects.select_related("user").filter(token=token).first()
        )
        if token_obj is None or not token_obj.is_usable():
            return Response(
                {"detail": "This reset link is invalid or has expired. Please request a new one."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = token_obj.user
        user.set_password(serializer.validated_data["password"])
        # Resetting the password proves control of the mailbox, so an account
        # still held inactive by email verification becomes usable here.
        # It also cancels a pending deletion: the user is coming back.
        user.is_active = True
        user.deletion_scheduled_at = None
        user.save(update_fields=["password", "is_active", "deletion_scheduled_at"])
        renew_with_password(user)

        token_obj.used_at = timezone.now()
        token_obj.save(update_fields=["used_at"])
        # Burn every other outstanding link for this user.
        PasswordResetToken.objects.filter(user=user, used_at__isnull=True).delete()

        return Response(
            {"detail": "Your password has been reset. You can now sign in."},
            status=status.HTTP_200_OK,
        )


# ---------------------------------------------------------------------------
# Change password (signed in)
# ---------------------------------------------------------------------------

@extend_schema(
    tags=["Authentication"],
    summary="Change the password of the signed-in account",
    request=ChangePasswordSerializer,
    responses={
        200: OpenApiResponse(description="Password changed."),
        400: OpenApiResponse(description="Wrong current password, or the new one is too weak."),
        401: OpenApiResponse(description="Authentication is required."),
    },
)
class ChangePasswordView(APIView):
    """
    POST /api/auth/password/change/
    Body: {"current_password": "...", "new_password": "..."}

    ``current_password`` may be left out only by accounts that have never had
    one (Google / Facebook sign-up). Throttled per user: each call checks a
    password, so an open session must not become a guessing oracle.
    """
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'password_change'

    def post(self, request):
        user = request.user
        serializer = ChangePasswordSerializer(data=request.data, context={"user": user})
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        user.set_password(serializer.validated_data["new_password"])
        user.save(update_fields=["password"])
        renew_with_password(user)
        # Any reset link still in an inbox would undo this; void them.
        PasswordResetToken.objects.filter(user=user, used_at__isnull=True).delete()
        logger.info("Password changed for user id=%s", user.pk)
        return Response({"detail": "Your password has been changed."})


# ---------------------------------------------------------------------------
# Terms of Use for sold data (signed in)
# ---------------------------------------------------------------------------

class AcceptTermsView(APIView):
    """
    POST /api/auth/terms/accept/   Body: {"agree": true, "bona_fide": true}

    Records the Terms of Use agreement, or the 90-day confirmation of interest,
    that sold data needs (accounts/vow.py), and emails a copy to the person.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if request.data.get('agree') is not True or request.data.get('bona_fide') is not True:
            return Response(
                {'detail': 'Please tick both boxes to agree to the Terms of Use.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if accept_terms(request.user, request) == 'terms_accepted':
            from mls.services.background import run_in_background

            run_in_background(send_terms_confirmation, request.user.pk)
        return Response({'user': UserProfileSerializer(request.user).data})


# ---------------------------------------------------------------------------
# Delete account (signed in)
# ---------------------------------------------------------------------------

@extend_schema(
    tags=["Authentication"],
    summary="Delete the signed-in account",
    request=DeleteAccountSerializer,
    responses={
        200: OpenApiResponse(description="Account closed; it is erased after the grace period unless the user signs in again."),
        400: OpenApiResponse(description="The confirmation does not match the account email."),
        401: OpenApiResponse(description="Authentication is required."),
        403: OpenApiResponse(description="Team accounts are removed by an admin."),
    },
)
class DeleteAccountView(APIView):
    """
    POST /api/auth/account/delete/   Body: {"confirm": "<the account email>"}

    Typing the email confirms it, rather than a password, so Google and
    Facebook accounts (which may have none) can delete themselves too. The
    account is closed at once and erased 30 days later; see accounts/deletion.py.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        if not can_self_delete(user):
            return Response(
                {'detail': 'Team accounts cannot be deleted here. Ask an admin to remove yours.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        serializer = DeleteAccountSerializer(data=request.data, context={"user": user})
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        erase_on = schedule_deletion(user)
        return Response({
            'detail': 'Your account has been closed. Sign in before it is erased to restore it.',
            'deletion_scheduled_at': user.deletion_scheduled_at,
            'purge_after': erase_on,
        })
