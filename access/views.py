"""/api/access/: roles, staff, suspensions, the audit log and the overview,
plus two-step verification, re-authentication and login history (Phase 2).

Errors are ``{"detail": "..."}`` with 400, 403 or 404; Phase 2 errors also
carry a machine ``code`` (e.g. ``invalid_code``, ``mfa_locked``,
``reauth_required``).
"""
from __future__ import annotations

import json
import math
from datetime import datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.text import slugify
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import mfa as mfa_service
from . import services
from .audit import diff, record, verify_chain
from .catalogue import ACTIONS, MODULES, validate_permissions
from .exports import ExportViewMixin, csv_response
from .mfa import MfaError
from .models import AuditLogEntry, LoginEvent, MfaDevice, Role, StaffProfile
from .permissions import (
    REAUTH_MAX_AGE,
    IsOwner,
    ModulePermission,
    StudioMember,
    check_any,
    effective_permissions,
    is_owner,
    is_studio_user,
    make_reauth_token,
    mfa_required_detail,
    mfa_satisfied,
    require,
    require_reauth,
    role_of,
    user_has,
)
from .serializers import (
    account_data,
    entry_data,
    login_event_data,
    member_data,
    role_data,
    role_ref,
)

User = get_user_model()

AUDIT_PAGE_SIZE = 50
LOGINS_PAGE_SIZE = 50
# The overview re-checks only the newest entries; GET audit/verify/ checks all.
OVERVIEW_VERIFY_LIMIT = 500


def _error(message, code=status.HTTP_400_BAD_REQUEST):
    return Response({"detail": message}, status=code)


def _rule_error(exc: services.StaffRuleError):
    return _error(exc.message, exc.status_code)


def _body(request) -> dict:
    data = request.data
    if hasattr(data, "dict"):
        data = data.dict()
    return data if isinstance(data, dict) else {}


def _code_list(value, field):
    """Validate a list of permission codes from a request body."""
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{field} must be a list of permission codes.")
    return validate_permissions(value)


class _MethodPermissions:
    """Pick permission classes per HTTP method from ``method_permissions``."""

    method_permissions: dict = {}

    def get_permissions(self):
        classes = self.method_permissions.get(self.request.method)
        if classes is None:
            classes = self.method_permissions.get("*", [IsOwner])
        return [cls() for cls in classes]


# --------------------------------------------------------------------------
# Me & catalogue
# --------------------------------------------------------------------------

