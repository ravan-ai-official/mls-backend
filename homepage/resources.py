"""Resources & Guides and Research & Insights cards: public reads and the
Studio screens behind them (``?section=research`` selects the research cards).

A resource is an uploaded file (PDF, Word, Excel, PowerPoint or an image) or
a link. Public pages read ``/api/home/resources/``; Studio manages them at
``/api/home/studio/resources/`` and uploads files through ``…/upload/``.

Studio permissions: the resources module by HTTP method; creating an active
resource or switching ``is_active`` also needs resources.publish /
resources.unpublish. File uploads and upload tickets need media.add.
"""

from __future__ import annotations

import logging
import os

from django.shortcuts import get_object_or_404
from django.utils.text import slugify
from rest_framework import serializers, status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from mls.services.precon_assets import (
    PreconAssetStorageError,
    precon_asset_storage_configured,
    upload_precon_asset,
)
from access.permissions import AccessPermission, ModulePermission, require, user_has

from .models import Resource
from .studio_permissions import check_active_change

logger = logging.getLogger(__name__)

MAX_FILE_MB = 25
ALLOWED_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".ppt", ".pptx",
    ".jpg", ".jpeg", ".png", ".webp",
}


def _unique_slug(title: str, *, exclude_pk: int | None = None) -> str:
    base = slugify(title)[:170] or "resource"
    slug = base
    n = 2
    taken = Resource.objects.all()
    if exclude_pk:
        taken = taken.exclude(pk=exclude_pk)
    while taken.filter(slug=slug).exists():
        slug = f"{base}-{n}"
        n += 1
    return slug


def _section(request) -> str:
    """?section=research picks the Research & Insights cards; anything else is Resources & Guides."""
    wanted = (request.query_params.get("section") or "").strip().lower()
    return Resource.SECTION_RESEARCH if wanted == Resource.SECTION_RESEARCH else Resource.SECTION_RESOURCES


def _valid_link(value: str) -> bool:
    text = value.strip()
    if text.startswith("/") and not text.startswith("//"):
        return True
    return text.startswith("https://") or text.startswith("http://")


class ResourceSerializer(serializers.ModelSerializer):
    slug = serializers.SlugField(max_length=180, required=False, allow_blank=True)

    class Meta:
        model = Resource
        fields = [
            "id", "section", "title", "slug", "tag", "description", "cover_image_url", "kind",
            "file_url", "file_name", "file_size", "link_url", "published_on",
            "is_active", "display_order",
        ]
        read_only_fields = ["id"]

    def validate(self, attrs):
        current = self.instance
        kind = attrs.get("kind", getattr(current, "kind", Resource.KIND_FILE))
        file_url = attrs.get("file_url", getattr(current, "file_url", "")) or ""
        link_url = (attrs.get("link_url", getattr(current, "link_url", "")) or "").strip()
        if "link_url" in attrs:
            attrs["link_url"] = link_url
        if kind == Resource.KIND_FILE and not file_url:
            raise serializers.ValidationError({"file_url": "Upload a file for this resource."})
        if kind == Resource.KIND_LINK:
            if not link_url:
                raise serializers.ValidationError({"link_url": "Add the link this resource opens."})
            if not _valid_link(link_url):
                raise serializers.ValidationError(
                    {"link_url": "Use a full https:// link, or a page on this site starting with /."}
                )
        title = attrs.get("title", getattr(current, "title", ""))
        slug = (attrs.get("slug") or "").strip()
        if "slug" in attrs or current is None:
            wanted = slugify(slug or title)[:180]
            attrs["slug"] = _unique_slug(wanted or title, exclude_pk=getattr(current, "pk", None))
        return attrs


class PublicResourceListView(APIView):
    permission_classes = [AllowAny]
    authentication_classes: list = []

    def get(self, request):
        rows = Resource.objects.filter(is_active=True, section=_section(request))
        try:
            limit = max(1, min(int(request.query_params.get("limit", 100)), 200))
        except (TypeError, ValueError):
            limit = 100
        return Response({"results": ResourceSerializer(rows[:limit], many=True).data})


class PublicResourceDetailView(APIView):
    permission_classes = [AllowAny]
    authentication_classes: list = []

    def get(self, request, slug: str):
        row = get_object_or_404(Resource, slug=slug, is_active=True)
        return Response(ResourceSerializer(row).data)


