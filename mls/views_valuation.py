import json
import math
from decimal import Decimal
from typing import Any, Dict, Optional

from django.db.models import Q
from django.utils import timezone
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework import status

from mls.models import Property
from mls.services.query_helpers import city_base_name
from mls.services.valuation import (
    compute_trend,
    match_agent,
    parse_lot_depth_from_dimensions,
    select_active_comps,
)
from mls.services.valuation.client_cma import (
    TARGET_MIN as CLIENT_TARGET_MIN,
    breakdown_rows,
    home_type_class,
    listing_type_class,
    lot_sqft,
    value_home,
    widen_to_low_confidence,
)
from mls.services.valuation.client_cma_data import gather_sold_candidates
from mls.services.valuation.momentum import annual_price_change
from mls.services.valuation.rent import estimate_rent, yearly_costs
from mls.services.valuation.avm_report import confidence_stars, property_details, subject_details
from mls.services.valuation.lot_dims import infer_lot_depth


def _fsa_from_postal(postal: Optional[str]) -> str:
    if not postal:
        return ""
    s = "".join(c for c in str(postal).upper() if c.isalnum())
    return s[:3] if len(s) >= 3 else ""


def _decimal_or_none(v: Any) -> Optional[Decimal]:
    if v is None or v == "":
        return None
    try:
        number = Decimal(str(v))
    except Exception:
        return None
    return number if number.is_finite() else None


def _int_or_none(v: Any) -> Optional[int]:
    if v is None or v == "":
        return None
    number = _float_or_none(v)
    return int(number) if number is not None and 0 <= number <= 1000 else None


def _float_or_none(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        number = float(v)
    except Exception:
        return None
    return number if math.isfinite(number) else None


def _coordinate(v: Any, limit: float) -> Optional[float]:
    number = _float_or_none(v)
    return number if number is not None and abs(number) <= limit else None


def _suggestion_label(p: Property) -> str:
    """"84 Dorset Dr, Brampton": the city only when the address lacks it."""
    label = (p.unparsed_address or "").strip()
    city = city_base_name(p.city)
    if city and city.lower() not in label.lower():
        label = f"{label}, {city}" if label else city
    return label


def _property_to_lookup_payload(p: Property) -> Dict[str, Any]:
    from mls.services.valuation.geocode import ensure_property_coordinates

    depth = infer_lot_depth(
        p.lot_size_dimensions,
        p.lot_size_area,
        p.frontage_length_numeric,
    )
    depth_alt = parse_lot_depth_from_dimensions(p.lot_size_dimensions)
    if depth is None and depth_alt is not None:
        depth = depth_alt
    lat, lng = ensure_property_coordinates(p)
    return {
        "listing_key": p.listing_key,
        "unparsed_address": p.unparsed_address or "",
        "postal_code": p.postal_code or "",
        "city": p.city or "",
        "city_region": p.city_region or "",
        "latitude": lat,
        "longitude": lng,
        "bedrooms_total": p.bedrooms_total,
        "bedrooms_partial": p.bedrooms_below_grade,
        "bathrooms_total": p.bathrooms_total_integer,
        "bathrooms_partial": p.bathrooms_partial,
        "living_area": float(p.living_area) if p.living_area else None,
        "above_grade_finished_area": float(p.above_grade_finished_area) if p.above_grade_finished_area else None,
        "parking_total": p.parking_total,
        "tax_annual_amount": float(p.tax_annual_amount) if p.tax_annual_amount else None,
        "property_sub_type": p.property_sub_type or "",
        "lot_frontage": float(p.frontage_length_numeric) if p.frontage_length_numeric else None,
        "lot_depth": float(depth) if depth is not None else None,
        "lot_size_dimensions": p.lot_size_dimensions or "",
    }


class ValuationAutocompleteAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        q = (request.query_params.get("q") or "").strip()
        if len(q) < 2:
            return Response({"results": []}, status=status.HTTP_200_OK)

        from mls.services.address_search import search_addresses
        from mls.services.query_helpers import looks_like_mls_number

        if looks_like_mls_number(q):
            # An MLS number: exact, indexed lookup.
            qs = list(
                Property.objects.filter(Q(listing_id__iexact=q) | Q(listing_key__iexact=q)).exclude(standard_status="Withheld")
                .order_by("-modification_timestamp")[:1]
            )
        else:
            # Tolerant of how an address is typed or pasted; indexed (see
            # services/address_search.py). Best match first, one per address.
            qs = search_addresses(q, limit=10)

        results = []
        for p in qs:
            fsa = _fsa_from_postal(p.postal_code)
            label = _suggestion_label(p)
            results.append(
                {
                    "label": label or p.listing_key,
                    "listing_key": p.listing_key,
                    "latitude": float(p.latitude) if p.latitude is not None else None,
                    "longitude": float(p.longitude) if p.longitude is not None else None,
                    "fsa": fsa,
                }
            )
        return Response({"results": results}, status=status.HTTP_200_OK)


class ValuationLookupAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        listing_key = (request.query_params.get("listing_key") or "").strip()
        address = (request.query_params.get("address") or "").strip()

        p = None
        if listing_key:
            p = Property.objects.filter(listing_key=listing_key).exclude(standard_status="Withheld").first()
        elif address and len(address) >= 3:
            p = Property.objects.filter(unparsed_address__icontains=address).first()

        if not p:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)

        return Response(_property_to_lookup_payload(p), status=status.HTTP_200_OK)