class MeView(APIView):
    """GET me/: the signed-in user's role and permissions."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        return Response({
            "role": role_ref(role_of(user)),
            "is_owner": is_owner(user),
            "permissions": sorted(effective_permissions(user)),
            "suspended": user.suspended_at is not None,
        })


class CatalogueView(APIView):
    """GET catalogue/: every module and action (team.view, or the Owner)."""

    permission_classes = [require("team.view")]

    def get(self, request):
        return Response({"modules": MODULES, "actions": ACTIONS})


# --------------------------------------------------------------------------
# Roles
# --------------------------------------------------------------------------

def _unique_role_key(name: str) -> str:
    base = slugify(name)[:40].strip("-") or "role"
    key = base
    n = 2
    while Role.objects.filter(key=key).exists():
        suffix = f"-{n}"
        key = f"{base[:40 - len(suffix)]}{suffix}"
        n += 1
    return key


def _role_snapshot(role) -> dict:
    return {
        "name": role.name,
        "description": role.description,
        "permissions": sorted(role.permissions or []),
    }


class RoleListView(_MethodPermissions, APIView):
    """GET roles/ (team.view) and POST roles/ (Owner only)."""

    method_permissions = {
        "GET": [require("team.view")],
        "HEAD": [require("team.view")],
        "OPTIONS": [require("team.view")],
        "POST": [IsOwner],
    }

    def get(self, request):
        # Explicit order: Meta.ordering is dropped from GROUP BY queries.
        roles = Role.objects.annotate(member_count=Count("members")).order_by("position", "name")
        return Response({"results": [role_data(r) for r in roles]})

    def post(self, request):
        require_reauth(request)
        body = _body(request)
        name = str(body.get("name") or "").strip()
        if not name:
            return _error("Give the role a name.")
        if len(name) > 80:
            return _error("Keep the role name under 80 characters.")
        try:
            permissions = _code_list(body.get("permissions") or [], "permissions")
        except ValueError as exc:
            return _error(str(exc))
        description = str(body.get("description") or "").strip()
        last = Role.objects.order_by("-position").values_list("position", flat=True).first()
        with transaction.atomic():
            role = Role.objects.create(
                key=_unique_role_key(name),
                name=name,
                description=description,
                permissions=permissions,
                is_owner=False,
                is_system=False,
                position=(last if last is not None else -1) + 1,
            )
        record(
            request,
            action="role.create",
            module="team",
            target=role,
            changes=diff({}, _role_snapshot(role)),
            metadata={"key": role.key},
        )
        return Response(role_data(role, member_count=0), status=status.HTTP_201_CREATED)


class RoleDetailView(_MethodPermissions, APIView):
    """GET (team.view), PATCH and DELETE (Owner only) roles/<key>/."""

    method_permissions = {
        "GET": [require("team.view")],
        "HEAD": [require("team.view")],
        "OPTIONS": [require("team.view")],
        "PATCH": [IsOwner],
        "DELETE": [IsOwner],
    }

    def _role(self, key):
        return Role.objects.filter(key=key).first()

    def get(self, request, key):
        role = self._role(key)
        if role is None:
            return _error("No role with that key.", status.HTTP_404_NOT_FOUND)
        return Response(role_data(role))

    def patch(self, request, key):
        require_reauth(request)
        role = self._role(key)
        if role is None:
            return _error("No role with that key.", status.HTTP_404_NOT_FOUND)
        body = _body(request)
        before = _role_snapshot(role)
        if "name" in body:
            name = str(body.get("name") or "").strip()
            if not name:
                return _error("Give the role a name.")
            if len(name) > 80:
                return _error("Keep the role name under 80 characters.")
            role.name = name
        if "description" in body:
            role.description = str(body.get("description") or "").strip()
        if "permissions" in body:
            if role.is_owner:
                return _error("The Owner role always has every permission; it can't be changed.")
            try:
                role.permissions = _code_list(body.get("permissions"), "permissions")
            except ValueError as exc:
                return _error(str(exc))
        changes = diff(before, _role_snapshot(role))
        if changes:
            role.save()
            record(
                request,
                action="role.update",
                module="team",
                target=role,
                changes=changes,
                metadata={"key": role.key},
            )
        return Response(role_data(role))

    def delete(self, request, key):
        require_reauth(request)
        role = self._role(key)
        if role is None:
            return _error("No role with that key.", status.HTTP_404_NOT_FOUND)
        if role.is_system:
            return _error("Built-in roles can't be deleted.")
        if role.members.exists():
            return _error("Move everyone off this role before deleting it.")
        snapshot = _role_snapshot(role)
        role_repr = str(role)
        role_pk = role.pk
        role.delete()
        record(
            request,
            action="role.delete",
            module="team",
            target_type="access.role",
            target_id=str(role_pk),
            target_repr=role_repr,
            changes=diff(snapshot, {}),
            metadata={"key": key},
        )
        return Response({"detail": "Role deleted.", "key": key})


# --------------------------------------------------------------------------
# Staff
# --------------------------------------------------------------------------

class StaffListView(APIView):
    """GET staff/ (team.view) and POST staff/ (team.add)."""

    permission_classes = [ModulePermission]
    access_module = "team"

    def get(self, request):
        profiles = StaffProfile.objects.select_related("user", "role", "user__mfa_device")
        q = (request.query_params.get("q") or "").strip()
        if q:
            profiles = profiles.filter(
                Q(user__email__icontains=q)
                | Q(user__first_name__icontains=q)
                | Q(user__last_name__icontains=q)
            )
        role_key = (request.query_params.get("role") or "").strip()
        if role_key:
            profiles = profiles.filter(role__key=role_key)
        status_filter = (request.query_params.get("status") or "").strip().lower()
        if status_filter == "active":
            profiles = profiles.filter(user__suspended_at__isnull=True)
        elif status_filter == "suspended":
            profiles = profiles.filter(user__suspended_at__isnull=False)
        elif status_filter:
            return _error('status must be "active" or "suspended".')
        return Response({"results": [member_data(p) for p in profiles]})

    def post(self, request):
        body = _body(request)
        try:
            profile, invited = services.invite_staff(
                email=body.get("email"),
                role=body.get("role"),
                first_name=str(body.get("first_name") or ""),
                last_name=str(body.get("last_name") or ""),
                actor=request.user,
                request=request,
            )
        except services.StaffRuleError as exc:
            return _rule_error(exc)
        profile = StaffProfile.objects.select_related("user", "role").get(pk=profile.pk)
        return Response(
            {"member": member_data(profile), "invited": invited},
            status=status.HTTP_201_CREATED,
        )


class StaffDetailView(APIView):
    """GET (team.view), PATCH (team.edit), DELETE (team.delete) staff/<id>/."""

    permission_classes = [ModulePermission]
    access_module = "team"

    def _profile(self, user_id):
        return (
            StaffProfile.objects.select_related("user", "role", "user__mfa_device")
            .filter(user_id=user_id)
            .first()
        )

    def get(self, request, user_id):
        profile = self._profile(user_id)
        if profile is None:
            return _error("That person is not on the Studio team.", status.HTTP_404_NOT_FOUND)
        return Response(member_data(profile, with_permissions=True))

    def patch(self, request, user_id):
        profile = self._profile(user_id)
        if profile is None:
            return _error("That person is not on the Studio team.", status.HTTP_404_NOT_FOUND)
        body = _body(request)
        kwargs = {}
        if body.get("role") not in (None, ""):
            kwargs["role"] = body.get("role")
        for field in ("granted", "revoked"):
            if field in body:
                value = body.get(field)
                if value is None:
                    value = []
                if not isinstance(value, (list, tuple)):
                    return _error(f"{field} must be a list of permission codes.")
                kwargs[field] = list(value)
        # Changing a role or the individual overrides needs a fresh re-auth.
        role_changes = "role" in kwargs and str(kwargs["role"]).strip() != profile.role.key
        override_changes = any(
            field in kwargs
            and sorted({str(c) for c in kwargs[field]}) != sorted(getattr(profile, field) or [])
            for field in ("granted", "revoked")
        )
        if role_changes or override_changes:
            require_reauth(request)
        try:
            services.update_staff(profile.user, actor=request.user, request=request, **kwargs)
        except services.StaffRuleError as exc:
            return _rule_error(exc)
        profile = self._profile(user_id)
        return Response(member_data(profile, with_permissions=True))

    def delete(self, request, user_id):
        profile = self._profile(user_id)
        if profile is None:
            return _error("That person is not on the Studio team.", status.HTTP_404_NOT_FOUND)
        try:
            services.remove_staff(profile.user, actor=request.user, request=request)
        except services.StaffRuleError as exc:
            return _rule_error(exc)
        return Response({"detail": "Studio access removed.", "id": int(user_id)})


# --------------------------------------------------------------------------
# Accounts (Owner only)
# --------------------------------------------------------------------------

class AccountActionView(APIView):
    """POST accounts/<id>/suspend|reinstate|revoke-sessions/ (Owner only)."""

    permission_classes = [IsOwner]
    action_name = ""

    def post(self, request, user_id):
        require_reauth(request)
        user = User.objects.filter(pk=user_id).first()
        if user is None:
            return _error("No account with that id.", status.HTTP_404_NOT_FOUND)
        body = _body(request)
        try:
            if self.action_name == "suspend":
                reason = body.get("reason")
                services.suspend_account(
                    user, reason=str(reason) if reason is not None else "",
                    actor=request.user, request=request,
                )
            elif self.action_name == "reinstate":
                services.reinstate_account(user, actor=request.user, request=request)
            else:
                services.revoke_sessions(user, actor=request.user, request=request)
        except services.StaffRuleError as exc:
            return _rule_error(exc)
        data = account_data(user)
        if self.action_name == "revoke-sessions":
            data["tokens_valid_after"] = user.tokens_valid_after.isoformat()
        return Response(data)


# --------------------------------------------------------------------------
# Audit log
# --------------------------------------------------------------------------

def _is_bare_date(value: str) -> bool:
    return len(value) == 10 and value[4] == "-" and value[7] == "-"


def _parse_when(value: str, end_of_day=False):
    """An ISO datetime or date. A bare ``until`` date includes that whole day."""
    value = (value or "").strip()
    if not value:
        return None
    # A bare date first: Django 5's parse_datetime also accepts "2026-12-24".
    d = parse_date(value) if _is_bare_date(value) else None
    if d is not None:
        dt = datetime.combine(d, time.min)
        if end_of_day:
            dt = dt + timedelta(days=1)
    else:
        dt = parse_datetime(value)
        if dt is None:
            raise ValueError(value)
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


AUDIT_FILTERS = ("actor", "module", "action", "outcome", "since", "until", "q")
AUDIT_EXPORT_LIMIT = 50_000


def _audit_queryset(params):
    """Entries matching the audit/ filters. Raises ValueError on a bad date."""
    qs = AuditLogEntry.objects.all()

    actor = (params.get("actor") or "").strip()
    if actor:
        qs = qs.filter(actor_id=int(actor)) if actor.isdigit() else qs.filter(actor_email__icontains=actor)
    for field in ("module", "outcome"):
        value = (params.get(field) or "").strip()
        if value:
            qs = qs.filter(**{field: value})
    action = (params.get("action") or "").strip()
    if action:
        if action.endswith("*"):
            qs = qs.filter(action__startswith=action[:-1])
        else:
            qs = qs.filter(action=action)
    since = _parse_when(params.get("since"))
    until_raw = (params.get("until") or "").strip()
    until = _parse_when(until_raw, end_of_day=True)
    if since is not None:
        qs = qs.filter(created_at__gte=since)
    if until is not None:
        bare_date = _is_bare_date(until_raw)
        qs = qs.filter(created_at__lt=until) if bare_date else qs.filter(created_at__lte=until)
    q = (params.get("q") or "").strip()
    if q:
        qs = qs.filter(
            Q(action__icontains=q)
            | Q(target_repr__icontains=q)
            | Q(actor_email__icontains=q)
            | Q(metadata__path__icontains=q)
        )
    return qs


class AuditListView(APIView):
    """GET audit/: filterable, 50 per page, newest first (audit.view)."""

    permission_classes = [require("audit.view")]

    def get(self, request):
        params = request.query_params
        try:
            qs = _audit_queryset(params)
        except ValueError:
            return _error("since and until must be ISO dates or date-times.")

        count = qs.count()
        pages = max(1, math.ceil(count / AUDIT_PAGE_SIZE))
        try:
            page = int(params.get("page") or 1)
        except (TypeError, ValueError):
            page = 1
        page = min(max(page, 1), pages)
        start = (page - 1) * AUDIT_PAGE_SIZE
        rows = qs.order_by("-id")[start:start + AUDIT_PAGE_SIZE]
        return Response({
            "count": count,
            "page": page,
            "pages": pages,
            "results": [entry_data(e) for e in rows],
        })


AUDIT_EXPORT_HEADER = [
    "ID", "Time", "Actor ID", "Actor email", "Actor role", "Action", "Module", "Outcome",
    "Target type", "Target ID", "Target", "IP", "User agent", "Path", "Changes", "Metadata",
]


def _audit_row(entry) -> list:
    metadata = entry.metadata or {}
    return [
        entry.pk,
        entry.created_at,
        entry.actor_id,
        entry.actor_email,
        entry.actor_role,
        entry.action,
        entry.module,
        entry.outcome,
        entry.target_type,
        entry.target_id,
        entry.target_repr,
        entry.ip,
        entry.user_agent,
        metadata.get("path", "") if isinstance(metadata, dict) else "",
        json.dumps(entry.changes or {}, sort_keys=True, default=str),
        json.dumps(metadata, sort_keys=True, default=str),
    ]


class AuditExportView(ExportViewMixin, APIView):
    """GET audit/export.csv: the audit/ filters as a CSV (audit.export, re-auth).

    Newest first, at most 50,000 rows; throttled with the ``exports`` scope.
    Also served at audit/export/ for the Studio proxy (no dots in segments).
    """

    permission_classes = [require("audit.export")]

    def get(self, request):
        require_reauth(request, ["audit.export"])
        params = request.query_params
        try:
            qs = _audit_queryset(params)
        except ValueError:
            return _error("since and until must be ISO dates or date-times.")
        filters = {key: params.get(key) for key in AUDIT_FILTERS if (params.get(key) or "").strip()}
        rows = (
            _audit_row(entry)
            for entry in qs.order_by("-id")[:AUDIT_EXPORT_LIMIT].iterator(chunk_size=2000)
        )
        filename = f"homeatlas-audit-log-{timezone.localtime():%Y-%m-%d}.csv"
        return csv_response(
            filename, AUDIT_EXPORT_HEADER, rows, request=request, module="audit", filters=filters,
        )


class AuditVerifyView(APIView):
    """GET audit/verify/: recompute the whole hash chain (audit.view)."""

    permission_classes = [require("audit.view")]

    def get(self, request):
        return Response(verify_chain())


class OverviewView(APIView):
    """GET overview/: the security dashboard (audit.view or team.view)."""

    permission_classes = [require("audit.view", "team.view", any_of=True)]

    def get(self, request):
        since = timezone.now() - timedelta(hours=24)
        recent_qs = AuditLogEntry.objects.filter(created_at__gte=since)
        # Audit entries themselves are for audit.view holders only.
        can_read_audit = user_has(request.user, "audit.view")
        recent = AuditLogEntry.objects.order_by("-id")[:10] if can_read_audit else []
        confirmed_device = MfaDevice.objects.filter(
            user_id=OuterRef("user_id"), confirmed_at__isnull=False
        )
        return Response({
            "staff_total": StaffProfile.objects.count(),
            "staff_without_mfa": StaffProfile.objects.filter(~Exists(confirmed_device)).count(),
            "suspended_total": User.objects.filter(suspended_at__isnull=False).count(),
            "roles_total": Role.objects.count(),
            "events_24h": recent_qs.count(),
            "denied_24h": recent_qs.filter(outcome="denied").count(),
            "failed_logins_24h": recent_qs.filter(action="auth.login_failed").count(),
            "recent": [entry_data(e) for e in recent],
            "chain_ok": verify_chain(limit=OVERVIEW_VERIFY_LIMIT)["ok"],
        })


# --------------------------------------------------------------------------
# Two-step verification (RBAC_SPEC_PHASE2.md)
# --------------------------------------------------------------------------

def _mfa_error(exc: MfaError):
    return Response(exc.as_dict(), status=exc.status_code)


def _code_error(message, code, status_code=status.HTTP_400_BAD_REQUEST):
    return Response({"detail": message, "code": code}, status=status_code)


_NO_CHALLENGE = MfaError("Your sign-in session is missing. Please sign in again.", "mfa_token_invalid")
_ALREADY_ENROLLED = MfaError(
    "Two-step verification is already set up. Enter a code from your authenticator app.",
    "already_enrolled",
)
_NOT_STUDIO = MfaError("Two-step verification is for Studio team accounts.", "not_studio_member", 403)
_NOT_ENROLLED = MfaError("Set up two-step verification first.", "not_enrolled")
_CODE_FAILURES = ("invalid_code", "code_reused", "invalid_backup_code")


def _locked_out(request, user, *, sign_in=True):
    """429 mfa_locked (and a locked_out LoginEvent for sign-in attempts)."""
    if sign_in:
        mfa_service.log_login_event(
            request, user=user, method=LoginEvent.METHOD_MFA, outcome=LoginEvent.OUTCOME_LOCKED_OUT
        )
    return _mfa_error(MfaError(mfa_service.LOCKED_MESSAGE, "mfa_locked", 429))


def _signed_in(request, user, *, first_factor, extra=None):
    """The normal sign-in body with MFA'd tokens (accounts.views.token_payload)."""
    from accounts.views import token_payload

    return Response(token_payload(
        user, request, mfa=True, method=LoginEvent.METHOD_MFA, first_factor=first_factor, extra=extra,
    ))


