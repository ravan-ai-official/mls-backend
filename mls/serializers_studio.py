"""Serializers for the staff Studio (scope #2d): pre-con projects and submission review."""
import re

from rest_framework import serializers

from mls.models import Content, ListingSubmission, ListingSubmissionMedia, PreComProperty
from mls.serializers_precon import _featured_image_url
from mls.serializers import clean_text_list, is_condo_apartment
from mls.services.precon_form import FormMetaError, clean_form_meta

# Content statuses a Studio editor can choose. "active" is legacy-only.
PRECON_EDITABLE_STATUSES = [Content.DRAFT, Content.PUBLISH, Content.PRIVATE, Content.ARCHIVED]
META_KEY_RE = re.compile(r"^[a-z0-9_]{1,100}$")
MAX_ATTACHMENTS = 60


# --------------------------------------------------------------------------
# Pre-con projects
# --------------------------------------------------------------------------


class StudioPreconListSerializer(serializers.ModelSerializer):
    title = serializers.CharField(source="content.title", read_only=True)
    slug = serializers.CharField(source="content.slug", read_only=True)
    status = serializers.CharField(source="content.status", read_only=True)
    published_at = serializers.DateTimeField(source="content.published_at", read_only=True)
    featured_image_url = serializers.SerializerMethodField()
    assignment_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = PreComProperty
        fields = [
            "id", "title", "slug", "status", "published_at", "address", "price",
            "developer_name", "sales_stage", "is_featured", "featured_order",
            "featured_image_url", "assignment_count",
        ]

    def get_featured_image_url(self, obj):
        return _featured_image_url(obj)


class StudioPreconDetailSerializer(StudioPreconListSerializer):
    """Everything the editor shows, including gated document links."""

    wp_id = serializers.IntegerField(source="content.wp_id", read_only=True)
    body = serializers.CharField(source="content.content", read_only=True)
    excerpt = serializers.CharField(source="content.excerpt", read_only=True)
    attachments = serializers.SerializerMethodField()
    meta = serializers.SerializerMethodField()

    class Meta(StudioPreconListSerializer.Meta):
        fields = StudioPreconListSerializer.Meta.fields + [
            "wp_id", "body", "excerpt", "bedrooms", "bathrooms", "garages", "area",
            "lot_size", "latitude", "longitude", "updated_at", "attachments", "meta",
        ]

    def get_attachments(self, obj):
        return [
            {"id": a.id, "url": a.url, "mime_type": a.mime_type, "title": a.title}
            for a in sorted(obj.content.attachments.all(), key=lambda a: a.id)
        ]

    def get_meta(self, obj):
        return {m.key: m.value for m in obj.content.meta.all()}


class AttachmentInputSerializer(serializers.Serializer):
    # Matches Attachment.url (Cloudinary delivery URLs often exceed 200 chars).
    url = serializers.URLField(max_length=2000)
    title = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    mime_type = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")


class StudioPreconWriteSerializer(serializers.Serializer):
    """Create/update input. Every field is optional on PATCH (``partial=True``)."""

    title = serializers.CharField(max_length=500)
    slug = serializers.SlugField(max_length=500, required=False, allow_blank=True)
    status = serializers.ChoiceField(choices=PRECON_EDITABLE_STATUSES, required=False)
    body = serializers.CharField(required=False, allow_blank=True)
    excerpt = serializers.CharField(required=False, allow_blank=True)

    price = serializers.DecimalField(max_digits=15, decimal_places=2, required=False, allow_null=True, min_value=0)
    bedrooms = serializers.IntegerField(required=False, allow_null=True, min_value=0, max_value=50)
    bathrooms = serializers.DecimalField(max_digits=4, decimal_places=1, required=False, allow_null=True, min_value=0)
    garages = serializers.IntegerField(required=False, allow_null=True, min_value=0, max_value=50)
    area = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True, min_value=0)
    lot_size = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True, min_value=0)
    latitude = serializers.DecimalField(
        max_digits=10, decimal_places=7, required=False, allow_null=True, min_value=-90, max_value=90
    )
    longitude = serializers.DecimalField(
        max_digits=10, decimal_places=7, required=False, allow_null=True, min_value=-180, max_value=180
    )
    address = serializers.CharField(required=False, allow_blank=True)
    developer_name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    sales_stage = serializers.ChoiceField(
        choices=[c for c, _ in PreComProperty.SALES_STAGE_CHOICES], required=False, allow_blank=True
    )
    is_featured = serializers.BooleanField(required=False)
    featured_order = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=1000)

    # Full replacement, in display order: the first image is the cover.
    attachments = AttachmentInputSerializer(many=True, required=False, max_length=MAX_ATTACHMENTS)
    # Partial: keys sent with "" or null are removed, keys not sent are kept.
    meta = serializers.DictField(
        child=serializers.CharField(allow_blank=True, allow_null=True, trim_whitespace=True),
        required=False,
    )

    def validate_meta(self, value):
        bad = [key for key in value if not META_KEY_RE.match(key)]
        if bad:
            raise serializers.ValidationError(
                f"Detail keys use lowercase letters, digits and underscores: {', '.join(bad[:5])}"
            )
        return value

    def validate(self, attrs):
        # Home types and deposit structures are JSON; report problems on their
        # own key so the form can point at the right section.
        if attrs.get("meta"):
            try:
                attrs["meta"] = clean_form_meta(attrs["meta"])
            except FormMetaError as error:
                raise serializers.ValidationError({error.key: [str(error)]})
        return attrs


