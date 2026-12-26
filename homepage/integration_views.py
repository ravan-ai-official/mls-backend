"""Staff editor and public read for connection settings."""

from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from access.permissions import ModulePermission, user_has

from .runtime_config import public_payload, save_values, staff_payload


class PublicIntegrationsView(APIView):
    """GET /api/home/integrations/public/ — ids the website may show."""

    permission_classes = [AllowAny]

    def get(self, request):
        return Response(public_payload())


class StudioIntegrationsView(APIView):
    """GET/PUT /api/home/studio/integrations/ — integrations.view / integrations.edit."""

    permission_classes = [ModulePermission]
    access_module = "integrations"

    def get(self, request):
        # integrations.view alone (e.g. Manager) sees which secrets are set, not their values.
        return Response(staff_payload(reveal_secrets=user_has(request.user, "integrations.edit")))

    def put(self, request):
        body = request.data if isinstance(request.data, dict) else {}
        incoming = body.get("values") if isinstance(body.get("values"), dict) else {}
        clear = body.get("clear") if isinstance(body.get("clear"), list) else []
        clear = [key for key in clear if isinstance(key, str)]
        save_values(incoming, clear)
        return Response(staff_payload())