class MfaEnrollStartView(APIView):
    """POST mfa/enroll/start/: a new authenticator secret and its QR code.

    Body ``{mfa_token}`` during sign-in (only while not yet enrolled), or no
    token from a signed-in Studio member. A member who already has a confirmed
    app needs an MFA'd session and a re-auth to set up a new one; the old app
    keeps working until the new one is confirmed.
    Returns ``{"secret", "otpauth_uri", "qr_svg"}``.
    """

    permission_classes = [AllowAny]

    def post(self, request):
        token = _body(request).get("mfa_token")
        if token:
            try:
                user, _method = mfa_service.read_mfa_token(token, request)
            except MfaError as exc:
                return _mfa_error(exc)
            if mfa_service.is_enrolled(user):
                return _mfa_error(_ALREADY_ENROLLED)
            return Response(mfa_service.begin_enrolment(user))

        user = request.user
        if not getattr(user, "is_authenticated", False):
            return _mfa_error(_NO_CHALLENGE)
        if not is_studio_user(user):
            return _mfa_error(_NOT_STUDIO)
        if mfa_service.is_enrolled(user):
            if not mfa_satisfied(request):
                return Response(mfa_required_detail(), status=status.HTTP_403_FORBIDDEN)
            require_reauth(request)
        return Response(mfa_service.begin_enrolment(user))


