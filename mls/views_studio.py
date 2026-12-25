"""Staff Studio endpoints (scope #2d): pre-con projects and listing submission review.

Access comes from Studio roles (``access.permissions``): the pre-con views
need ``precon.*`` and the review views ``submissions.*``. The method sets the
base action (GET view, POST add, PATCH edit, DELETE delete); a body that
changes what is public also needs publish, unpublish or archive, checked in
the view (``_check_precon_status`` / ``_check_decision``).
"""
import logging
import mimetypes
from urllib.parse import urlparse

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Max, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.text import slugify
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from mls.models import Attachment, Content, ContentMeta, ListingSubmission, PreComProperty
from mls.services.precon_assets import (
    ATTACHMENT_URL_MAX_LENGTH,
    PreconAssetStorageError,
    precon_asset_storage_configured,
    upload_precon_asset,
)
from mls.serializers_studio import (
    StudioPreconDetailSerializer,
    StudioPreconListSerializer,
    StudioPreconWriteSerializer,
    StudioSubmissionDetailSerializer,
    StudioSubmissionListSerializer,
    StudioSubmissionUpdateSerializer,
    SubmissionDecisionSerializer,
)
from mls.services.assignment_geocode import ensure_assignment_coordinates, refresh_assignment_coordinates
from mls.services.precon_geocode import ensure_precon_coordinates
from mls.services.precon_search_index import sync_precon_search_fields
from mls.services.submission_notifications import send_owner_withdrawal_email, send_submission_decision_email
from access.permissions import ModulePermission, check, require

logger = logging.getLogger(__name__)

# Studio-created projects take wp_ids from here up, clear of WordPress imports.
STUDIO_WP_ID_FLOOR = 10_000_000

PRECON_CONTENT_FIELDS = {"title": "title", "slug": "slug", "status": "status", "body": "content", "excerpt": "excerpt"}
PRECON_PROPERTY_FIELDS = (
    "price", "bedrooms", "bathrooms", "garages", "area", "lot_size", "latitude", "longitude",
    "address", "developer_name", "sales_stage", "is_featured", "featured_order",
)


class StudioPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 100


def _infer_mime_type(url: str) -> str:
    guessed, _ = mimetypes.guess_type(urlparse(url or "").path)
    return guessed or "application/octet-stream"


def _next_wp_id() -> int:
    current = Content.objects.aggregate(top=Max("wp_id"))["top"] or 0
    return max(current, STUDIO_WP_ID_FLOOR) + 1


def _precon_queryset():
    return PreComProperty.objects.select_related("content").prefetch_related(
        "content__attachments", "content__meta"
    )


def _check_precon_status(request, current: str | None, data: dict) -> None:
    """403 unless the user may make the status change in ``data``.

    ``current`` is the project's status now (None when creating). Going live
    needs precon.publish, leaving "publish" for draft / private / pending
    needs precon.unpublish, and archiving or restoring needs precon.archive.
    """
    new = data.get("status")
    if new is None or new == current:
        return
    if Content.ARCHIVED in (new, current):
        check(request, "precon.archive")
    if new == Content.PUBLISH:
        check(request, "precon.publish")
    elif current == Content.PUBLISH and new != Content.ARCHIVED:
        check(request, "precon.unpublish")


