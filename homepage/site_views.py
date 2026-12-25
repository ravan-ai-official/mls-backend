"""Staff and public APIs for the admin site console."""

from __future__ import annotations

import logging

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from PIL import Image, UnidentifiedImageError
from rest_framework import status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from mls.services.precon_assets import (
    PreconAssetStorageError,
    precon_asset_storage_configured,
    upload_precon_asset,
)
from access.permissions import ModulePermission

from .models import SiteContent, SiteContentRevision
from .site_content import (
    KEYS,
    SCHEMA_VERSION,
    SiteValidationError,
    default_documents,
    inject_missing_homepage_sections,
    validate_document,
)

logger = logging.getLogger(__name__)

MAX_REVISIONS = 20
HERO_MIN = (1600, 900)
SECTION_MIN = (800, 450)
# Brokerage and partner logos are small marks, not photos.
LOGO_MIN = (120, 40)
# Reviewer photos are shown as small circles.
AVATAR_MIN = (120, 120)
# Footer social icons are drawn at 13px; 32px keeps an upload sharp.
ICON_MIN = (32, 32)
MAX_UPLOAD_MB = 8


def ensure_documents() -> None:
    defaults = default_documents()
    now = timezone.now()
    for key in KEYS:
        SiteContent.objects.get_or_create(
            key=key,
            defaults={
                "draft": defaults[key],
                "published": defaults[key],
                "schema_version": SCHEMA_VERSION,
                "published_at": now,
            },
        )


def _stamp(value) -> str | None:
    return value.isoformat() if value else None


def _payload(row: SiteContent) -> dict:
    return {
        "key": row.key,
        "draft": row.draft,
        "published": row.published,
        "schema_version": row.schema_version,
        "updated_at": _stamp(row.updated_at),
        "published_at": _stamp(row.published_at),
        "dirty": row.draft != row.published,
    }


def _expected_matches(row: SiteContent, raw) -> bool:
    if not raw or not isinstance(raw, str):
        return False
    expected = parse_datetime(raw)
    if expected is None or row.updated_at is None:
        return False
    if timezone.is_naive(expected):
        expected = timezone.make_aware(expected, timezone.get_current_timezone())
    return abs((row.updated_at - expected).total_seconds()) < 1


def _conflict(row: SiteContent) -> Response:
    return Response(
        {
            "detail": "Someone else saved a newer draft. Reload to see their changes.",
            "updated_at": _stamp(row.updated_at),
        },
        status=status.HTTP_409_CONFLICT,
    )


def _invalid(exc: SiteValidationError) -> Response:
    return Response(
        {"detail": "Fix the highlighted fields before saving.", "fields": exc.fields},
        status=status.HTTP_400_BAD_REQUEST,
    )


class PublicSiteContentView(APIView):
    """Published document only. Anonymous, so a stale cookie cannot block the homepage."""

    permission_classes = [AllowAny]
    authentication_classes: list = []

    def get(self, request, key: str):
        if key not in KEYS:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        ensure_documents()
        row = get_object_or_404(SiteContent, key=key)
        document = row.published
        if key == "homepage":
            document = inject_missing_homepage_sections(document)
        return Response({"key": row.key, "document": document, "published_at": _stamp(row.published_at)})


class StudioSiteContentView(APIView):
    """GET the draft and published document (site_content.view); PUT saves the draft (site_content.edit)."""

    permission_classes = [ModulePermission]
    access_module = "site_content"

    def get(self, request, key: str):
        if key not in KEYS:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        ensure_documents()
        row = get_object_or_404(SiteContent, key=key)
        payload = _payload(row)
        if key == "homepage":
            payload["draft"] = inject_missing_homepage_sections(payload["draft"])
            payload["published"] = inject_missing_homepage_sections(payload["published"])
        return Response(payload)

    def put(self, request, key: str):
        if key not in KEYS:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        ensure_documents()
        row = get_object_or_404(SiteContent, key=key)
        if not _expected_matches(row, request.data.get("expected_updated_at")):
            return _conflict(row)
        try:
            cleaned = validate_document(key, request.data.get("draft"))
        except SiteValidationError as exc:
            return _invalid(exc)
        row.draft = cleaned
        row.schema_version = SCHEMA_VERSION
        row.updated_by = request.user
        row.save(update_fields=["draft", "schema_version", "updated_by", "updated_at"])
        row.refresh_from_db()
        return Response(_payload(row))