class MfaEnrollConfirmView(APIView):
    """POST mfa/enroll/confirm/ ``{mfa_token, code}`` (or ``{code}`` signed in).

    Confirms the new app with a code from it and creates ten backup codes.
    Returns the normal sign-in body (MFA'd tokens) plus ``"backup_codes"``.
    """

    permission_classes = [AllowAny]

    def post(self, request):
        body = _body(request)
        token = body.get("mfa_token")
        first_factor = None
        if token:
            try:
                user, first_factor = mfa_service.read_mfa_token(token, request)
            except MfaError as exc:
                return _mfa_error(exc)
            if mfa_service.is_enrolled(user):
                return _mfa_error(_ALREADY_ENROLLED)
        else:
            user = request.user
            if not getattr(user, "is_authenticated", False):
                return _mfa_error(_NO_CHALLENGE)
            if not is_studio_user(user):
                return _mfa_error(_NOT_STUDIO)
            if mfa_service.is_enrolled(user) and not mfa_satisfied(request):
                return Response(mfa_required_detail(), status=status.HTTP_403_FORBIDDEN)

        sign_in = bool(token)
        if mfa_service.is_locked(user):
            return _locked_out(request, user, sign_in=sign_in)
        re_enrolled = mfa_service.is_enrolled(user)
        try:
            codes = mfa_service.confirm_enrolment(user, body.get("code"))
        except MfaError as exc:
            if exc.code in _CODE_FAILURES:
                exc = mfa_service.handle_failure(
                    request, user, exc, method=LoginEvent.METHOD_MFA, mfa_token=token,
                    context="sign_in" if sign_in else "enrol",
                )
            return _mfa_error(exc)
        mfa_service.clear_failures(user, token)
        record(
            request,
            action="auth.mfa_enrolled",
            module="security",
            actor=user,
            target=user,
            metadata={"email": user.email, "re_enrolled": re_enrolled},
        )
        return _signed_in(request, user, first_factor=first_factor, extra={"backup_codes": codes})