# --------------------------------------------------------------------------
# Submission review
# --------------------------------------------------------------------------


def _media_url(item):
    try:
        return item.file.url
    except (ValueError, AttributeError):
        return ""


class StudioSubmissionListSerializer(serializers.ModelSerializer):
    purpose_label = serializers.CharField(source="get_purpose_display", read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    submitter_type_label = serializers.CharField(source="get_submitter_type_display", read_only=True)
    cover_url = serializers.SerializerMethodField()
    photo_count = serializers.SerializerMethodField()
    precon_title = serializers.SerializerMethodField()

    class Meta:
        model = ListingSubmission
        fields = [
            "id", "purpose", "purpose_label", "status", "status_label", "submitter_type",
            "submitter_type_label", "address_line_1", "city", "project_name", "builder_name",
            "asking_price", "assignment_fee", "contact_name", "contact_email",
            "submitted_at", "reviewed_at", "precon_property", "precon_title",
            "cover_url", "photo_count", "is_featured", "featured_order",
            "withdrawal_requested_at", "withdrawal_reason", "archived_for_withdrawal",
            "status_before_archive", "status_changed_at",
        ]

    def _photos(self, obj):
        return [m for m in obj.media.all() if m.media_type == ListingSubmissionMedia.MediaType.PHOTO]

    def get_cover_url(self, obj):
        photos = self._photos(obj)
        return _media_url(photos[0]) if photos else None

    def get_photo_count(self, obj):
        return len(self._photos(obj))

    def get_precon_title(self, obj):
        precon = obj.precon_property
        return precon.content.title if precon and precon.content_id else None


class StudioSubmissionDetailSerializer(StudioSubmissionListSerializer):
    """The full private record: contact details, pricing and every document."""

    media = serializers.SerializerMethodField()
    submitted_by_email = serializers.EmailField(source="submitted_by.email", read_only=True)
    reviewed_by_email = serializers.SerializerMethodField()

    class Meta(StudioSubmissionListSerializer.Meta):
        fields = StudioSubmissionListSerializer.Meta.fields + [
            "address_line_2", "province", "postal_code", "country", "property_type",
            "ownership_title", "bedrooms", "bathrooms", "storeys", "floors", "parking",
            "locker", "garage", "lot_size", "maintenance_fees", "interior_area_sqft",
            "available_from", "description",
            "agreement_date", "occupancy_date", "original_purchase_price", "deposit_paid",
            "signing_amount",
            "consent_to_advertise", "contact_phone",
            "ownership_confirmed", "publication_consent", "review_note", "submitted_ip",
            "submitted_user_agent", "created_at", "updated_at", "media",
            "submitted_by_email", "reviewed_by_email",
            "incentives", "amenities", "key_features", "latitude", "longitude",
            "coordinates_manual",
        ]

    def get_media(self, obj):
        return [
            {
                "id": m.id,
                "media_type": m.media_type,
                "media_type_label": m.get_media_type_display(),
                "url": _media_url(m),
                "name": (m.file.name or "").rsplit("/", 1)[-1],
            }
            for m in obj.media.all()
        ]

    def get_reviewed_by_email(self, obj):
        return obj.reviewed_by.email if obj.reviewed_by_id else None


# Fields staff may correct on a submission. Status, consents, submitter
# identity and audit fields stay out: those record what the submitter did.
STUDIO_SUBMISSION_EDITABLE_FIELDS = [
    "address_line_1", "address_line_2", "city", "province", "postal_code",
    "property_type", "ownership_title", "bedrooms", "bathrooms", "storeys", "floors",
    "parking", "locker", "garage", "lot_size", "maintenance_fees", "interior_area_sqft",
    "asking_price", "available_from", "description", "project_name", "builder_name",
    "agreement_date", "occupancy_date", "original_purchase_price", "deposit_paid",
    "assignment_fee", "signing_amount", "contact_name", "contact_email", "contact_phone",
    "incentives", "amenities", "key_features", "latitude", "longitude",
]
# Same Ontario box the geocoder accepts (services/assignment_geocode.py).
PIN_LAT_RANGE = (41.5, 57.0)
PIN_LNG_RANGE = (-95.5, -74.0)
MONEY_FIELDS = (
    "asking_price", "maintenance_fees", "original_purchase_price", "deposit_paid", "assignment_fee",
    "signing_amount",
)


class StudioSubmissionUpdateSerializer(serializers.ModelSerializer):
    """PATCH body for staff edits. Partial: only the sent fields change."""

    class Meta:
        model = ListingSubmission
        fields = STUDIO_SUBMISSION_EDITABLE_FIELDS

    def validate_incentives(self, value):
        return clean_text_list(value, "incentives")

    def validate_amenities(self, value):
        return clean_text_list(value, "amenities")

    def validate_key_features(self, value):
        return clean_text_list(value, "key features")

    def validate(self, attrs):
        errors = {}
        for field in ("address_line_1", "city", "property_type", "contact_name", "contact_email", "contact_phone"):
            if field in attrs and not str(attrs[field] or "").strip():
                errors[field] = "This field is required."
        for field in MONEY_FIELDS:
            value = attrs.get(field)
            if value is not None and value < 0:
                errors[field] = "Enter an amount of zero or more."
        for field in ("bedrooms", "bathrooms"):
            value = attrs.get(field)
            if value is not None and (value < 0 or value > 50):
                errors[field] = "Enter a number from 0 to 50."
        errors.update(self._manual_pin(attrs))
        errors.update(self._assignment_layout(attrs))
        if errors:
            raise serializers.ValidationError(errors)
        return attrs

    def _manual_pin(self, attrs) -> dict:
        """Latitude and longitude come as a pair: both set (a manual pin) or
        both cleared (back to the address geocode). Sets coordinates_manual."""
        if "latitude" not in attrs and "longitude" not in attrs:
            return {}
        lat, lng = attrs.get("latitude"), attrs.get("longitude")
        if lat is None and lng is None:
            attrs["latitude"] = attrs["longitude"] = None
            attrs["coordinates_manual"] = False
            return {}
        errors = {}
        if lat is None:
            errors["latitude"] = "Enter the latitude too, or clear both."
        elif not PIN_LAT_RANGE[0] <= lat <= PIN_LAT_RANGE[1]:
            errors["latitude"] = "Enter an Ontario latitude, between 41.5 and 57."
        if lng is None:
            errors["longitude"] = "Enter the longitude too, or clear both."
        elif not PIN_LNG_RANGE[0] <= lng <= PIN_LNG_RANGE[1]:
            errors["longitude"] = "Enter an Ontario longitude, between -95.5 and -74 (west is negative)."
        if not errors:
            attrs["coordinates_manual"] = True
        return errors

    def _assignment_layout(self, attrs) -> dict:
        """Same rules as the public form (assignment_required_fields): a condo
        apartment needs its floor and locker; any other home has storeys and a
        garage. Changing the type between the two clears the details the new
        type doesn't have, unless the edit sets them itself."""
        instance = self.instance
        if instance is None or getattr(instance, "purpose", None) != ListingSubmission.Purpose.ASSIGNMENT:
            return {}

        def merged(field):
            return attrs[field] if field in attrs else getattr(instance, field, None)

        condo = is_condo_apartment(merged("property_type"))
        if "property_type" in attrs and condo != is_condo_apartment(getattr(instance, "property_type", None)):
            stale = ("storeys", "garage", "lot_size") if condo else ("floors", "locker")
            for field in stale:
                if field not in attrs and getattr(instance, field, None) not in (None, ""):
                    attrs[field] = None if field == "storeys" else ""

        errors = {}
        if condo and {"property_type", "floors", "locker"} & attrs.keys():
            for field, message in (
                ("floors", "Enter the floor the unit is on."),
                ("locker", "Enter locker details (or None)."),
            ):
                if not str(merged(field) or "").strip():
                    errors[field] = message
        return errors


class SubmissionDecisionSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=[
            # Only as a restore: a withdrawal-archived listing goes back to the
            # status it had (submission_transitions.allowed_decisions).
            ListingSubmission.Status.SUBMITTED,
            ListingSubmission.Status.UNDER_REVIEW,
            ListingSubmission.Status.NEEDS_CHANGES,
            ListingSubmission.Status.APPROVED,
            ListingSubmission.Status.REJECTED,
            # Staff deactivating a listing whose owner asked to withdraw it.
            ListingSubmission.Status.WITHDRAWN,
            # Staff archiving a listing: off the site, record kept.
            ListingSubmission.Status.ARCHIVED,
        ]
    )
    review_note = serializers.CharField(required=False, allow_blank=True, max_length=4000, default="")
    # Omit to keep the current link; null clears it.
    precon_property = serializers.PrimaryKeyRelatedField(
        queryset=PreComProperty.objects.all(), required=False, allow_null=True
    )
    notify = serializers.BooleanField(required=False, default=True)