class StudioResourceListView(APIView):
    permission_classes = [ModulePermission]
    access_module = "resources"

    def get(self, request):
        rows = Resource.objects.filter(section=_section(request))
        return Response({"results": ResourceSerializer(rows, many=True).data})

    def post(self, request):
        serializer = ResourceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        check_active_change(request, "resources", None, serializer.validated_data)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class StudioResourceDetailView(APIView):
    permission_classes = [ModulePermission]
    access_module = "resources"

    def patch(self, request, pk: int):
        row = get_object_or_404(Resource, pk=pk)
        serializer = ResourceSerializer(row, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        check_active_change(request, "resources", row, serializer.validated_data)
        serializer.save()
        return Response(serializer.data)

    def delete(self, request, pk: int):
        get_object_or_404(Resource, pk=pk).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


# Upload tickets. The website's server can only pass about 4.5 MB on to us
# (Vercel's request limit), so Studio sends a resource file straight from the
# browser. The browser holds no API token; instead the site's server, signed
# in as a Studio member with media.add, asks for a ticket that allows one kind
# of thing, a resource upload, for a few minutes.
UPLOAD_TICKET_SALT = "homepage.resources.upload-ticket"
UPLOAD_TICKET_MAX_AGE = 10 * 60


def make_upload_ticket(user) -> str:
    from django.core import signing

    return signing.dumps({"uid": user.pk, "p": "resource-upload"}, salt=UPLOAD_TICKET_SALT)


def user_for_upload_ticket(ticket: str | None):
    """The user a still-valid ticket was issued to, if they may still upload.

    None once the ticket expires, or once the user loses media.add (role
    change, removal from the team, suspension) or asks to delete the account.
    """
    from django.contrib.auth import get_user_model
    from django.core import signing

    if not ticket:
        return None
    try:
        data = signing.loads(ticket, salt=UPLOAD_TICKET_SALT, max_age=UPLOAD_TICKET_MAX_AGE)
    except signing.BadSignature:
        return None
    if not isinstance(data, dict) or data.get("p") != "resource-upload":
        return None
    # Still allowed to upload, and not an account being deleted.
    user = get_user_model().objects.filter(
        pk=data.get("uid"), is_active=True, deletion_scheduled_at__isnull=True
    ).first()
    if user is None or not user_has(user, "media.add"):
        return None
    return user


_MediaAdd = require("media.add")


class MediaAddOrUploadTicket(AccessPermission):
    """media.add, or a browser holding a valid upload ticket (``?ticket=``)."""

    message = "You don't have permission to add Images & media library."

    def has_permission(self, request, view):
        if user_for_upload_ticket(request.query_params.get("ticket")) is not None:
            return True
        check = _MediaAdd()
        allowed = check.has_permission(request, view)
        if not allowed:
            self.message = check.message
        return allowed


# The old name, for any code still importing it.
IsStaffOrUploadTicket = MediaAddOrUploadTicket


class StudioResourceUploadTicketView(APIView):
    """A short-lived ticket for uploading one resource file from the browser (media.add)."""

    permission_classes = [ModulePermission]
    access_module = "media"

    def post(self, request):
        return Response(
            {"ticket": make_upload_ticket(request.user), "expires_in": UPLOAD_TICKET_MAX_AGE},
            status=status.HTTP_201_CREATED,
        )


class StudioResourceUploadView(APIView):
    """Store a resource file and return its link, name and size.

    Called by the website's server (staff token) or straight from Studio in
    the browser with an upload ticket, for files too big to pass through it.
    """

    permission_classes = [MediaAddOrUploadTicket]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        upload = request.FILES.get("file")
        if not upload:
            return Response({"detail": "Choose a file to upload."}, status=status.HTTP_400_BAD_REQUEST)
        name = os.path.basename(str(upload.name or "file"))
        extension = os.path.splitext(name)[1].lower()
        if extension not in ALLOWED_EXTENSIONS:
            return Response(
                {"detail": "Upload a PDF, Word, Excel, PowerPoint, CSV or image file."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if upload.size > MAX_FILE_MB * 1024 * 1024:
            return Response(
                {"detail": f"Files must be {MAX_FILE_MB} MB or smaller."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        unavailable = Response(
            {"detail": "File storage is not configured on the server."},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
        if not precon_asset_storage_configured():
            return unavailable
        try:
            url = upload_precon_asset(upload, folder="site/resources")
        except PreconAssetStorageError:
            logger.exception("Resource upload failed")
            return Response(
                {"detail": "The file could not be stored. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except RuntimeError:
            return unavailable
        return Response({"url": url, "name": name, "size": upload.size}, status=status.HTTP_201_CREATED)