class MfaVerifyView(APIView):
    """POST mfa/verify/ ``{mfa_token, code}`` or ``{mfa_token, backup_code}``.

    Returns the normal sign-in body with MFA'd tokens; with a backup code
    also ``"backup_codes_remaining"``. A backup code works once.
    """

    permission_classes = [AllowAny]

    def post(self, request):
        body = _body(request)
        token = body.get("mfa_token")
        try:
            user, first_factor = mfa_service.read_mfa_token(token, request)
        except MfaError as exc:
            return _mfa_error(exc)
        if mfa_service.is_locked(user):
            return _locked_out(request, user)
        backup_code = body.get("backup_code")
        extra = {}
        try:
            if not mfa_service.is_enrolled(user):
                raise MfaError(_NOT_ENROLLED.message, _NOT_ENROLLED.code)
            if backup_code not in (None, ""):
                if not mfa_service.use_backup_code(user, backup_code):
                    raise MfaError(mfa_service.INVALID_BACKUP_CODE_MESSAGE, "invalid_backup_code")
                extra["backup_codes_remaining"] = mfa_service.backup_codes_remaining(user)
            else:
                mfa_service.verify_code(user, body.get("code"))
        except MfaError as exc:
            if exc.code in _CODE_FAILURES:
                exc = mfa_service.handle_failure(
                    request, user, exc, method=LoginEvent.METHOD_MFA, mfa_token=token,
                )
            return _mfa_error(exc)
        mfa_service.clear_failures(user, token)
        if extra:
            record(
                request,
                action="auth.backup_code_used",
                module="security",
                actor=user,
                target=user,
                metadata={"email": user.email, "remaining": extra["backup_codes_remaining"]},
            )
        return _signed_in(request, user, first_factor=first_factor, extra=extra)


