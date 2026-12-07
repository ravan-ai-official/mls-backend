"""Fill a pre-construction project's map pin from its address.

Map search only shows projects with coordinates. Projects saved without a pin
(an import whose website entry had none, or a pin never placed in Studio) get
one from the address, the same Nominatim lookup valuations use. Never raises:
a project that cannot be located is simply left without a pin.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from django.conf import settings

from mls.models import PreComProperty
from mls.services.valuation.geocode import geocode_address

logger = logging.getLogger(__name__)

# Rough Ontario box: a lookup landing outside it is a wrong match.
_LAT = (41.5, 57.0)
_LNG = (-95.5, -74.0)


def ensure_precon_coordinates(project: PreComProperty) -> bool:
    """Geocode and store the pin when it is missing. True when one was stored."""
    if not getattr(settings, "PRECON_AUTO_GEOCODE", True):
        return False
    if project.latitude is not None and project.longitude is not None:
        return False
    address = (project.address or "").strip()
    city = (project.city or "").strip()
    if not address and not city:
        return False
    try:
        lat, lng = geocode_address(address or city, city=city)
    except Exception:  # noqa: BLE001 — a lookup must never fail a save
        logger.exception("Pre-con geocode failed project=%s", project.pk)
        return False
    if lat is None or lng is None or not (_LAT[0] <= lat <= _LAT[1] and _LNG[0] <= lng <= _LNG[1]):
        return False
    lat_d, lng_d = Decimal(str(round(lat, 6))), Decimal(str(round(lng, 6)))
    PreComProperty.objects.filter(pk=project.pk, latitude__isnull=True).update(latitude=lat_d, longitude=lng_d)
    project.latitude, project.longitude = lat_d, lng_d
    return True
