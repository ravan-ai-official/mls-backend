"""Fill an assignment's map pin from its address.

Map search and the "View on map" button need coordinates; the assignment form
only asks for an address. Same Nominatim lookup and Ontario sanity box as
pre-con projects (precon_geocode.py), and the same switch
(PRECON_AUTO_GEOCODE, off in tests). Never raises.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from django.conf import settings

from mls.models import ListingSubmission
from mls.services.valuation.geocode import geocode_address

logger = logging.getLogger(__name__)

_LAT = (41.5, 57.0)
_LNG = (-95.5, -74.0)

# Fields whose change moves the pin.
ADDRESS_FIELDS = ("address_line_1", "city", "postal_code")


def ensure_assignment_coordinates(submission: ListingSubmission) -> bool:
    """Geocode and store the pin when it is missing. True when one was stored."""
    if not getattr(settings, "PRECON_AUTO_GEOCODE", True):
        return False
    if getattr(submission, "latitude", None) is not None and getattr(submission, "longitude", None) is not None:
        return False
    street = (submission.address_line_1 or "").strip()
    city = (submission.city or "").strip()
    if not street and not city:
        return False
    query = ", ".join(part for part in (street, (submission.postal_code or "").strip()) if part) or city
    try:
        lat, lng = geocode_address(query, city=city)
    except Exception:  # noqa: BLE001 — a lookup must never fail a save
        logger.exception("Assignment geocode failed submission=%s", submission.pk)
        return False
    if lat is None or lng is None or not (_LAT[0] <= lat <= _LAT[1] and _LNG[0] <= lng <= _LNG[1]):
        return False
    lat_d, lng_d = Decimal(str(round(lat, 6))), Decimal(str(round(lng, 6)))
    ListingSubmission.objects.filter(pk=submission.pk).update(latitude=lat_d, longitude=lng_d)
    submission.latitude, submission.longitude = lat_d, lng_d
    return True


def refresh_assignment_coordinates(submission: ListingSubmission, changed_fields) -> bool:
    """After an edit: drop a pin the address change made stale, then fill it."""
    if getattr(submission, "purpose", None) != ListingSubmission.Purpose.ASSIGNMENT:
        return False
    if not getattr(settings, "PRECON_AUTO_GEOCODE", True):
        return False
    if any(field in ADDRESS_FIELDS for field in changed_fields or ()) and submission.latitude is not None:
        ListingSubmission.objects.filter(pk=submission.pk).update(latitude=None, longitude=None)
        submission.latitude = submission.longitude = None
    return ensure_assignment_coordinates(submission)