class MfaStatusView(APIView):
    """GET mfa/status/: ``{"enrolled", "confirmed_at", "backup_codes_remaining"}``."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        device = mfa_service.get_device(request.user)
        enrolled = device is not None and device.confirmed_at is not None
        return Response({
            "enrolled": enrolled,
            "confirmed_at": device.confirmed_at.isoformat() if enrolled else None,
            "backup_codes_remaining": mfa_service.backup_codes_remaining(request.user) if enrolled else 0,
        })


class BackupCodesView(APIView):
    """POST mfa/backup-codes/ (re-auth): ten new backup codes, ``{"backup_codes": [...]}``."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        if not mfa_service.is_enrolled(user):
            return _mfa_error(_NOT_ENROLLED)
        require_reauth(request)
        codes = mfa_service.regenerate_backup_codes(user)
        record(
            request,
            action="auth.backup_codes_regenerated",
            module="security",
            actor=user,
            target=user,
            metadata={"email": user.email, "count": len(codes)},
        )
        return Response({"backup_codes": codes})


class ReauthView(APIView):
    """POST reauth/ ``{code}``: a 10-minute token for the ``X-Reauth-Token`` header.

    Returns ``{"reauth_token", "expires_in": 600}``.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        if not mfa_service.is_enrolled(user):
            return _mfa_error(_NOT_ENROLLED)
        if mfa_service.is_locked(user):
            return _locked_out(request, user, sign_in=False)
        try:
            mfa_service.verify_code(user, _body(request).get("code"))
        except MfaError as exc:
            if exc.code in _CODE_FAILURES:
                exc = mfa_service.handle_failure(
                    request, user, exc, method=LoginEvent.METHOD_MFA, context="reauth",
                )
            return _mfa_error(exc)
        mfa_service.clear_failures(user)
        record(
            request,
            action="auth.reauth",
            module="security",
            actor=user,
            target=user,
            metadata={"email": user.email},
        )
        return Response({"reauth_token": make_reauth_token(user), "expires_in": REAUTH_MAX_AGE})


class ResetMfaView(APIView):
    """POST accounts/<id>/reset-mfa/ (Owner, re-auth).

    Deletes the account's authenticator and backup codes and signs it out
    everywhere; it sets up two-step verification again at its next sign-in.
    """

    permission_classes = [IsOwner]

    def post(self, request, user_id):
        require_reauth(request)
        user = User.objects.filter(pk=user_id).first()
        if user is None:
            return _error("No account with that id.", status.HTTP_404_NOT_FOUND)
        had_device = mfa_service.reset_mfa(user, actor=request.user, request=request)
        return Response({
            "id": user.pk,
            "email": user.email,
            "mfa_enrolled": False,
            "had_device": had_device,
            "tokens_valid_after": user.tokens_valid_after.isoformat(),
        })


# --------------------------------------------------------------------------
# Login history
# --------------------------------------------------------------------------

def _logins_page(request, qs):
    """``{"count", "page", "pages", "results"}``, 50 per page, newest first."""
    count = qs.count()
    pages = max(1, math.ceil(count / LOGINS_PAGE_SIZE))
    try:
        page = int(request.query_params.get("page") or 1)
    except (TypeError, ValueError):
        page = 1
    page = min(max(page, 1), pages)
    start = (page - 1) * LOGINS_PAGE_SIZE
    rows = qs.order_by("-created_at", "-id")[start:start + LOGINS_PAGE_SIZE]
    return Response({
        "count": count,
        "page": page,
        "pages": pages,
        "results": [login_event_data(e) for e in rows],
    })


class MyLoginsView(APIView):
    """GET me/logins/?page=: the signed-in user's sign-in history."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        return _logins_page(request, LoginEvent.objects.filter(user=request.user))


class StaffLoginsView(APIView):
    """GET staff/<id>/logins/?page=: yours, or anyone's with team.view or audit.view."""

    permission_classes = [StudioMember]

    def get(self, request, user_id):
        if int(user_id) != request.user.pk:
            check_any(request, "team.view", "audit.view")
        if not User.objects.filter(pk=user_id).exists():
            return _error("No account with that id.", status.HTTP_404_NOT_FOUND)
        return _logins_page(request, LoginEvent.objects.filter(user_id=user_id))


# OpenAPI: these views return hand-built JSON (shapes in RBAC_SPEC.md section 4
# and RBAC_SPEC_PHASE2.md).
for _view in (
    MeView, CatalogueView, RoleListView, RoleDetailView, StaffListView, StaffDetailView,
    AccountActionView, AuditListView, AuditExportView, AuditVerifyView, OverviewView,
    MfaEnrollStartView, MfaEnrollConfirmView, MfaVerifyView, MfaStatusView, BackupCodesView,
    ReauthView, ResetMfaView, MyLoginsView, StaffLoginsView,
):
    extend_schema(tags=["Studio access"], request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)(_view)
del _view