@transaction.atomic
def save_precon(instance: PreComProperty | None, data: dict) -> PreComProperty:
    """Create or update a project with its Content, attachments and meta."""
    if instance is None:
        title = data["title"].strip()
        content = Content(
            wp_id=_next_wp_id(),
            content_type=Content.PROPERTY,
            title=title,
            slug=data.get("slug") or slugify(title)[:500] or "project",
            status=data.get("status") or Content.DRAFT,
            content=data.get("body", ""),
            excerpt=data.get("excerpt", ""),
        )
        # The public list sorts by published_at; stamp the first publication.
        if content.status == Content.PUBLISH and content.published_at is None:
            content.published_at = timezone.now()
        content.save()
        # ``create_precom_property_for_content`` may already have inserted the
        # row on Content post_save — reuse it so the OneToOne does not collide.
        instance, _ = PreComProperty.objects.get_or_create(content=content)
    else:
        content = instance.content
        for key, field in PRECON_CONTENT_FIELDS.items():
            if key in data:
                setattr(content, field, data[key])
        if "slug" in data and not data["slug"]:
            content.slug = slugify(content.title)[:500] or "project"
        if content.status == Content.PUBLISH and content.published_at is None:
            content.published_at = timezone.now()
        content.save()

    for field in PRECON_PROPERTY_FIELDS:
        if field in data:
            value = data[field]
            setattr(instance, field, "" if value is None and field in ("address", "developer_name", "sales_stage") else value)
    if not instance.is_featured:
        instance.featured_order = None
    instance.save()

    if "attachments" in data:
        content.attachments.all().delete()
        Attachment.objects.bulk_create(
            [
                Attachment(
                    content=content,
                    url=item["url"],
                    title=item.get("title", "")[:255],
                    mime_type=(item.get("mime_type") or _infer_mime_type(item["url"]))[:100],
                )
                for item in data["attachments"]
            ]
        )

    for key, value in (data.get("meta") or {}).items():
        if value is None or str(value).strip() == "":
            ContentMeta.objects.filter(content=content, key=key).delete()
        else:
            ContentMeta.objects.update_or_create(content=content, key=key, defaults={"value": str(value)})

    # Signals already re-sync per meta row; one final pass after every row is
    # written makes the derived price / size / closing columns deterministic.
    sync_precon_search_fields(instance)
    instance.refresh_from_db()
    return instance


class StudioPreconListCreateAPIView(APIView):
    """GET: every project, any status (``?q=``, ``?status=``, ``?page=``). POST: create one."""

    permission_classes = [ModulePermission]
    access_module = "precon"

    def get(self, request):
        params = request.query_params
        qs = (
            PreComProperty.objects.select_related("content")
            .prefetch_related("content__attachments")
            .annotate(assignment_count=Count("assignment_submissions", distinct=True))
            .order_by(F("content__published_at").desc(nulls_first=True), "-id")
        )
        query = (params.get("q") or "").strip()[:120]
        if query:
            filters = Q(content__title__icontains=query) | Q(address__icontains=query) | Q(
                developer_name__icontains=query
            )
            if query.isdigit():
                filters |= Q(pk=int(query))
            qs = qs.filter(filters)
        wanted = (params.get("status") or "").strip()
        if wanted:
            qs = qs.filter(content__status=wanted)
        if params.get("featured") == "1":
            qs = qs.filter(is_featured=True).order_by(F("featured_order").asc(nulls_last=True), "-id")

        paginator = StudioPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        return paginator.get_paginated_response(StudioPreconListSerializer(page, many=True).data)

    def post(self, request):
        serializer = StudioPreconWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        _check_precon_status(request, None, serializer.validated_data)
        try:
            instance = save_precon(None, serializer.validated_data)
        except IntegrityError:
            # Two creates raced for the same wp_id; one retry picks the next free one.
            try:
                instance = save_precon(None, serializer.validated_data)
            except IntegrityError:
                logger.exception("Studio pre-con create hit a uniqueness conflict twice")
                return Response(
                    {"detail": "Could not create that project. Try a different name or slug."},
                    status=status.HTTP_409_CONFLICT,
                )
        ensure_precon_coordinates(instance)
        instance = _precon_queryset().get(pk=instance.pk)
        return Response(StudioPreconDetailSerializer(instance).data, status=status.HTTP_201_CREATED)


