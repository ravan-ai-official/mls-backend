"""Staff pins for homepage rails that are otherwise computed.

One endpoint, ``/api/mls/studio/rail-pins/<rail>/``, for:

* ``new-assignments`` — ListingSubmission.is_featured / featured_order (the
  public rail already orders pinned rows first via ``ordering=featured``).
* ``sold-below`` / ``profitable`` — HomepageRailPin rows; the feeds in
  ``homepage.services.feeds`` put these ahead of the computed ranking.

Every rail answers with the same row shape so the Studio can use one board:
``{key, title, subtitle, image, pinned, order}``.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.db.models import F, Q
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from homepage.models import HomepageRailPin, ProfitableInvestment, SoldBelowPurchase
from homepage.services import feeds
from mls.models import ListingSubmission
from vlog.permissions import IsStaffUser

RAILS = ("new-assignments", "sold-below", "profitable")
SUGGESTIONS = 12
MAX_ORDER = 99


def _money(value: Any) -> str:
    try:
        return f"${Decimal(str(value)):,.0f}"
    except Exception:  # noqa: BLE001
        return ""


# ------------------------------------------------------------------ sold rails


def _sale_snapshot(rail: str, row: SoldBelowPurchase | ProfitableInvestment) -> dict[str, Any]:
    common = dict(
        listing_key=row.listing_key,
        address=row.address,
        city=row.city,
        property_sub_type=row.property_sub_type,
        bedrooms=row.bedrooms,
        bathrooms=row.bathrooms,
        close_price=float(row.close_price),
        close_date=row.close_date.isoformat(),
        previous_close_price=float(row.previous_close_price),
        previous_close_date=row.previous_close_date.isoformat(),
    )
    if rail == "sold-below":
        return feeds._sold_below_row(**common, loss_amount=float(row.loss_amount))  # noqa: SLF001
    return feeds._profitable_row(**common, gain_amount=float(row.gain_amount))  # noqa: SLF001


def _sale_row(rail: str, snap: dict[str, Any], *, pinned: bool, order: int | None) -> dict[str, Any]:
    delta = snap.get("loss_amount") if rail == "sold-below" else snap.get("gain_amount")
    sign = "−" if rail == "sold-below" else "+"
    parts = [
        f"Sold {_money(snap.get('close_price'))} ({snap.get('close_date') or '—'})",
        f"bought {_money(snap.get('previous_close_price'))} ({snap.get('previous_close_date') or '—'})",
        f"{sign}{_money(delta)}" if delta else "",
        snap.get("city") or "",
        f"MLS® {snap.get('listing_key')}" if snap.get("listing_key") else "",
    ]
    return {
        "key": snap.get("listing_key") or "",
        "title": snap.get("address") or snap.get("listing_key") or "",
        "subtitle": " · ".join(p for p in parts if p),
        "image": snap.get("image_url") or None,
        "pinned": pinned,
        "order": order,
    }


def _sale_model(rail: str):
    return SoldBelowPurchase if rail == "sold-below" else ProfitableInvestment


def _sale_list(rail: str, query: str) -> dict[str, Any]:
    pins = list(
        HomepageRailPin.objects.filter(rail=rail).order_by(F("order").asc(nulls_last=True), "-created_at")
    )
    pinned_keys = {pin.listing_key for pin in pins}
    pin_snaps = feeds._attach_sold_below_photos(  # noqa: SLF001
        [{**(pin.snapshot or {}), "listing_key": pin.listing_key} for pin in pins]
    )
    qs = _sale_model(rail).objects.all()
    if query:
        qs = qs.filter(Q(address__icontains=query) | Q(city__icontains=query) | Q(listing_key__icontains=query))
    candidates = feeds._attach_sold_below_photos(  # noqa: SLF001
        [_sale_snapshot(rail, row) for row in qs.order_by("-close_date")[: 20 if query else SUGGESTIONS]]
    )
    return {
        "pins": [_sale_row(rail, snap, pinned=True, order=pin.order) for pin, snap in zip(pins, pin_snaps)],
        "results": [
            _sale_row(rail, snap, pinned=snap["listing_key"] in pinned_keys, order=None) for snap in candidates
        ],
    }


def _sale_patch(rail: str, key: str, pinned: bool, order: int | None) -> Response:
    if not pinned:
        HomepageRailPin.objects.filter(rail=rail, listing_key=key).delete()
        return Response({"key": key, "pinned": False, "order": None})
    pin = HomepageRailPin.objects.filter(rail=rail, listing_key=key).first()
    if pin is None:
        source = _sale_model(rail).objects.filter(listing_key=key).first()
        if source is None:
            return Response(
                {"detail": "That sale is no longer in the feed. Search again and pick another."},
                status=status.HTTP_404_NOT_FOUND,
            )
        pin = HomepageRailPin(rail=rail, listing_key=key, snapshot=_sale_snapshot(rail, source))
    pin.order = order
    pin.save()
    snap = {**pin.snapshot, "listing_key": key}
    return Response(_sale_row(rail, snap, pinned=True, order=pin.order))


# ------------------------------------------------------------ new assignments


def _assignment_qs():
    return ListingSubmission.objects.filter(purpose=ListingSubmission.Purpose.ASSIGNMENT).exclude(
        status=ListingSubmission.Status.DRAFT
    )


def _assignment_row(sub: ListingSubmission) -> dict[str, Any]:
    photo = next((m for m in sub.media.all() if m.file), None)
    image = None
    if photo is not None:
        try:
            image = photo.file.url
        except Exception:  # noqa: BLE001 — storage misconfig must not break the list
            image = None
    live = sub.status == ListingSubmission.Status.APPROVED and sub.publication_consent
    parts = [
        sub.project_name or "",
        _money(sub.asking_price) if sub.asking_price is not None else "",
        sub.city or "",
        "Live" if live else f"Not public ({sub.get_status_display()})",
        f"#{sub.pk}",
    ]
    return {
        "key": str(sub.pk),
        "title": sub.address_line_1 or sub.project_name or f"Assignment #{sub.pk}",
        "subtitle": " · ".join(p for p in parts if p),
        "image": image,
        "pinned": bool(sub.is_featured),
        "order": sub.featured_order if sub.is_featured else None,
    }


def _assignment_list(query: str) -> dict[str, Any]:
    base = _assignment_qs().prefetch_related("media")
    pins = base.filter(is_featured=True).order_by(F("featured_order").asc(nulls_last=True), "-id")[:24]
    if query:
        filters = Q(address_line_1__icontains=query) | Q(city__icontains=query) | Q(project_name__icontains=query)
        if query.isdigit():
            filters |= Q(pk=int(query))
        results = base.filter(filters).order_by("-id")[:20]
    else:
        # Suggest what can actually appear on the public rail.
        results = base.filter(status=ListingSubmission.Status.APPROVED, publication_consent=True).order_by(
            "-reviewed_at", "-id"
        )[:SUGGESTIONS]
    return {"pins": [_assignment_row(s) for s in pins], "results": [_assignment_row(s) for s in results]}


def _assignment_patch(key: str, pinned: bool, order: int | None) -> Response:
    if not key.isdigit():
        return Response({"detail": "Choose an assignment."}, status=status.HTTP_400_BAD_REQUEST)
    sub = _assignment_qs().filter(pk=int(key)).first()
    if sub is None:
        return Response({"detail": "That assignment was not found."}, status=status.HTTP_404_NOT_FOUND)
    sub.is_featured = pinned
    sub.featured_order = order if pinned else None
    sub.save(update_fields=["is_featured", "featured_order", "updated_at"])
    return Response(_assignment_row(_assignment_qs().prefetch_related("media").get(pk=sub.pk)))


# ---------------------------------------------------------------------- view


class StudioRailPinsAPIView(APIView):
    """GET ?q= lists pins and candidates. PATCH {key, pinned, order} pins, reorders, or unpins."""

    permission_classes = [IsStaffUser]

    def get(self, request, rail: str):
        if rail not in RAILS:
            return Response({"detail": "Unknown rail."}, status=status.HTTP_404_NOT_FOUND)
        query = (request.query_params.get("q") or "").strip()[:120]
        if rail == "new-assignments":
            return Response(_assignment_list(query))
        return Response(_sale_list(rail, query))

    def patch(self, request, rail: str):
        if rail not in RAILS:
            return Response({"detail": "Unknown rail."}, status=status.HTTP_404_NOT_FOUND)
        key = request.data.get("key")
        if not isinstance(key, str) or not key.strip():
            return Response({"detail": "Choose a listing."}, status=status.HTTP_400_BAD_REQUEST)
        pinned = request.data.get("pinned")
        if not isinstance(pinned, bool):
            return Response({"detail": "Set pinned to true or false."}, status=status.HTTP_400_BAD_REQUEST)
        order = request.data.get("order")
        if not pinned or order in (None, ""):
            order = None
        elif isinstance(order, bool) or not isinstance(order, int) or not 1 <= order <= MAX_ORDER:
            return Response(
                {"detail": f"Position must be a number from 1 to {MAX_ORDER}, or blank."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if rail == "new-assignments":
            return _assignment_patch(key.strip(), pinned, order)
        return _sale_patch(rail, key.strip(), pinned, order)