class StudioSitePublishView(APIView):
    """Make the draft live (site_content.publish)."""

    permission_classes = [ModulePermission]
    access_module = "site_content"
    access_actions = {"POST": "publish"}

    def post(self, request, key: str):
        if key not in KEYS:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        ensure_documents()
        row = get_object_or_404(SiteContent, key=key)
        if not _expected_matches(row, request.data.get("expected_updated_at")):
            return _conflict(row)
        try:
            cleaned = validate_document(key, row.draft)
        except SiteValidationError as exc:
            return _invalid(exc)
        with transaction.atomic():
            SiteContentRevision.objects.create(
                content=row,
                snapshot=row.published,
                created_by=request.user,
            )
            stale = list(
                SiteContentRevision.objects.filter(content=row).order_by("-created_at").values_list("id", flat=True)[MAX_REVISIONS:]
            )
            if stale:
                SiteContentRevision.objects.filter(id__in=stale).delete()
            row.draft = cleaned
            row.published = cleaned
            row.published_at = timezone.now()
            row.updated_by = request.user
            row.schema_version = SCHEMA_VERSION
            row.save(update_fields=["draft", "published", "published_at", "updated_by", "schema_version", "updated_at"])
        row.refresh_from_db()
        return Response(_payload(row))


class StudioSiteDiscardView(APIView):
    """Throw away draft changes (site_content.edit)."""

    permission_classes = [ModulePermission]
    access_module = "site_content"
    access_actions = {"POST": "edit"}

    def post(self, request, key: str):
        if key not in KEYS:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        ensure_documents()
        row = get_object_or_404(SiteContent, key=key)
        if not _expected_matches(row, request.data.get("expected_updated_at")):
            return _conflict(row)
        row.draft = row.published
        row.updated_by = request.user
        row.save(update_fields=["draft", "updated_by", "updated_at"])
        row.refresh_from_db()
        return Response(_payload(row))


class StudioSiteRevisionListView(APIView):
    permission_classes = [ModulePermission]
    access_module = "site_content"

    def get(self, request, key: str):
        if key not in KEYS:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        ensure_documents()
        row = get_object_or_404(SiteContent, key=key)
        revisions = row.revisions.select_related("created_by")[:MAX_REVISIONS]
        return Response({
            "results": [
                {
                    "id": revision.id,
                    "created_at": _stamp(revision.created_at),
                    "created_by": getattr(revision.created_by, "email", "") or "",
                }
                for revision in revisions
            ]
        })


class StudioSiteRestoreView(APIView):
    """Copy a published snapshot back into the draft. It does not go live until publish.

    Changes only the draft, so it needs site_content.edit.
    """

    permission_classes = [ModulePermission]
    access_module = "site_content"
    access_actions = {"POST": "edit"}

    def post(self, request, key: str):
        if key not in KEYS:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        ensure_documents()
        row = get_object_or_404(SiteContent, key=key)
        if not _expected_matches(row, request.data.get("expected_updated_at")):
            return _conflict(row)
        revision = get_object_or_404(SiteContentRevision, content=row, pk=request.data.get("revision_id"))
        try:
            cleaned = validate_document(key, revision.snapshot)
        except SiteValidationError as exc:
            return _invalid(exc)
        row.draft = cleaned
        row.updated_by = request.user
        row.save(update_fields=["draft", "updated_by", "updated_at"])
        row.refresh_from_db()
        return Response(_payload(row))


class StudioSiteMediaView(APIView):
    """Image upload for hero and section photos and logos. Dimensions are checked before storage.

    Needs media.add.
    """

    permission_classes = [ModulePermission]
    access_module = "media"
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        upload = request.FILES.get("file")
        if not upload:
            return Response({"detail": "Choose an image to upload."}, status=status.HTTP_400_BAD_REQUEST)
        if upload.size > MAX_UPLOAD_MB * 1024 * 1024:
            return Response(
                {"detail": f"Images must be {MAX_UPLOAD_MB} MB or smaller."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        role = (request.query_params.get("role") or request.data.get("role") or "section").strip()
        minimum = {"hero": HERO_MIN, "logo": LOGO_MIN, "avatar": AVATAR_MIN, "icon": ICON_MIN}.get(role, SECTION_MIN)
        try:
            with Image.open(upload) as image:
                width, height = image.size
                image.verify()
        except (UnidentifiedImageError, OSError):
            return Response({"detail": "Upload a JPEG, PNG, or WebP image."}, status=status.HTTP_400_BAD_REQUEST)
        if width < minimum[0] or height < minimum[1]:
            return Response(
                {"detail": f"Use an image at least {minimum[0]}×{minimum[1]} pixels so it stays sharp."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        upload.seek(0)
        if not precon_asset_storage_configured():
            return Response(
                {
                    "detail": (
                        "Media storage is not configured on the server. "
                        "Set GS_BUCKET_NAME (preferred) or Cloudinary credentials."
                    )
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        try:
            url = upload_precon_asset(upload, folder="site/studio")
        except PreconAssetStorageError:
            logger.exception("Site image upload failed")
            return Response(
                {"detail": "The image could not be stored. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except RuntimeError:
            return Response(
                {
                    "detail": (
                        "Media storage is not configured on the server. "
                        "Set GS_BUCKET_NAME (preferred) or Cloudinary credentials."
                    )
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if not (url.startswith("https://") or url.startswith("http://")):
            return Response({"detail": "Storage returned an unusable link."}, status=status.HTTP_502_BAD_GATEWAY)
        return Response(
            {"url": url, "width": width, "height": height},
            status=status.HTTP_201_CREATED,
        )
