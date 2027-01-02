# api/serializers.py
import re

from rest_framework import serializers
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from django.db.models import Prefetch, prefetch_related_objects
from django.db.models.functions import Trim
from django.db.models.manager import BaseManager
from django.utils import timezone
from zoneinfo import ZoneInfo
from accounts.phone import canada_us_phone_error
from mls.models import (
    Property,
    CommunityListing,
    Room,
    Media,
    OpenHouse,
    UserFeedback,
    UserFavorite,
    UserHistory,
    UserToured,
    UserFollowedArea,
    UserAlertPreference,
    PropertyInquiry,
    PropertySnapshot,
    ListingSubmission,
    ListingSubmissionMedia,
    SavedSearch,
)


class MediaSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()

    class Meta:
        model = Media
        fields = ['url', 'media_url', 'media_file', 'media_category', 'is_preferred', 'order']

    def get_url(self, obj):
        # Defensive check for cases where migrations haven't run yet
        if hasattr(obj, 'media_file') and obj.media_file:
            try:
                return obj.media_file.url
            except:
                pass
        return getattr(obj, 'media_url', '')


class RoomSerializer(serializers.ModelSerializer):
    dimensions_display = serializers.SerializerMethodField()
    dimensions_m = serializers.SerializerMethodField()
    dimensions_ft = serializers.SerializerMethodField()
    is_metric_source = serializers.SerializerMethodField()

    class Meta:
        model = Room
        fields = [
            "room_type",
            "room_level",
            "room_description",
            "room_length",
            "room_width",
            "room_dimensions",
            "room_length_width_units",
            "dimensions_display",
            "dimensions_m",
            "dimensions_ft",
            "is_metric_source",
        ]

    def _dual(self, obj):
        from mls.services.room_dimensions import dual_room_dimensions

        cached = getattr(obj, "_dual_room_dims", None)
        if cached is None:
            cached = dual_room_dimensions(
                obj.room_length,
                obj.room_width,
                obj.room_length_width_units,
                obj.room_dimensions,
            )
            setattr(obj, "_dual_room_dims", cached)
        return cached

    def get_dimensions_display(self, obj):
        return self._dual(obj)["dimensions_display"]

    def get_dimensions_m(self, obj):
        return self._dual(obj)["dimensions_m"]

    def get_dimensions_ft(self, obj):
        return self._dual(obj)["dimensions_ft"]

    def get_is_metric_source(self, obj):
        return self._dual(obj)["is_metric_source"]


# `to_attr` names for the batched lookups below. PropertySerializer reads
# them when present and falls back to per-row queries when absent, so single
# serialisation (detail, nested) is unchanged.
# DDF OpenHouseDate / StartTime / EndTime are wall-clock times in the
# listing's local zone. Every listing we sync is in Ontario, and the server
# runs in UTC, so combining them with the server zone shifted a 1:30 PM
# open house to 8:30 AM in the browser.
LISTING_TZ = ZoneInfo("America/Toronto")


def listing_today():
    """Today's date where the listings are (not on the UTC server clock)."""
    return timezone.now().astimezone(LISTING_TZ).date()


PRIMARY_MEDIA_ATTR = "primary_media"
NEXT_OPEN_HOUSE_ATTR = "next_open_houses"
LIVESTREAM_OPEN_HOUSE_ATTR = "livestream_open_houses"


def _open_house_has_livestream(event) -> bool:
    return bool(event and (getattr(event, "livestream_url", None) or "").strip())


def prefetch_property_summaries(properties):
    """
    Batch-load the summary's photo and next open house for many properties.

    Without this each row cost 2-3 queries (preferred photo, first photo, next
    open house): ~300 for one 100-pin map viewport. Sliced prefetches (Django
    4.2+) fetch exactly one row per property in one query per relation.
    """
    if not properties:
        return
    today = listing_today()
    prefetch_related_objects(
        properties,
        Prefetch(
            "media",
            # Preferred photo first, then feed order: the same pick as the
            # per-row fallback in get_media.
            queryset=Media.objects.order_by("-is_preferred", "order", "pk")[:1],
            to_attr=PRIMARY_MEDIA_ATTR,
        ),
        Prefetch(
            "open_houses",
            queryset=OpenHouse.objects.filter(date__gte=today).order_by(
                "date", "start_time", "pk"
            )[:1],
            to_attr=NEXT_OPEN_HOUSE_ATTR,
        ),
        Prefetch(
            "open_houses",
            queryset=(
                OpenHouse.objects.filter(date__gte=today)
                .annotate(_livestream_trim=Trim("livestream_url"))
                .exclude(_livestream_trim="")
                .exclude(_livestream_trim__isnull=True)
                .order_by("date", "start_time", "pk")[:1]
            ),
            to_attr=LIVESTREAM_OPEN_HOUSE_ATTR,
        ),
    )


