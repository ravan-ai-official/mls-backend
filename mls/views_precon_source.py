"""Studio → Pre-construction → "From the website" (precon module).

Lists the client's WordPress projects, opens one as an editor payload, and
copies its photos / floor plans into our storage before the project is saved.
Saving itself goes through the normal Studio create / update endpoints.
"""

import logging

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from mls.services.precon_assets import PreconAssetStorageError, precon_asset_storage_configured
from mls.services.precon_wp_source import (
    MAX_COPY,
    SourceError,
    copy_source_assets,
    list_source_projects,
    source_project,
)
from access.permissions import ModulePermission, require

logger = logging.getLogger(__name__)


def _refresh(request) -> bool:
    return request.query_params.get("refresh") == "1"


class StudioPreconSourceListAPIView(APIView):
    permission_classes = [ModulePermission]
    access_module = "precon"

    def get(self, request):
        try:
            results = list_source_projects(refresh=_refresh(request))
        except SourceError as error:
            return Response({"detail": str(error)}, status=status.HTTP_502_BAD_GATEWAY)
        return Response({"count": len(results), "results": results})


class StudioPreconSourceDetailAPIView(APIView):
    permission_classes = [ModulePermission]
    access_module = "precon"

    def get(self, request, wp_id):
        try:
            project = source_project(wp_id, refresh=_refresh(request))
        except SourceError as error:
            return Response({"detail": str(error)}, status=status.HTTP_502_BAD_GATEWAY)
        if project is None:
            return Response({"detail": "That project is no longer on the website."}, status=status.HTTP_404_NOT_FOUND)
        return Response(project)


class StudioPreconSourceCopyAPIView(APIView):
    """POST ``{"urls": [...]}`` → ``{"files": {source_url: {url, mime_type}}, "skipped": {source_url: reason}}``."""

    # The files are for a project about to be created or edited.
    permission_classes = [require("precon.add", "precon.edit", any_of=True)]

    def post(self, request):
        urls = request.data.get("urls") if isinstance(request.data, dict) else None
        if not isinstance(urls, list) or not urls or not all(isinstance(u, str) for u in urls):
            return Response({"detail": "Send the file links to copy."}, status=status.HTTP_400_BAD_REQUEST)
        if len(urls) > MAX_COPY:
            return Response(
                {"detail": f"Copy at most {MAX_COPY} files at a time."}, status=status.HTTP_400_BAD_REQUEST
            )
        if not precon_asset_storage_configured():
            return Response(
                {"detail": "Media storage is not configured on the server."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        try:
            files, skipped = copy_source_assets(urls)
        except SourceError as error:
            return Response({"detail": str(error)}, status=status.HTTP_400_BAD_REQUEST)
        except (PreconAssetStorageError, RuntimeError):
            logger.exception("Copying website files into storage failed")
            return Response(
                {"detail": "The files could not be stored. Please try again."}, status=status.HTTP_502_BAD_GATEWAY
            )
        return Response({"files": files, "skipped": skipped})