class StudioPreconDetailAPIView(APIView):
    permission_classes = [ModulePermission]
    access_module = "precon"

    def get(self, request, pk):
        instance = get_object_or_404(_precon_queryset(), pk=pk)
        return Response(StudioPreconDetailSerializer(instance).data)

    def patch(self, request, pk):
        instance = get_object_or_404(_precon_queryset(), pk=pk)
        serializer = StudioPreconWriteSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        _check_precon_status(request, instance.content.status, serializer.validated_data)
        instance = save_precon(instance, serializer.validated_data)
        # Outside save_precon's transaction: an address lookup is a network call.
        ensure_precon_coordinates(instance)
        instance = _precon_queryset().get(pk=pk)
        return Response(StudioPreconDetailSerializer(instance).data)

    def delete(self, request, pk):
        instance = get_object_or_404(PreComProperty.objects.select_related("content"), pk=pk)
        # Deleting would cascade away lead records; archiving keeps them.
        leads = instance.floor_plan_intents.count()
        if leads:
            return Response(
                {
                    "detail": f"This project has {leads} floor plan request(s) from buyers. "
                    "Archive it instead so those leads are kept."
                },
                status=status.HTTP_409_CONFLICT,
            )
        instance.content.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class StudioPreconAssetUploadAPIView(APIView):
    """POST a photo or PDF (``file``); stores it in GCS (or Cloudinary fallback) and returns its URL."""

    # Uploads belong to a project being created or edited.
    permission_classes = [require("precon.add", "precon.edit", any_of=True)]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        upload = request.FILES.get("file")
        if not upload:
            return Response({"detail": "Choose a file to upload."}, status=status.HTTP_400_BAD_REQUEST)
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
        max_mb = settings.PRECON_ASSET_MAX_UPLOAD_MB
        if upload.size > max_mb * 1024 * 1024:
            return Response({"detail": f"Files must be {max_mb} MB or smaller."}, status=status.HTTP_400_BAD_REQUEST)

        supplied = str(getattr(upload, "content_type", "") or "").lower()
        mime_type = supplied if supplied.startswith("image/") or supplied == "application/pdf" else _infer_mime_type(upload.name)
        if not (mime_type.startswith("image/") or mime_type == "application/pdf"):
            return Response(
                {"detail": "Upload a JPEG, PNG, WebP, GIF or PDF file."}, status=status.HTTP_400_BAD_REQUEST
            )

        try:
            url = upload_precon_asset(upload, folder="precon/studio")
        except PreconAssetStorageError:
            logger.exception("Studio pre-con upload failed")
            return Response(
                {"detail": "The file could not be stored. Please try again."}, status=status.HTTP_502_BAD_GATEWAY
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
        if not url or len(url) > ATTACHMENT_URL_MAX_LENGTH:
            return Response({"detail": "Storage returned an unusable link."}, status=status.HTTP_502_BAD_GATEWAY)
        return Response(
            {"url": url, "mime_type": mime_type, "title": upload.name[:255]}, status=status.HTTP_201_CREATED
        )


# --------------------------------------------------------------------------
# Submission review
# --------------------------------------------------------------------------

Status = ListingSubmission.Status

# Review queue tabs. Drafts and withdrawals are the owner's, never listed.
QUEUE_FILTERS = {
    "open": [Status.SUBMITTED, Status.UNDER_REVIEW],
    "needs_changes": [Status.NEEDS_CHANGES],
    "approved": [Status.APPROVED],
    "rejected": [Status.REJECTED],
    "all": [Status.SUBMITTED, Status.UNDER_REVIEW, Status.NEEDS_CHANGES, Status.APPROVED, Status.REJECTED],
    # Taken off the site by staff but kept; restorable.
    "archived": [Status.ARCHIVED],
}

# Which decisions a reviewer may make from each status.
ALLOWED_DECISIONS = {
    Status.SUBMITTED: {Status.UNDER_REVIEW, Status.NEEDS_CHANGES, Status.APPROVED, Status.REJECTED},
    Status.UNDER_REVIEW: {Status.NEEDS_CHANGES, Status.APPROVED, Status.REJECTED},
    Status.NEEDS_CHANGES: {Status.APPROVED, Status.REJECTED},
    # Unpublishing an approved listing, or sending it back for edits.
    Status.APPROVED: {Status.NEEDS_CHANGES, Status.REJECTED},
    Status.REJECTED: {Status.UNDER_REVIEW},
    # Restore an archived listing: straight back live, or back into review.
    Status.ARCHIVED: {Status.APPROVED, Status.UNDER_REVIEW},
}
NOTE_REQUIRED = {Status.NEEDS_CHANGES, Status.REJECTED}
# Owners' withdrawal requests: listed by request, whatever the status.
WITHDRAWAL_QUEUE = "withdrawals"


def _withdrawal_pending(submission) -> bool:
    """The owner asked to withdraw and staff haven't deactivated, archived or dismissed it."""
    return bool(getattr(submission, "withdrawal_requested_at", None)) and submission.status not in (
        Status.WITHDRAWN,
        Status.ARCHIVED,
    )


def _pending_withdrawals(queryset):
    return queryset.filter(withdrawal_requested_at__isnull=False).exclude(status__in=[Status.WITHDRAWN, Status.ARCHIVED])


def _allowed_decisions(submission) -> list[str]:
    """Review decisions, plus Withdraw while the owner's request is pending.

    Staff can archive any listing (it leaves the public site, the record stays).
    """
    allowed = set(ALLOWED_DECISIONS.get(submission.status, ()))
    if submission.status not in (Status.ARCHIVED, Status.DRAFT):
        allowed.add(Status.ARCHIVED)
    if _withdrawal_pending(submission):
        allowed.add(Status.WITHDRAWN)
        # The owner asked to take it down: deactivate or dismiss the request
        # before anyone can publish it.
        allowed.discard(Status.APPROVED)
    return sorted(allowed)


def _submission_queryset():
    return ListingSubmission.objects.select_related(
        "precon_property__content", "submitted_by", "reviewed_by"
    ).prefetch_related("media")


def _check_decision(request, current: str, decision: str) -> None:
    """403 unless the user may move a submission from ``current`` to ``decision``.

    Approving publishes (submissions.publish). Deactivating on the owner's
    request, or moving an approved listing anywhere but the archive,
    unpublishes (submissions.unpublish). Archiving, and restoring from the
    archive, needs submissions.archive. Other review moves are edits, which
    the view's base permission already covers.
    """
    if Status.ARCHIVED in (decision, current):
        check(request, "submissions.archive")
    if decision == Status.APPROVED:
        check(request, "submissions.publish")
    elif decision == Status.WITHDRAWN or (current == Status.APPROVED and decision != Status.ARCHIVED):
        check(request, "submissions.unpublish")


class StudioSubmissionListAPIView(APIView):
    """Review queue. ``?queue=open|needs_changes|approved|rejected|all|withdrawals``, ``?purpose=``, ``?q=``."""

    permission_classes = [ModulePermission]
    access_module = "submissions"

    def get(self, request):
        params = request.query_params
        queue = params.get("queue") if params.get("queue") in {*QUEUE_FILTERS, WITHDRAWAL_QUEUE} else "open"
        base = ListingSubmission.objects.all()
        purpose = (params.get("purpose") or "").strip()
        if purpose in ListingSubmission.Purpose.values:
            base = base.filter(purpose=purpose)
        query = (params.get("q") or "").strip()[:120]
        if query:
            filters = (
                Q(address_line_1__icontains=query)
                | Q(city__icontains=query)
                | Q(project_name__icontains=query)
                | Q(contact_name__icontains=query)
                | Q(contact_email__icontains=query)
            )
            if query.isdigit():
                filters |= Q(pk=int(query))
            base = base.filter(filters)

        counts = {
            key: base.filter(status__in=statuses).count() for key, statuses in QUEUE_FILTERS.items()
        }
        counts[WITHDRAWAL_QUEUE] = _pending_withdrawals(base).count()
        if queue == WITHDRAWAL_QUEUE:
            # Oldest request first: each one is due within 24 hours.
            qs = _submission_queryset().filter(pk__in=_pending_withdrawals(base).values("pk")).order_by(
                "withdrawal_requested_at", "id"
            )
        else:
            qs = (
                _submission_queryset()
                .filter(pk__in=base.filter(status__in=QUEUE_FILTERS[queue]).values("pk"))
                # Oldest first for open work (first in, first reviewed); newest first otherwise.
                .order_by(
                    F("submitted_at").asc(nulls_last=True) if queue == "open" else F("submitted_at").desc(nulls_last=True),
                    "id",
                )
            )
        paginator = StudioPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        response = paginator.get_paginated_response(StudioSubmissionListSerializer(page, many=True).data)
        response.data["counts"] = counts
        response.data["queue"] = queue
        return response


class StudioSubmissionDetailAPIView(APIView):
    permission_classes = [ModulePermission]
    access_module = "submissions"

    def get(self, request, pk):
        submission = get_object_or_404(_submission_queryset().exclude(status=Status.DRAFT), pk=pk)
        data = StudioSubmissionDetailSerializer(submission).data
        data["allowed_decisions"] = _allowed_decisions(submission)
        return Response(data)

    def patch(self, request, pk):
        """Staff corrections to the submitted details (any status but draft).

        An approved assignment is live, so the edit shows on its public page.
        """
        submission = get_object_or_404(_submission_queryset().exclude(status=Status.DRAFT), pk=pk)
        serializer = StudioSubmissionUpdateSerializer(submission, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        changed = list(serializer.validated_data.keys())
        if changed:
            for field, value in serializer.validated_data.items():
                setattr(submission, field, value)
            submission.save(update_fields=[*changed, "updated_at"])
            refresh_assignment_coordinates(submission, changed)
        submission = _submission_queryset().get(pk=pk)
        data = StudioSubmissionDetailSerializer(submission).data
        data["allowed_decisions"] = _allowed_decisions(submission)
        return Response(data)

    def delete(self, request, pk):
        """Permanently remove a submission (and its media) from the Studio."""
        submission = get_object_or_404(_submission_queryset().exclude(status=Status.DRAFT), pk=pk)
        for media in submission.media.all():
            if media.file:
                try:
                    media.file.delete(save=False)
                except Exception:  # noqa: BLE001 — keep deleting the row even if storage fails
                    logger.warning("Could not delete media file for submission %s", pk, exc_info=True)
        submission.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class StudioSubmissionDecisionAPIView(APIView):
    """POST {status, review_note, precon_property?, notify?}: record a review decision.

    submissions.edit, plus publish / unpublish / archive for the decision
    (``_check_decision``).
    """

    permission_classes = [ModulePermission]
    access_module = "submissions"
    access_actions = {"POST": "edit"}

    def post(self, request, pk):
        submission = get_object_or_404(_submission_queryset(), pk=pk)
        serializer = SubmissionDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        decision = data["status"]
        _check_decision(request, submission.status, decision)

        if decision == Status.APPROVED and _withdrawal_pending(submission):
            return Response(
                {"detail": "The owner asked to withdraw this listing. Deactivate it or dismiss the request first."},
                status=status.HTTP_409_CONFLICT,
            )
        if decision not in _allowed_decisions(submission):
            return Response(
                {"detail": f"A {Status(submission.status).label.lower()} submission can't be moved to that status."},
                status=status.HTTP_409_CONFLICT,
            )
        note = data.get("review_note", "").strip()
        if decision in NOTE_REQUIRED and not note:
            return Response(
                {"review_note": ["Tell the submitter what to change or why it was declined."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        was_pending = _withdrawal_pending(submission)
        restoring = submission.status == Status.ARCHIVED
        submission.status = decision
        submission.review_note = note
        submission.reviewed_by = request.user
        # reviewed_at doubles as the public "published" date, so approval stamps it last.
        submission.reviewed_at = timezone.now()
        fields = ["status", "review_note", "reviewed_by", "reviewed_at", "updated_at"]
        if "precon_property" in data:
            submission.precon_property = data["precon_property"]
            fields.append("precon_property")
        # Archiving takes the listing off the site, which is what the owner asked
        # for; restoring an archived listing drops a request it already settled.
        settles_request = (decision == Status.ARCHIVED and was_pending) or (
            restoring and submission.withdrawal_requested_at is not None
        )
        if settles_request:
            submission.withdrawal_requested_at = None
            submission.withdrawal_reason = ""
            fields += ["withdrawal_requested_at", "withdrawal_reason"]
        submission.save(update_fields=fields)
        if decision == Status.APPROVED and submission.purpose == ListingSubmission.Purpose.ASSIGNMENT:
            # Live now: it needs a pin for map search and "View on map".
            ensure_assignment_coordinates(submission)

        if decision == Status.ARCHIVED and was_pending:
            # The owner is always told their request was carried out.
            emailed = send_owner_withdrawal_email(submission, "archived")
        elif decision == Status.WITHDRAWN and was_pending:
            emailed = send_submission_decision_email(submission)
        else:
            emailed = send_submission_decision_email(submission) if data.get("notify", True) else False
        submission = _submission_queryset().get(pk=pk)
        payload = StudioSubmissionDetailSerializer(submission).data
        payload["allowed_decisions"] = _allowed_decisions(submission)
        payload["emailed"] = emailed
        return Response(payload)


class StudioSubmissionWithdrawalDismissAPIView(APIView):
    """POST: clear an owner's withdrawal request without deactivating the listing.

    For when staff contacted the owner and the listing should stay as it is,
    so it needs submissions.edit only.
    """

    permission_classes = [ModulePermission]
    access_module = "submissions"
    access_actions = {"POST": "edit"}

    def post(self, request, pk):
        submission = get_object_or_404(_submission_queryset().exclude(status=Status.DRAFT), pk=pk)
        if submission.withdrawal_requested_at is not None:
            submission.withdrawal_requested_at = None
            submission.withdrawal_reason = ""
            submission.save(update_fields=["withdrawal_requested_at", "withdrawal_reason", "updated_at"])
            # Tell the owner, so the banner disappearing isn't the only sign.
            send_owner_withdrawal_email(submission, "dismissed")
        data = StudioSubmissionDetailSerializer(submission).data
        data["allowed_decisions"] = _allowed_decisions(submission)
        return Response(data)


class StudioSubmissionFeatureAPIView(APIView):
    """PATCH {is_featured, featured_order}: pin an assignment to the homepage rail (submissions.edit)."""

    permission_classes = [ModulePermission]
    access_module = "submissions"

    def patch(self, request, pk):
        submission = get_object_or_404(
            _submission_queryset().filter(purpose=ListingSubmission.Purpose.ASSIGNMENT).exclude(status=Status.DRAFT),
            pk=pk,
        )
        featured = bool(request.data.get("is_featured"))
        raw_order = request.data.get("featured_order")
        order = None
        if featured and raw_order not in (None, ""):
            try:
                order = int(raw_order)
            except (TypeError, ValueError):
                order = -1
            if order < 1 or order > 999:
                return Response(
                    {"featured_order": ["Use a whole number from 1 to 999, or leave blank."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        submission.is_featured = featured
        submission.featured_order = order if featured else None
        submission.save(update_fields=["is_featured", "featured_order", "updated_at"])
        submission = _submission_queryset().get(pk=pk)
        payload = StudioSubmissionDetailSerializer(submission).data
        payload["allowed_decisions"] = _allowed_decisions(submission)
        return Response(payload)


class StudioSubmissionLinkAPIView(APIView):
    """PATCH {precon_property: id | null}: link an assignment to a project without a decision."""

    permission_classes = [ModulePermission]
    access_module = "submissions"

    def patch(self, request, pk):
        submission = get_object_or_404(_submission_queryset().exclude(status=Status.DRAFT), pk=pk)
        raw = request.data.get("precon_property")
        if raw in (None, ""):
            submission.precon_property = None
        else:
            try:
                submission.precon_property = PreComProperty.objects.get(pk=int(raw))
            except (TypeError, ValueError, PreComProperty.DoesNotExist):
                return Response({"precon_property": ["Project not found."]}, status=status.HTTP_400_BAD_REQUEST)
        submission.save(update_fields=["precon_property", "updated_at"])
        submission = _submission_queryset().get(pk=pk)
        payload = StudioSubmissionDetailSerializer(submission).data
        payload["allowed_decisions"] = _allowed_decisions(submission)
        return Response(payload)
