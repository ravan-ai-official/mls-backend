"""Legacy Studio team endpoints (``/api/vlog/team/``), kept for compatibility.

The Studio's team screen now uses ``/api/access/staff/``. These endpoints
follow exactly the same rules because every change goes through
``access.services`` (which also audits it):

- GET needs ``team.view``; POST ``team.add``; PATCH ``team.edit``; DELETE
  ``team.delete``.
- Only the Owner may assign the owner or manager role, or change or remove
  someone who holds one.
- Nobody changes or removes their own access here, not even the Owner.
- Changing someone's role or removing them needs a fresh re-authentication
  (the ``X-Reauth-Token`` header, Phase 2), like ``/api/access/staff/``
  role changes.

The old role names still work: ``admin`` (or ``staff``) means the Manager
role and ``author`` (or ``writer``) the Marketing role. Any other value is
read as a role key (``analyst``, ``developer`` …).
"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from access import services
from access.permissions import ModulePermission, is_owner, require_reauth, role_of


User = get_user_model()

ROLE_AUTHOR = "author"
ROLE_ADMIN = "admin"
# Old role names -> Studio role keys.
LEGACY_ROLES = {
    ROLE_ADMIN: "manager",
    "staff": "manager",
    ROLE_AUTHOR: "marketing",
    "writer": "marketing",
}


def _role_key(value) -> str:
    key = str(value or "").strip().lower()
    return LEGACY_ROLES.get(key, key)


def _rule_error(exc: services.StaffRuleError) -> Response:
    return Response({"detail": exc.message}, status=exc.status_code)


def _not_yourself() -> Response:
    return Response(
        {"detail": "You can't change your own Studio access."},
        status=status.HTTP_403_FORBIDDEN,
    )


def _member(user_id) -> User | None:
    return User.objects.select_related("staff_access__role").filter(pk=user_id).first()


class TeamMemberSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()
    role = serializers.SerializerMethodField()
    is_owner = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ("id", "name", "email", "is_staff", "can_author", "date_joined", "role", "is_owner")

    def get_name(self, obj) -> str:
        return obj.full_name or obj.email

    def get_role(self, obj) -> dict | None:
        role = role_of(obj)
        return {"key": role.key, "name": role.name} if role is not None else None

    def get_is_owner(self, obj) -> bool:
        return is_owner(obj)


_ROLE_HELP = 'A role key, or the old names "author" (Marketing) and "admin" (Manager).'


class StudioTeamView(APIView):
    """GET  /api/vlog/team/  — everyone on the Studio team (team.view)
    POST /api/vlog/team/  — give an existing account a Studio role (team.add)
    """

    permission_classes = [ModulePermission]
    access_module = "team"

    @extend_schema(
        summary="List Studio team members",
        responses={200: TeamMemberSerializer(many=True)},
    )
    def get(self, request):
        members = (
            User.objects.filter(staff_access__isnull=False)
            .select_related("staff_access__role")
            .order_by("staff_access__role__position", "email")
        )
        return Response(TeamMemberSerializer(members, many=True).data)

    @extend_schema(
        summary="Give an existing account a Studio role, by email",
        request=inline_serializer(
            name="StudioTeamGrantRequest",
            fields={
                "email": serializers.EmailField(),
                "role": serializers.CharField(required=False, default=ROLE_AUTHOR, help_text=_ROLE_HELP),
            },
        ),
        responses={
            200: TeamMemberSerializer,
            400: OpenApiResponse(description="Email missing, unknown role, or already on the team."),
            403: OpenApiResponse(description="Only the Owner can assign that role."),
            404: OpenApiResponse(description="No account with that email."),
        },
    )
    def post(self, request):
        email = (request.data.get("email") or "").strip().lower()
        if not email:
            return Response(
                {"detail": "An email address is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        role = _role_key(request.data.get("role") or ROLE_AUTHOR)

        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            # Deliberately explicit rather than silently creating an account:
            # inventing a user from a typo'd address is worse than a clear
            # error. (The Security → Team screen can invite new people.)
            return Response(
                {
                    "detail": (
                        "No account uses that email yet. Ask them to sign up "
                        "first, then grant access here."
                    )
                },
                status=status.HTTP_404_NOT_FOUND,
            )
        if user.pk == request.user.pk:
            return _not_yourself()

        try:
            services.add_staff(user, role, actor=request.user, request=request)
        except services.StaffRuleError as exc:
            return _rule_error(exc)
        return Response(TeamMemberSerializer(_member(user.pk)).data)


class StudioTeamMemberView(APIView):
    """PATCH  /api/vlog/team/<id>/ — change a member's Studio role (team.edit)
    DELETE /api/vlog/team/<id>/ — take away Studio access (team.delete)
    """

    permission_classes = [ModulePermission]
    access_module = "team"

    @extend_schema(
        summary="Change a member's Studio role",
        request=inline_serializer(
            name="StudioTeamRoleRequest",
            fields={"role": serializers.CharField(help_text=_ROLE_HELP)},
        ),
        responses={
            200: TeamMemberSerializer,
            400: OpenApiResponse(description="Unknown role, or not on the team."),
            403: OpenApiResponse(description="Not allowed to make this change."),
            404: OpenApiResponse(description="No such user."),
        },
    )
    def patch(self, request, user_id: int):
        user = _member(user_id)
        if user is None:
            return Response({"detail": "No such user."}, status=status.HTTP_404_NOT_FOUND)
        if user.pk == request.user.pk:
            return _not_yourself()
        role = _role_key(request.data.get("role"))
        if not role:
            return Response({"detail": "Choose a role."}, status=status.HTTP_400_BAD_REQUEST)
        current = role_of(user)
        if current is not None and current.key != role:
            require_reauth(request, ["team.edit"])
        try:
            services.update_staff(user, role=role, actor=request.user, request=request)
        except services.StaffRuleError as exc:
            return _rule_error(exc)
        return Response(TeamMemberSerializer(_member(user.pk)).data)

    @extend_schema(
        summary="Take away a member's Studio access",
        responses={
            204: OpenApiResponse(description="Access removed."),
            400: OpenApiResponse(description="Not on the team, or the last Owner."),
            403: OpenApiResponse(description="Not allowed to remove this member."),
            404: OpenApiResponse(description="No such user."),
        },
    )
    def delete(self, request, user_id: int):
        user = _member(user_id)
        if user is None:
            return Response({"detail": "No such user."}, status=status.HTTP_404_NOT_FOUND)
        if user.pk == request.user.pk:
            return _not_yourself()
        if role_of(user) is not None:
            require_reauth(request, ["team.delete"])
        try:
            removed = services.remove_staff(user, actor=request.user, request=request)
        except services.StaffRuleError as exc:
            return _rule_error(exc)
        if not removed:
            return Response(
                {"detail": "That person is not on the Studio team."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)