class ValuationEstimateAPIView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        try:
            body = request.data if isinstance(request.data, dict) else json.loads(request.body or "{}")
        except Exception:
            return Response({"detail": "Invalid JSON"}, status=status.HTTP_400_BAD_REQUEST)

        if not isinstance(body, dict):
            return Response({"detail": "Invalid JSON"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            return self._estimate(request, body)
        except Exception:
            import logging

            logging.getLogger(__name__).exception("valuation estimate failed")
            return Response(
                {"detail": "Estimate failed. Please try again in a moment."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def _estimate(self, request, body: Dict[str, Any]):
        listing_key = str(body.get("listing_key") or "").strip() or None
        prop = (
            Property.objects.filter(listing_key=listing_key).exclude(standard_status="Withheld").prefetch_related("rooms").first()
            if listing_key
            else None
        )

        # The value, rent and price growth come from MLS® sold and leased data.
        # On a listing's own page they need an account; the home-evaluation
        # form is a service its owner asks for.
        from mls.services.sold_access import viewer_can_view_sold

        from_listing_page = str(body.get("source") or "").strip().lower() == "listing"
        if from_listing_page and not viewer_can_view_sold(request.user):
            return Response({
                "detail": "Sign in to see the estimates for this home.",
                "estimate": {"low": 0, "market": 0, "high": 0, "quick_sale_low": 0, "quick_sale_high": 0},
                "rent": None, "breakdown": [], "trend": None, "comps": [], "comparables": [], "active_comps": [],
                "sparse": True, "confidence": None,
                "sold_locked": True, "sold_login_required": True, "access": "login_required",
            })

        # A hidden address still helps to find comparables; it is not returned.
        from mls.services.display_rules import hides_address

        hidden = prop is not None and hides_address(prop)
        private = (prop.private_location or {}) if hidden else {}

        postal = body.get("postal_code") or private.get("postal_code") or (prop.postal_code if prop else "") or ""
        city = body.get("city") or (prop.city if prop else "") or ""
        city_region = body.get("city_region") or (prop.city_region if prop else "") or ""

        lat = _coordinate(body.get("latitude"), 90)
        lng = _coordinate(body.get("longitude"), 180)
        if lat is None or lng is None:
            lat = _coordinate(private.get("latitude"), 90) or lat
            lng = _coordinate(private.get("longitude"), 180) or lng
        if lat is None and prop and prop.latitude is not None:
            lat = float(prop.latitude)
        if lng is None and prop and prop.longitude is not None:
            lng = float(prop.longitude)

        # Many rows ship without coordinates: take them from our own listings in
        # the same postal code or street, else ask the map service, else settle
        # for the middle of the postal area, so there are still sales to compare.
        located = "listing"
        nearby = (None, None, None)
        if lat is None or lng is None:
            from mls.services.valuation.geocode import approximate_location

            nearby = approximate_location(postal, prop.street_name if prop and not hidden else None)
            if nearby[2] in ("postal_code", "street"):
                lat, lng, located = nearby
        if lat is None or lng is None:
            from mls.services.valuation.geocode import geocode_address

            address = (
                private.get("unparsed_address") or (prop.unparsed_address if prop else "") or body.get("address") or ""
            )
            geo_lat, geo_lng = geocode_address(
                address,
                city=city,
                postal_code=postal,
            )
            if geo_lat is not None and geo_lng is not None:
                lat, lng = geo_lat, geo_lng
                if prop is not None and not hidden and (prop.latitude is None or prop.longitude is None):
                    Property.objects.filter(pk=prop.pk).update(
                        latitude=geo_lat,
                        longitude=geo_lng,
                    )

        if (lat is None or lng is None) and nearby[2]:
            lat, lng, located = nearby

        if lat is None or lng is None:
            return Response(
                {
                    "detail": (
                        "We couldn't place this address, so we can't tell which sales are nearby. "
                        "Ask an agent for a market analysis of this home."
                    ),
                    "estimate": {
                        "low": 0,
                        "market": 0,
                        "high": 0,
                        "quick_sale_low": 0,
                        "quick_sale_high": 0,
                    },
                    "breakdown": [],
                    "trend": {
                        "pct_30d": 0.0,
                        "pct_90d": 0.0,
                        "pct_12m": 0.0,
                        "applied": 0.0,
                        "source": None,
                        "series": [],
                    },
                    "comps": [],
                    "comparables": [],
                    "active_comps": [],
                    "agent": match_agent(_fsa_from_postal(postal), city, city_region),
                    "beta": True,
                    "sparse": True,
                    "ai": {
                        "suggested": None,
                        "weight": 0.0,
                        "rationale": None,
                        "adjustments": [],
                        "used": False,
                    },
                    "methodology": "hybrid_cma_v2",
                },
                status=status.HTTP_200_OK,
            )

        living = _decimal_or_none(body.get("living_area"))
        if living is not None and living <= 0:
            living = None
        if living is None and prop and prop.living_area:
            living = prop.living_area
        if living is None and prop and prop.above_grade_finished_area:
            living = prop.above_grade_finished_area

        # year_built / age are not form inputs. When a listing is linked, use
        # the feed value for comps/hedonic; otherwise leave unset.
        subject: Dict[str, Any] = {
            "latitude": lat,
            "longitude": lng,
            "postal_code": postal,
            "city": city,
            "city_region": city_region,
            "property_sub_type": body.get("property_sub_type") or (prop.property_sub_type if prop else "") or "",
            "bedrooms_total": _int_or_none(body.get("bedrooms_total")),
            "bedrooms_partial": _int_or_none(body.get("bedrooms_partial")),
            "bathrooms_total": _int_or_none(body.get("bathrooms_total")),
            "living_area": float(living) if living is not None else None,
            "parking_total": _int_or_none(body.get("parking_total")),
            "tax_annual_amount": _float_or_none(body.get("tax_annual_amount")),
            "lot_frontage": _float_or_none(body.get("lot_frontage")),
            "lot_depth": _float_or_none(body.get("lot_depth")),
            "year_built": prop.year_built if prop else None,
            "last_sold_price": _float_or_none(body.get("last_sold_price")),
            "last_sold_date": body.get("last_sold_date") or None,
        }

        if prop:
            if subject["bedrooms_total"] is None:
                subject["bedrooms_total"] = prop.bedrooms_total
            if subject["bedrooms_partial"] is None:
                subject["bedrooms_partial"] = prop.bedrooms_below_grade
            if subject["bathrooms_total"] is None:
                subject["bathrooms_total"] = prop.bathrooms_total_integer
            if subject["parking_total"] is None:
                subject["parking_total"] = prop.parking_total
            if subject["tax_annual_amount"] is None and prop.tax_annual_amount:
                subject["tax_annual_amount"] = float(prop.tax_annual_amount)
            if subject["lot_frontage"] is None and prop.frontage_length_numeric:
                subject["lot_frontage"] = float(prop.frontage_length_numeric)
            if subject["lot_depth"] is None:
                d = infer_lot_depth(
                    prop.lot_size_dimensions,
                    prop.lot_size_area,
                    prop.frontage_length_numeric,
                )
                if d is not None:
                    subject["lot_depth"] = float(d)
            # A rental's close price is a month's rent, not what the home sold for.
            sold_before = prop.close_price and prop.txn_type != "rent"
            if subject["last_sold_price"] is None and sold_before:
                subject["last_sold_price"] = float(prop.close_price)
            if not subject["last_sold_date"] and sold_before and prop.close_date:
                subject["last_sold_date"] = prop.close_date.isoformat()

        # Client CMA (see mls/services/valuation/client_cma.py): completed sales
        # only, exact property type, index-adjusted, feature-adjusted with local
        # rates, similarity-weighted; 80% comparables + 20% previous sale.
        if prop is not None:
            subject["type_class"] = listing_type_class(prop)
            subject["bedrooms_above"] = prop.bedrooms_above_grade
            subject["exclude_keys"] = [key for key in (prop.listing_key, prop.listing_id) if key]
        else:
            subject["type_class"] = home_type_class(subject.get("property_sub_type"))
        subject["lot_sqft"] = lot_sqft(frontage=subject.get("lot_frontage"), depth=subject.get("lot_depth"))
        if subject["lot_sqft"] is None and prop is not None:
            subject["lot_sqft"] = lot_sqft(
                area=prop.lot_size_area,
                area_units=prop.lot_size_units,
            )

        fsa = _fsa_from_postal(postal)
        trend = compute_trend(fsa, city=city, community=city_region or None)
        # Land, shops and offices are not homes: no price beats a wrong one.
        valuable = subject["type_class"] != "other"
        if valuable:
            # Steadier than the monthly medians, which only feed the chart.
            change = annual_price_change(city, subject["type_class"])
            trend = {**trend, "annual_change": change, "annual_source": "sold_close_price" if change is not None else None}
            if change is not None:
                trend["pct_12m"] = change
        own = set(subject.get("exclude_keys") or [])
        candidates = [
            row for row in (gather_sold_candidates(subject) if valuable else []) if row.get("listing_key") not in own
        ]
        model = value_home(subject, candidates, trend)
        if located == "area" and model["confidence"] in ("high", "medium"):
            # Right postal area, unknown street: wider range, and say so.
            model = widen_to_low_confidence(model)
        rent = estimate_rent(subject) if valuable else None
        active_comps = select_active_comps(subject)

        point = float(model.get("final_value") or 0)
        low = float(model.get("low") or 0)
        high = float(model.get("high") or 0)
        qsl = point * 0.89
        qsh = point * 0.94
        candidate_by_key = {}
        for cand in candidates:
            key = cand.get("listing_key")
            if key and key not in candidate_by_key:
                candidate_by_key[key] = cand
        analysis_by_key = {row["listing_key"]: row for row in model["comparables"] if row.get("listing_key")}
        comps = [candidate_by_key[key] for key in analysis_by_key if key in candidate_by_key]
        sold_count = model["summary"]["count"]
        # Too little to go on, or evidence that contradicts itself: no figure.
        sparse = sold_count < CLIENT_TARGET_MIN or point <= 0 or model["conflicting"]

        agent = match_agent(fsa, city, city_region)

        all_comp_rows = comps + [
            a for a in active_comps if a.get("listing_key") not in {c.get("listing_key") for c in comps}
        ]
        listing_keys = [c.get("listing_key") for c in all_comp_rows if c.get("listing_key")]
        comp_props = {
            p.listing_key: p
            for p in Property.objects.filter(listing_key__in=listing_keys).prefetch_related(
                "rooms", "media"
            )
        }

        # Primary photo per listing for for-sale suggestion cards.
        photo_by_key: Dict[str, str] = {}
        for key, prop_row in comp_props.items():
            media = next(
                (
                    item
                    for item in sorted(
                        prop_row.media.all(),
                        key=lambda m: (0 if getattr(m, "is_preferred", False) else 1, getattr(m, "order", 0) or 0),
                    )
                    if (getattr(item, "media_url", None) or "").strip()
                ),
                None,
            )
            if media:
                photo_by_key[key] = (media.media_url or "").strip()

        def _comp_out(c: Dict[str, Any], *, include_photo: bool = True) -> Dict[str, Any]:
            details = property_details(comp_props.get(c.get("listing_key")))
            # Enrich from AMPRE/proxy fields when the local catalogue row is gone.
            if not details.get("address") and c.get("unparsed_address"):
                details["address"] = c.get("unparsed_address")
            if not details.get("city") and c.get("city"):
                details["city"] = c.get("city")
            if not details.get("community") and c.get("city_region"):
                details["community"] = c.get("city_region")
            if details.get("list_price") is None and c.get("list_price") is not None:
                details["list_price"] = c.get("list_price")
            sold_price = c.get("close_price") if c.get("close_price") is not None else c.get("price")
            if details.get("last_sold_price") is None and sold_price is not None:
                details["last_sold_price"] = sold_price
            if details.get("days_on_market") is None and c.get("days_on_market") is not None:
                details["days_on_market"] = c.get("days_on_market")
            if details.get("year_built") is None and c.get("year_built") is not None:
                details["year_built"] = c.get("year_built")
            if details.get("floor_area_sqft") is None and c.get("living_area") is not None:
                details["floor_area_sqft"] = c.get("living_area")
            if details.get("bedrooms") is None and c.get("bedrooms_total") is not None:
                details["bedrooms"] = c.get("bedrooms_total")
            if details.get("bathrooms_full") is None and c.get("bathrooms_total_integer") is not None:
                details["bathrooms_full"] = c.get("bathrooms_total_integer")
            payload = {
                "listing_key": c.get("listing_key"),
                "price": c.get("price"),
                "close_price": sold_price,
                "list_price": c.get("list_price"),
                "bedrooms_total": c.get("bedrooms_total"),
                "bathrooms_total_integer": c.get("bathrooms_total_integer"),
                "living_area": c.get("living_area"),
                "unparsed_address": c.get("unparsed_address") or "",
                "city": c.get("city") or "",
                "distance_km": c.get("distance_km"),
                "source": c.get("source"),
                "event_date": c.get("event_date"),
                "days_on_market": c.get("days_on_market"),
                "details": details,
            }
            if include_photo:
                key = c.get("listing_key") or ""
                payload["image_url"] = photo_by_key.get(key) or None
            return payload

        # Comparison table: the comparables the model used, best match first.
        comps_out = []
        for c in comps:
            row = _comp_out(c)
            row["analysis"] = analysis_by_key.get(c.get("listing_key"))
            row["data_source"] = c.get("data_source")
            comps_out.append(row)
        active_out = [_comp_out(c, include_photo=True) for c in active_comps]

        from mls.services.sold_access import redact_sold_comp_row, viewer_can_view_sold

        can_view_sold = viewer_can_view_sold(request.user)
        valuation = {key: value for key, value in model.items() if key != "comparables"}
        if not can_view_sold:
            comps_out = [{**redact_sold_comp_row(row), "analysis": None} for row in comps_out]
            # Sold-price statistics are MLS® sold data: account holders only.
            valuation["summary"] = {
                key: (None if "price" in key else value) for key, value in valuation["summary"].items()
            }
            valuation["historical"] = {**valuation["historical"], "purchase_price": None}

        # Distances to known homes would give a hidden home's place away, and
        # from a guessed place they would be wrong.
        if hidden or located != "listing":
            for row in (*comps_out, *active_out):
                row["distance_km"] = None
                if isinstance(row.get("analysis"), dict):
                    row["analysis"] = {k: v for k, v in row["analysis"].items() if "distance" not in k}

        # Every listing shown names its brokerage; DDF ones also link to REALTOR.ca.
        from homepage.services.feeds import with_listing_credit

        comps_out, active_out = with_listing_credit(comps_out), with_listing_credit(active_out)

        breakdown = breakdown_rows(model)

        user = request.user if getattr(request, "user", None) and request.user.is_authenticated else None
        # A property page works out its estimate by itself on every view; only
        # the home-evaluation form is somebody asking for a valuation.
        if user and getattr(user, "email", None) and not from_listing_page:
            import hashlib

            from django.core.cache import cache

            from mls.services.background import run_in_background
            from mls.services.lead_ghl import push_lead_to_ghl

            address = (prop.unparsed_address if prop else None) or body.get("address") or postal or city
            # Record the lead once per user and home per day, and never make the
            # visitor wait on the CRM (several GoHighLevel calls in a row).
            home_id = str((prop.listing_key if prop else address) or "")
            lead_key = f"valuation-lead:{user.pk}:{hashlib.md5(home_id.encode()).hexdigest()}"
            if cache.add(lead_key, 1, timeout=60 * 60 * 24):
                run_in_background(
                    push_lead_to_ghl,
                    email=user.email,
                    first_name=getattr(user, "first_name", ""),
                    last_name=getattr(user, "last_name", ""),
                    phone=getattr(user, "phone", None),
                    source="home-valuation",
                    tags=["home-valuation"],
                    note=(
                        f"Address: {address or 'Not given'}\n"
                        + (f"City: {city}\n" if city else "")
                        + (f"Estimate: ${point:,.0f}" if point > 0 else "Estimate: not enough recent sales nearby")
                    ),
                    user=user,
                )

        detail = None
        if not valuable:
            detail = (
                "Our online estimate covers homes only, not land, commercial space or mobile homes. "
                "Ask an agent for a market analysis of this property."
            )
        elif point <= 0:
            detail = (
                "There are not enough recent completed sales of similar homes nearby to value this "
                "home reliably. Ask an agent for a manual market analysis."
            )
        elif model["conflicting"]:
            detail = (
                "Recent sales nearby and this home's property tax point to very different values, so an online "
                "estimate would not be reliable. Ask an agent for a manual market analysis."
            )
        return Response(
            {
                "detail": detail,
                "estimate": {
                    "low": round(low, 2),
                    "market": round(point, 2),
                    "high": round(high, 2),
                    "quick_sale_low": round(qsl, 2),
                    "quick_sale_high": round(qsh, 2),
                },
                "rent": rent,
                "yearly_costs": yearly_costs(
                    subject.get("tax_annual_amount"),
                    prop.association_fee if prop else None,
                    prop.association_fee_frequency if prop else None,
                    subject["type_class"],
                ),
                "breakdown": breakdown,
                "trend": trend if can_view_sold else None,
                # Sold comparison table — keep both keys; some FE builds read `comparables`.
                "comps": comps_out,
                "comparables": comps_out,
                "active_comps": active_out,
                "sold_locked": not can_view_sold,
                "sold_login_required": not can_view_sold,
                "access": "login_required" if not can_view_sold else "granted",
                "agent": agent,
                "beta": True,
                "sparse": sparse,
                "confidence": model["confidence"],
                "location": located,
                # Good to a block or a street: enough to look up schools.
                "search_point": (
                    {"latitude": lat, "longitude": lng}
                    if located in ("postal_code", "street") and not hidden
                    else None
                ),
                "confidence_stars": confidence_stars(model["confidence"], sold_count),
                "valuation_date": timezone.localdate().isoformat(),
                "subject_details": subject_details(prop, {**subject, "postal_code": None} if hidden else subject),
                # The client's model has no AI step; kept for older frontends.
                "ai": {"suggested": None, "weight": 0.0, "rationale": None, "adjustments": [], "used": False, "confidence": None},
                "methodology": model["method"],
                "cma_point": model.get("comparable_value"),
                "prior_sale_anchor": model["historical"].get("value") if model["historical"].get("used") else None,
                "valuation": valuation,
            },
            status=status.HTTP_200_OK,
        )