class PropertyListSerializer(serializers.ListSerializer):
    """Every `PropertySerializer(many=True)` prefetches its per-row relations."""

    def to_representation(self, data):
        items = list(data.all() if isinstance(data, BaseManager) else data)
        prefetch_property_summaries([item for item in items if isinstance(item, Property)])
        return super().to_representation(items)


class PropertySerializer(serializers.ModelSerializer):
    # media = MediaSerializer(many=True, read_only=True)
    media = serializers.SerializerMethodField()
    next_open_house = serializers.SerializerMethodField()
    has_livestream = serializers.SerializerMethodField()
    # Listing office shown on every card (same value as the detail serializer).
    listing_brokerage = serializers.SerializerMethodField()
    # rooms = RoomSerializer(many=True, read_only=True)

    class Meta:
        model = Property
        list_serializer_class = PropertyListSerializer
        fields = [
            'listing_key', 'list_price',"property_sub_type",'city',"lease_amount", 'postal_code', 'unparsed_address',
            'bedrooms_total', 'bathrooms_total_integer', 'building_area_total',"listing_id","city","directions","city_region",
            # Cards show beds as "3+2" (above + below grade) and baths as "2+1" (full + partial).
            'bedrooms_above_grade', 'bedrooms_below_grade', 'bathrooms_partial',
            # "sale" / "rent" as search classified it; cards trust it over the lease fields.
            'txn_type',
            'year_built', 'public_remarks', 'listing_url', 'category_type',"state_or_province","lease_amount",
            # Most DDF rentals carry their monthly rent here, not in lease_amount.
            "total_actual_rent",
            # Sqft: exact LivingArea, else the DDF min/max band, else above-grade.
            "living_area",
            "living_area_minimum",
            "living_area_maximum",
            "above_grade_finished_area",
            # Lot and garage, shown on the Comparables cards.
            'lot_size_dimensions', 'lot_size_area', 'lot_size_units', 'garages', 'garage_yn',
            'latitude', 'longitude', 'photos_count', 'standard_status', 'mls_status',
            'media',
            'close_price', 'close_date',
            'previous_list_price', 'price_change_timestamp',
            'next_open_house',
            'has_livestream',
            'original_entry_timestamp',
            # Home type: property_sub_type is "Single Family" for most rows.
            # home_type is what the filter matches, so cards say the same.
            # board_property_type is the exact type behind a picked property type.
            'structure_type', 'property_attached_yn', 'home_type', 'board_property_type',
            'virtual_tour_url',
            # Admin pin → Featured badge on cards (map, list, rails).
            'is_featured',
            'listing_brokerage',
            # 'rooms'
        ]

    def to_representation(self, obj):
        """Price history only where the view says the viewer may have it
        (context ``sold_view``): many of these payloads are cached and shared."""
        from mls.services.sold_access import redact_price_history

        data = super().to_representation(obj)
        return data if self.context.get("sold_view") else redact_price_history(data)

    @extend_schema_field(OpenApiTypes.STR)
    def get_listing_brokerage(self, obj):
        return (getattr(obj, "list_office_name", None) or "").strip() or None

    @extend_schema_field(OpenApiTypes.OBJECT)
    def get_next_open_house(self, obj):
        from django.utils import timezone as _tz
        from datetime import datetime as _dt, time as _time
        events = getattr(obj, NEXT_OPEN_HOUSE_ATTR, None)
        if events is None:
            events = obj.open_houses.filter(
                date__gte=listing_today()
            ).order_by("date", "start_time")[:1]
        event = next(iter(events), None)
        if not event or not event.date:
            return None
        start_time = event.start_time or _time(0, 0)
        end_time = event.end_time or _time(23, 59)
        start_dt = _dt.combine(event.date, start_time, tzinfo=LISTING_TZ)
        end_dt = _dt.combine(event.date, end_time, tzinfo=LISTING_TZ)
        url = (getattr(event, "livestream_url", None) or "").strip() or None
        return {
            "start": start_dt.isoformat(),
            "end": end_dt.isoformat(),
            "livestream_url": url,
        }

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_has_livestream(self, obj):
        events = getattr(obj, LIVESTREAM_OPEN_HOUSE_ATTR, None)
        if events is not None:
            return bool(events)
        today = listing_today()
        return (
            obj.open_houses.filter(date__gte=today)
            .annotate(_livestream_trim=Trim("livestream_url"))
            .exclude(_livestream_trim="")
            .exclude(_livestream_trim__isnull=True)
            .exists()
        )
    @extend_schema_field(OpenApiTypes.OBJECT)
    def get_media(self, obj):
        prefetched = getattr(obj, PRIMARY_MEDIA_ATTR, None)
        if prefetched is not None:
            media = prefetched[0] if prefetched else None
        else:
            # Unbatched: the preferred photo, else the first by feed order.
            media = obj.media.filter(is_preferred=True).first() or obj.media.order_by('order').first()
        if media is None:
            return None

        url = media.media_url
        if media.media_file:
            try:
                url = media.media_file.url
            except Exception:
                pass
        return {
            "media_url": url,
            "media_category": media.media_category,
            "is_preferred": media.is_preferred,
        }

class RoomDetailSerializer(serializers.ModelSerializer):
    class Meta:
        model = Room
        fields = '__all__'  



class MediaDetailSerializer(serializers.ModelSerializer):
    class Meta:
        model = Media
        fields = '__all__' 


_WASHROOM_TYPE_RE = re.compile(
    r"bath|washroom|ensuite|en-suite|powder|w/?c\b|toilet",
    re.I,
)


def _split_feature_text(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        items = [str(v).strip() for v in value if v not in (None, "")]
    else:
        text = str(value).strip()
        if not text:
            return []
        items = [part.strip() for part in re.split(r"[,;|/]+", text) if part.strip()]
    # Preserve order, drop dupes (case-insensitive).
    seen = set()
    out = []
    for item in items:
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


class PropertyDetailSerializer(serializers.ModelSerializer):
    rooms = RoomSerializer(many=True, read_only=True)
    media = serializers.SerializerMethodField()
    next_open_house = serializers.SerializerMethodField()
    has_livestream = serializers.SerializerMethodField()
    # Aliases that match the property-detail Key Facts labels (and REALM).
    garage_spaces = serializers.SerializerMethodField()
    garage_type = serializers.SerializerMethodField()
    style = serializers.SerializerMethodField()
    exterior = serializers.SerializerMethodField()
    listing_brokerage = serializers.SerializerMethodField()
    living_area_range = serializers.SerializerMethodField()
    square_feet_above_ground = serializers.SerializerMethodField()
    washrooms = serializers.SerializerMethodField()
    washroom_info = serializers.SerializerMethodField()
    features = serializers.SerializerMethodField()
    interior_features_list = serializers.SerializerMethodField()
    inclusions_list = serializers.SerializerMethodField()
    bathrooms_full = serializers.SerializerMethodField()
    # Key Facts aliases matching HomeAtlas / REALM labels.
    fronting_on = serializers.SerializerMethodField()
    lot_size = serializers.SerializerMethodField()
    parking_drive_spaces = serializers.SerializerMethodField()
    rooms_count = serializers.SerializerMethodField()
    family_room = serializers.SerializerMethodField()
    laundry_level = serializers.SerializerMethodField()
    link = serializers.SerializerMethodField()

    class Meta:
        model = Property
        # The real address of a home whose seller hides it.
        exclude = ('private_location',)

    # Reuse the exact implementation from PropertySerializer so list + detail
    # return an identical shape (GAP-23: fields='__all__' skips method fields).
    @extend_schema_field(OpenApiTypes.OBJECT)
    def get_next_open_house(self, obj):
        return PropertySerializer.get_next_open_house(self, obj)

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_has_livestream(self, obj):
        return PropertySerializer.get_has_livestream(self, obj)

    @extend_schema_field(MediaSerializer(many=True))
    def get_media(self, obj):
        """Omit blank CDN rows so the gallery never paints empty photo tiles."""
        rows = []
        for item in obj.media.all():
            url = (getattr(item, "media_url", None) or "").strip()
            has_file = bool(getattr(item, "media_file", None) and getattr(item.media_file, "name", ""))
            if url or has_file:
                rows.append(item)
        return MediaSerializer(rows, many=True, context=self.context).data

    def get_garage_spaces(self, obj):
        return getattr(obj, "garages", None)

    def get_garage_type(self, obj):
        return (
            (getattr(obj, "garage_size", None) or obj.parking_features or "")
            .strip()
            or None
        )

    def get_style(self, obj):
        return (obj.architectural_style or "").strip() or None

    def get_exterior(self, obj):
        return (obj.construction_materials or obj.exterior_features or "").strip() or None

    def get_listing_brokerage(self, obj):
        return (obj.list_office_name or "").strip() or None

    def get_living_area_range(self, obj):
        lo = obj.living_area_minimum
        hi = obj.living_area_maximum
        if lo is not None and hi is not None:
            return f"{int(lo)}-{int(hi)}"
        if lo is not None:
            return f"{int(lo)}+"
        if hi is not None:
            return f"up to {int(hi)}"
        return None

    def get_square_feet_above_ground(self, obj):
        if obj.above_grade_finished_area is not None:
            return float(obj.above_grade_finished_area)
        # TREB often only fills the living-area band (e.g. 3000-3500).
        if obj.living_area_minimum is not None:
            return float(obj.living_area_minimum)
        if obj.living_area is not None:
            return float(obj.living_area)
        return None

    def get_fronting_on(self, obj):
        return (getattr(obj, "direction_faces", None) or "").strip() or None

    def get_lot_size(self, obj):
        dims = (obj.lot_size_dimensions or "").strip()
        if dims:
            return dims
        front = obj.frontage_length_numeric
        if front is None:
            return None
        units = (obj.frontage_length_numeric_units or "ft").strip()
        return f"{front:g} {units}".strip()

    def get_parking_drive_spaces(self, obj):
        return getattr(obj, "open_parking_spaces", None)

    def get_rooms_count(self, obj):
        total = getattr(obj, "rooms_total", None)
        if total is not None:
            return total
        try:
            return obj.rooms.count()
        except Exception:
            return None

    def get_family_room(self, obj):
        yn = getattr(obj, "family_room_yn", None)
        if yn is None:
            return None
        return "Yes" if yn else "No"

    def get_laundry_level(self, obj):
        return (getattr(obj, "laundry_features", None) or "").strip() or None

    def get_link(self, obj):
        yn = getattr(obj, "link_yn", None)
        if yn is None:
            return None
        return "Yes" if yn else "No"

    def get_bathrooms_full(self, obj):
        total = obj.bathrooms_total_integer
        partial = obj.bathrooms_partial
        if total is None:
            return None
        if partial is None:
            return total
        try:
            return max(0, int(total) - int(partial))
        except (TypeError, ValueError):
            return total

    def get_washrooms(self, obj):
        """Bathroom/washroom Room rows for the Washrooms table (type/level/pieces)."""
        rows = []
        for room in obj.rooms.all():
            room_type = (room.room_type or "").strip()
            if not room_type or not _WASHROOM_TYPE_RE.search(room_type):
                continue
            rows.append(RoomSerializer(room, context=self.context).data)
        return rows

    def get_washroom_info(self, obj):
        """REALM-style washroom pieces table from washrooms_json or room notes."""
        raw = getattr(obj, "washrooms_json", None) or []
        out = []
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                out.append(
                    {
                        "count": item.get("count"),
                        "pieces": item.get("pieces"),
                        "level": item.get("level"),
                    }
                )
        if out:
            return out
        # Fallback: parse "4 Pc" / "5 Pc Ensuite" from bathroom room rows.
        piece_re = re.compile(r"(\d+)\s*pc", re.I)
        buckets: dict[tuple, int] = {}
        for room in obj.rooms.all():
            room_type = (room.room_type or "").strip()
            desc = (room.room_description or "").strip()
            hay = f"{room_type} {desc}"
            if not _WASHROOM_TYPE_RE.search(hay) and not piece_re.search(hay):
                continue
            match = piece_re.search(hay)
            pieces = int(match.group(1)) if match else None
            level = (room.room_level or "").strip() or None
            key = (pieces, level)
            buckets[key] = buckets.get(key, 0) + 1
        return [
            {"count": count, "pieces": pieces, "level": level}
            for (pieces, level), count in buckets.items()
        ]

    def get_features(self, obj):
        """
        REALM Features chips (Family Room, Fireplace/Stove) — not appliances.

        Prefer property_features; fall back to fireplace/family signals only.
        """
        primary = _split_feature_text(getattr(obj, "property_features", None))
        if primary:
            return primary
        fallback = []
        if getattr(obj, "family_room_yn", None):
            fallback.append("Family Room")
        if obj.fireplace_yn or (obj.fireplaces_total or 0) > 0:
            fallback.append("Fireplace/Stove")
        fallback.extend(_split_feature_text(obj.fireplace_features))
        return _split_feature_text(fallback)

    def get_interior_features_list(self, obj):
        return _split_feature_text(getattr(obj, "interior_features", None))

    def get_inclusions_list(self, obj):
        """Inclusions text/list for FE; prefer free-text Inclusions over Appliances."""
        text = (obj.inclusions or "").strip()
        if text:
            # Keep full sentence when it looks like a narrative (REALM style).
            if "," in text and not text.lower().startswith("s/s"):
                return _split_feature_text(text)
            return [text]
        return _split_feature_text(obj.appliances)


class UserFeedbackSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserFeedback
        fields = [
            "id",
            "page_url",
            "name",
            "email",
            "feedback_type",
            "message",
            "status",
            "created_at",
        ]
        read_only_fields = ["id", "status", "created_at"]


INQUIRY_ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024
_INQUIRY_ATTACHMENT_SIGNATURES = {
    ".pdf": (b"%PDF-",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".webp": (b"RIFF",),
}


def validate_inquiry_attachment(upload):
    """A PDF, JPEG, PNG or WebP of at most 10 MB whose bytes match its extension."""
    import os

    ext = os.path.splitext(upload.name or "")[1].lower()
    signatures = _INQUIRY_ATTACHMENT_SIGNATURES.get(ext)
    if not signatures:
        raise serializers.ValidationError("Upload a PDF, JPEG, PNG or WebP file.")
    if upload.size > INQUIRY_ATTACHMENT_MAX_BYTES:
        raise serializers.ValidationError("Files must be 10 MB or smaller.")
    head = upload.read(12)
    upload.seek(0)
    if not any(head.startswith(sig) for sig in signatures) or (ext == ".webp" and head[8:12] != b"WEBP"):
        raise serializers.ValidationError("That file doesn't look like a PDF or image.")
    return upload


class PropertyInquirySerializer(serializers.ModelSerializer):
    # GAP-14: a VIP / newsletter registration legitimately has nothing to say,
    # and the rule that allows that lives in validate() below. The model field
    # is a plain TextField, so ModelSerializer would infer allow_blank=False
    # and reject message="" during FIELD validation - before validate() ever
    # runs - making the documented registration payload fail with
    # "This field may not be blank." Accepting a blank string here lets
    # validate() apply the real rule: >=10 chars for an ordinary inquiry,
    # a substituted sentence for a registration.
    message = serializers.CharField(allow_blank=True, required=False, default="")
    # Write-only: the file's URL is for staff, never echoed to the visitor.
    attachment = serializers.FileField(write_only=True, required=False, allow_null=True)

    class Meta:
        model = PropertyInquiry
        fields = [
            "id",
            "user",
            "first_name",
            "last_name",
            "email",
            "phone",
            "intent",
            "message",
            "preferred_locations",
            "property_types",
            "budget_min",
            "budget_max",
            "bedrooms_min",
            "bathrooms_min",
            "timeline",
            "metadata_json",
            "attachment",
            "page_url",
            "listing_key",
            "project",
            "is_vip_list",
            "newsletter_opt_in",
            "status",
            "ghl_contact_id",
            "ghl_synced_at",
            "email_sent_at",
            "last_error",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "user",
            "status",
            "ghl_contact_id",
            "ghl_synced_at",
            "email_sent_at",
            "last_error",
            "created_at",
            "updated_at",
        ]

    def validate_attachment(self, value):
        if not value:
            return None
        return validate_inquiry_attachment(value)

    def validate(self, attrs):
        if attrs.get("attachment") and attrs.get("intent") != "sell_assignment":
            raise serializers.ValidationError({"attachment": "Files can only be sent with an assignment enquiry."})
        # VIP / newsletter-only signups do not need a 10-char message.
        is_registration = bool(
            attrs.get("project") or attrs.get("is_vip_list") or attrs.get("newsletter_opt_in")
        )
        message = (attrs.get("message") or "").strip()
        if not is_registration and len(message) < 10:
            raise serializers.ValidationError(
                {"message": "Please enter at least 10 characters describing what you are looking for."}
            )
        if is_registration and not message:
            # Preserve the requirement's non-empty semantics on the model column.
            attrs["message"] = "Registered interest via preconstruction form."
        return attrs

    def validate_phone(self, value):
        """Canadian and US numbers only; normalize the formatting."""
        raw = (value or "").strip()
        if not raw:
            return ""
        error = canada_us_phone_error(raw)
        if error:
            raise serializers.ValidationError(error)
        keep_plus = raw.startswith("+")
        digits = re.sub(r"\D", "", raw)
        if not digits:
            return raw
        return f"+{digits}" if keep_plus else digits


class ListingSubmissionMediaSerializer(serializers.ModelSerializer):
    file_url = serializers.SerializerMethodField()

    class Meta:
        model = ListingSubmissionMedia
        fields = ["id", "media_type", "file", "file_url", "display_order", "uploaded_at"]
        read_only_fields = ["id", "file_url", "uploaded_at"]
        extra_kwargs = {"file": {"write_only": True}}

    def get_file_url(self, obj):
        try:
            return obj.file.url
        except (ValueError, AttributeError):
            return ""

    def validate_file(self, value):
        allowed_types = {
            "image/jpeg", "image/png", "image/webp", "application/pdf",
        }
        max_bytes = 15 * 1024 * 1024
        if getattr(value, "size", 0) > max_bytes:
            raise serializers.ValidationError("Files must be 15 MB or smaller.")
        content_type = getattr(value, "content_type", "")
        if content_type and content_type not in allowed_types:
            raise serializers.ValidationError("Upload a JPEG, PNG, WebP, or PDF file.")
        return value


ASSIGNMENT_LIST_MAX_ITEMS = 30
ASSIGNMENT_LIST_ITEM_MAX = 200


def clean_text_list(value, label: str) -> list[str]:
    """A list of short lines (incentives, amenities, key features): trimmed,
    blanks and repeats dropped, bounded. Raises ValidationError on bad shape."""
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise serializers.ValidationError(f"Send {label} as a list.")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise serializers.ValidationError(f"Each item in {label} must be text.")
        text = " ".join(item.split())
        if not text or text.lower() in seen:
            continue
        if len(text) > ASSIGNMENT_LIST_ITEM_MAX:
            raise serializers.ValidationError(f"Keep each item in {label} under {ASSIGNMENT_LIST_ITEM_MAX} characters.")
        seen.add(text.lower())
        cleaned.append(text)
    if len(cleaned) > ASSIGNMENT_LIST_MAX_ITEMS:
        raise serializers.ValidationError(f"Add at most {ASSIGNMENT_LIST_MAX_ITEMS} {label}.")
    return cleaned


def is_condo_apartment(property_type: str | None) -> bool:
    """Condo apartments have a floor and a locker; other homes have storeys and a garage."""
    text = (property_type or "").lower()
    return ("condo" in text and "town" not in text) or "apartment" in text


def assignment_required_fields(property_type: str | None) -> dict[str, str]:
    """Every field an assignment must have before it can be saved, with the
    message shown when it is missing. Mirrors components/sell/form.ts.

    A condo apartment also needs its floor and locker. Optional for every
    home: unit number, storeys, garage, parking, assignment fee and
    maintenance fee.
    """
    required = {
        "property_type": "Choose a property type.",
        "address_line_1": "Enter the street address.",
        "city": "Enter the city.",
        "postal_code": "Enter a postal code.",
        "bedrooms": "Enter the number of bedrooms.",
        "bathrooms": "Enter the number of bathrooms.",
        "interior_area_sqft": "Enter the interior size.",
        "project_name": "Enter the pre-construction project name.",
        "builder_name": "Enter the builder name.",
        "agreement_date": "Enter the agreement date.",
        "occupancy_date": "Enter the expected occupancy date.",
        "original_purchase_price": "Enter the original purchase price.",
        "deposit_paid": "Enter the deposit paid.",
        "signing_amount": "Enter the signing amount.",
        "asking_price": "Enter an asking price.",
        "available_from": "Enter the possession date.",
        "description": "Enter a short description.",
    }
    if is_condo_apartment(property_type):
        required["floors"] = "Enter the floor the unit is on."
        required["locker"] = "Enter locker details (or None)."
    return required


class ListingSubmissionSerializer(serializers.ModelSerializer):
    media = ListingSubmissionMediaSerializer(many=True, read_only=True)
    submitter_type_label = serializers.CharField(source="get_submitter_type_display", read_only=True)
    purpose_label = serializers.CharField(source="get_purpose_display", read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = ListingSubmission
        fields = [
            "id", "submitter_type", "submitter_type_label", "purpose", "purpose_label",
            "status", "status_label", "address_line_1", "address_line_2", "city",
            "province", "postal_code", "country", "property_type", "ownership_title",
            "bedrooms", "bathrooms", "storeys", "floors", "parking", "locker",
            "garage", "lot_size", "maintenance_fees", "interior_area_sqft", "asking_price", "available_from",
            "description", "project_name", "builder_name", "precon_property",
            "agreement_date", "occupancy_date", "original_purchase_price", "deposit_paid",
            "assignment_fee", "signing_amount", "consent_to_advertise", "contact_name", "contact_email",
            "contact_phone", "ownership_confirmed", "publication_consent", "review_note",
            "incentives", "amenities", "key_features",
            "submitted_at", "reviewed_at", "created_at", "updated_at", "media",
            "withdrawal_requested_at", "archived_for_withdrawal", "status_before_archive",
        ]
        read_only_fields = [
            "id", "status", "review_note", "submitted_at", "reviewed_at", "created_at",
            "updated_at", "media", "withdrawal_requested_at", "archived_for_withdrawal",
            "status_before_archive",
        ]

    def validate_contact_phone(self, value):
        # Canadian and US numbers only. A stored number left as it is still saves.
        phone = (value or "").strip()
        instance = getattr(self, "instance", None)
        if instance is not None and phone == (instance.contact_phone or "").strip():
            return value
        error = canada_us_phone_error(phone)
        if error:
            raise serializers.ValidationError(error)
        return value

    def validate_incentives(self, value):
        return clean_text_list(value, "incentives")

    def validate_amenities(self, value):
        return clean_text_list(value, "amenities")

    def validate_key_features(self, value):
        return clean_text_list(value, "key features")

    def validate(self, attrs):
        instance = getattr(self, "instance", None)
        # Users can edit only a draft or a submission returned for changes.
        if instance and instance.status not in {
            ListingSubmission.Status.DRAFT,
            ListingSubmission.Status.NEEDS_CHANGES,
        }:
            raise serializers.ValidationError("This submission can no longer be edited.")

        # Evaluate assignment requirements against the merged state so a partial
        # PATCH (e.g. only pricing fields) does not fail on fields it didn't send,
        # while switching purpose to "assignment" still demands the extras.
        def merged(field):
            if field in attrs:
                return attrs[field]
            return getattr(instance, field, None) if instance else None

        if merged("purpose") == ListingSubmission.Purpose.ASSIGNMENT:
            required = assignment_required_fields(merged("property_type"))
            errors = {}
            for field, message in required.items():
                value = merged(field)
                if value is None or (isinstance(value, str) and not value.strip()):
                    errors[field] = message
            if errors:
                raise serializers.ValidationError(errors)
        return attrs


# Buyer documents an assignment page offers (behind the phone gate). Supporting
# documents stay private to the review team.
PUBLIC_ASSIGNMENT_DOCUMENT_TYPES = (
    ListingSubmissionMedia.MediaType.FLOOR_PLAN,
    ListingSubmissionMedia.MediaType.FEATURES_FINISHES,
    ListingSubmissionMedia.MediaType.SITE_PLAN,
)


class PublicListingSubmissionSerializer(serializers.ModelSerializer):
    """Safe public representation: no owner contact or private documents."""

    media = serializers.SerializerMethodField()
    documents = serializers.SerializerMethodField()
    source_label = serializers.CharField(source="get_submitter_type_display", read_only=True)

    class Meta:
        model = ListingSubmission
        fields = [
            "id", "source_label", "purpose", "address_line_1", "address_line_2", "city",
            "province", "postal_code", "country", "property_type", "ownership_title",
            "bedrooms", "bathrooms", "storeys", "floors", "parking", "locker",
            "garage", "lot_size", "maintenance_fees", "interior_area_sqft", "asking_price", "available_from",
            "description",
            # Assignment context shown on the public page, including the deposit
            # paid and assignment fee buyers need to compare. The seller's
            # original purchase price stays private to the reviewer.
            "project_name", "builder_name", "agreement_date", "occupancy_date", "media",
            "deposit_paid", "assignment_fee", "signing_amount",
            "incentives", "amenities", "key_features", "latitude", "longitude", "documents",
            "precon_property", "published_at", "is_featured",
        ]

    published_at = serializers.DateTimeField(source="reviewed_at", read_only=True)

    def get_media(self, obj):
        # Filter the prefetched rows in Python: .filter() here issued one
        # query per submission and ignored prefetch_related("media").
        # Drop photos with no resolvable URL so cards never paint blank tiles.
        rows = []
        for item in obj.media.all():
            if item.media_type != ListingSubmissionMedia.MediaType.PHOTO:
                continue
            payload = ListingSubmissionMediaSerializer(item, context=self.context).data
            if (payload.get("file_url") or "").strip():
                rows.append(payload)
        return rows

    def get_documents(self, obj):
        """How many of each buyer document there are. The files themselves are
        released behind the phone gate (PublicListingSubmissionDocumentAPIView)."""
        counts = {kind: 0 for kind in PUBLIC_ASSIGNMENT_DOCUMENT_TYPES}
        for item in obj.media.all():
            if item.media_type in counts:
                counts[item.media_type] += 1
        return counts


class WatchedMutationSerializer(serializers.Serializer):
    property_key = serializers.CharField(max_length=255)
    property_snapshot_json = serializers.JSONField(required=False, default=dict)


class UserFavoriteSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserFavorite
        fields = ["property_key", "property_snapshot_json", "created_at"]


class UserHistorySerializer(serializers.ModelSerializer):
    class Meta:
        model = UserHistory
        fields = ["property_key", "property_snapshot_json", "viewed_at"]


class UserTouredSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserToured
        fields = ["property_key", "property_snapshot_json", "toured_at"]


class FollowedAreaMutationSerializer(serializers.Serializer):
    area_key = serializers.CharField(max_length=255)
    area_label = serializers.CharField(max_length=255, required=False, allow_blank=True)
    area_kind = serializers.CharField(max_length=40, required=False, default="community")
    metadata_json = serializers.JSONField(required=False, default=dict)


class UserFollowedAreaSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserFollowedArea
        fields = ["area_key", "area_label", "area_kind", "metadata_json", "created_at"]


class UserAlertPreferenceSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserAlertPreference
        fields = [
            "price_changes",
            "new_listings",
            "status_updates",
            "email_enabled",
            "email_recommend",
            "email_watched_property",
            "email_watched_community",
            "email_watched_area",
            "push_watched_property",
        ]


class ListingViewBeaconSerializer(serializers.Serializer):
    listing_key = serializers.CharField(max_length=2000)
    session_key = serializers.CharField(max_length=64)


class PropertySnapshotSerializer(serializers.ModelSerializer):
    class Meta:
        model = PropertySnapshot
        fields = [
            "list_price",
            "standard_status",
            "source_modification_timestamp",
            "created_at",
        ]


class CommunityListingSerializer(serializers.ModelSerializer):
    property = PropertySerializer(read_only=True)

    class Meta:
        model = CommunityListing
        fields = [
            "id",
            "community_name",
            "community_slug",
            "badge",
            "rank",
            "is_published",
            "updated_at",
            "property",
        ]


class RecommendationItemSerializer(serializers.Serializer):
    property = PropertySerializer()
    score = serializers.FloatField()
    content_score = serializers.FloatField()
    personal_score = serializers.FloatField()
    collab_score = serializers.FloatField()
    freshness_score = serializers.FloatField()
    why = serializers.ListField(child=serializers.CharField(), required=False)


class ListingRecommendationsResponseSerializer(serializers.Serializer):
    for_this_home = RecommendationItemSerializer(many=True)
    based_on_your_history = RecommendationItemSerializer(many=True)
    people_also_viewed = RecommendationItemSerializer(many=True)
    fallback = RecommendationItemSerializer(many=True)
    metadata = serializers.DictField()


class RecommendationTrackSerializer(serializers.Serializer):
    listing_key = serializers.CharField(max_length=2000)
    session_key = serializers.CharField(max_length=64, required=False, allow_blank=True)
    event_type = serializers.ChoiceField(
        choices=["impression", "click", "detail_open", "save", "compare"]
    )
    section = serializers.CharField(max_length=64, required=False, allow_blank=True)
    metadata = serializers.JSONField(required=False, default=dict)


class SavedSearchSerializer(serializers.ModelSerializer):
    """Round-trip serializer for GAP-03 SavedSearch endpoints.

    filters_json is stored as the raw query params (e.g. {"city": "Toronto",
    "price_max": "900000"}) so it can be replayed by expanding it into the
    /properties/filter/ URL. Supports MLS, precon, and assignment searches.
    """

    inventory_kind = serializers.SerializerMethodField()

    class Meta:
        model = SavedSearch
        fields = [
            "id",
            "name",
            "filters_json",
            "inventory_kind",
            "alert_cadence",
            "last_run_at",
            "last_result_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "inventory_kind",
            "last_run_at",
            "last_result_count",
            "created_at",
            "updated_at",
        ]

    def get_inventory_kind(self, obj):
        from mls.services.saved_search_alerts import inventory_kind_from_filters

        return inventory_kind_from_filters(getattr(obj, "filters_json", None))

    def validate_name(self, value):
        value = (value or "").strip()
        if not value:
            raise serializers.ValidationError("Name is required.")
        return value

    def validate_filters_json(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("filters_json must be an object.")
        # Guard against unbounded payloads (~4 KB is plenty for query params).
        if len(str(value)) > 4096:
            raise serializers.ValidationError("filters_json is too large.")
        txn = str(value.get("transaction_type") or "").strip().lower()
        # "all" = every active MLS listing, for sale and for rent.
        if txn and txn not in {"all", "sale", "rent", "sold", "precon", "assignment"}:
            raise serializers.ValidationError(
                "transaction_type must be all, sale, rent, sold, precon, or assignment."
            )
        # Coerce every value to a scalar string so replay produces a clean URL.
        return {str(k): ("" if v is None else str(v)) for k, v in value.items()}


class EstatePropertyWriteSerializer(serializers.Serializer):
    """
    Lightweight write serializer for dynamic estate_properties CRUD.
    Accepts arbitrary keys but enforces core business constraints.
    """

    payload = serializers.DictField()

    def validate_payload(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("payload must be an object.")
        return value
