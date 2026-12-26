"""Staff user tracking for the Studio: a user directory and a per-user profile.

``/studio/activity/`` is a site-wide report with the latest 40 events. These
endpoints follow ONE person: who they are, how engaged they are, what they are
looking for (cities, prices, home types), the devices they use, what they
saved, the leads they sent, and every event they left, paginated.

Customers module: reads need customers.view, the CSV export customers.export,
archiving or restoring an account customers.delete, and erasing one for good
customers.permanent_delete (plus re-authentication). Events come from the tables the site
already writes (listing views, searches, pre-con clicks, assistant questions,
favourites, saved searches, alerts, inquiries, submissions).
"""

from __future__ import annotations

import csv
import logging
import re
from collections import Counter
from datetime import datetime, timedelta
from statistics import median

from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import StreamingHttpResponse
from django.db.models import Count, IntegerField, Max, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from mls.models import (
    AccountDeletionLog,
    AIAssistLog,
    AISearchLog,
    ListingSubmission,
    ListingViewEvent,
    PreconActivityEvent,
    PropertyInquiry,
    SavedSearch,
    SearchEvent,
    UserFavorite,
)
from mls.views_activity import _email, _property_snapshot, _props_by_key
from access.audit import record
from access.permissions import ModulePermission, denied_message, holds_owner_role, is_owner, user_has
from access.services import active_owner_count
from accounts.archive import archive_account, restore_account

try:
    from homepage.models import NearbyAlert, NewsletterSubscriber
except Exception:  # pragma: no cover - homepage app is part of this project
    NearbyAlert = None
    NewsletterSubscriber = None

User = get_user_model()
logger = logging.getLogger(__name__)

TIMELINE_KINDS = {
    "listing_view", "favorite", "saved_search", "search", "ai_search", "ai_assist",
    "precon_view", "precon_floor_plans", "precon_pricing", "precon_contact",
    "inquiry", "submission", "alert", "newsletter", "signup",
}
# Studio filter chips → the kinds they cover.
KIND_GROUPS = {
    "views": {"listing_view", "precon_view"},
    "saves": {"favorite", "saved_search", "alert", "newsletter"},
    "searches": {"search", "ai_search", "ai_assist"},
    "precon": {"precon_view", "precon_floor_plans", "precon_pricing", "precon_contact"},
    "leads": {"inquiry", "submission", "precon_contact"},
}


class UserDirectoryPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 100


def _window(raw, default=90, cap=365) -> int:
    try:
        days = int(raw)
    except (TypeError, ValueError):
        days = default
    return max(1, min(days, cap))


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _providers(user) -> list[str]:
    providers = []
    if getattr(user, "google_id", None):
        providers.append("google")
    if getattr(user, "facebook_id", None):
        providers.append("facebook")
    if user.has_usable_password():
        providers.append("email")
    return providers


def _account(user) -> dict:
    return {
        "id": user.pk,
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "name": user.full_name or user.email,
        "phone": user.phone or None,
        "phone_verified": bool(getattr(user, "phone_verified", False)),
        # is_active stays False until the email address is verified, and is
        # also False while a deleted account waits out its grace period.
        "email_verified": bool(user.is_active or user.deletion_scheduled_at),
        "deletion_scheduled_at": _iso(user.deletion_scheduled_at),
        # Archived from Studio (accounts/archive.py): can't sign in, listings hidden.
        "archived_at": _iso(getattr(user, "archived_at", None)),
        "is_staff": bool(user.is_staff),
        "avatar_url": getattr(user, "avatar_url", None) or None,
        "providers": _providers(user),
        "date_joined": _iso(user.date_joined),
        "last_login": _iso(user.last_login),
        "crm_linked": bool(getattr(user, "ghl_contact_id", None)),
    }


def _latest(model, field="created_at"):
    return Subquery(
        model.objects.filter(user=OuterRef("pk")).order_by(f"-{field}").values(field)[:1]
    )


def _count_since(model, since):
    return Coalesce(
        Subquery(
            model.objects.filter(user=OuterRef("pk"), created_at__gte=since)
            .values("user")
            .annotate(n=Count("id"))
            .values("n")[:1],
            output_field=IntegerField(),
        ),
        0,
    )


def _count_all(model):
    return Coalesce(
        Subquery(
            model.objects.filter(user=OuterRef("pk")).values("user").annotate(n=Count("id")).values("n")[:1],
            output_field=IntegerField(),
        ),
        0,
    )


# --------------------------------------------------------------------------
# Directory
# --------------------------------------------------------------------------


def _directory_queryset(params, now):
    """Users matching the Studio directory's ``status`` / ``q`` / ``segment`` / ``sort``.

    Shared by the paged list and the CSV export, so an export always holds
    exactly the rows the list shows. ``status`` is ``active`` (the default:
    archived accounts are hidden) or ``archived``. Returns
    ``(queryset, active7, active30)``.
    """
    since30 = now - timedelta(days=30)
    since7 = now - timedelta(days=7)

    qs = User.objects.all()
    if directory_status(params) == "archived":
        qs = qs.filter(archived_at__isnull=False)
    else:
        qs = qs.filter(archived_at__isnull=True)
    query = (params.get("q") or "").strip()[:120]
    if query:
        filters = (
            Q(email__icontains=query)
            | Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
            | Q(phone__icontains=query)
        )
        if query.isdigit():
            filters |= Q(pk=int(query))
        qs = qs.filter(filters)

    qs = qs.annotate(
        last_view_at=_latest(ListingViewEvent),
        last_search_at=_latest(SearchEvent),
        last_precon_at=_latest(PreconActivityEvent),
        last_assist_at=_latest(AIAssistLog),
        last_favorite_at=_latest(UserFavorite),
        last_inquiry_at=_latest(PropertyInquiry),
        views_30d=_count_since(ListingViewEvent, since30),
        searches_30d=_count_since(SearchEvent, since30),
        favorites_total=_count_all(UserFavorite),
        saved_searches_total=_count_all(SavedSearch),
        inquiries_total=_count_all(PropertyInquiry),
    )

    # Users who did anything in a window, for segments and the summary.
    def active_ids(since):
        ids = set()
        for model in (ListingViewEvent, SearchEvent, PreconActivityEvent, AIAssistLog, UserFavorite, PropertyInquiry):
            ids.update(
                model.objects.filter(created_at__gte=since, user__isnull=False)
                .values_list("user_id", flat=True)
                .distinct()
            )
        return ids

    active7 = active_ids(since7)
    active30 = active_ids(since30)

    segment = params.get("segment") or ""
    if segment == "active7":
        qs = qs.filter(pk__in=active7)
    elif segment == "new7":
        qs = qs.filter(date_joined__gte=since7)
    elif segment == "leads":
        qs = qs.filter(inquiries_total__gt=0)
    elif segment == "dormant":
        qs = qs.exclude(pk__in=active30)

    sort = params.get("sort") or "recent"
    if sort == "joined":
        qs = qs.order_by("-date_joined", "-pk")
    elif sort == "views":
        qs = qs.order_by("-views_30d", "-date_joined")
    elif sort == "login":
        qs = qs.order_by(models_nulls_last("last_login"), "-date_joined")
    else:  # "recent": most recently viewed a listing, then newest accounts
        qs = qs.order_by(models_nulls_last("last_view_at"), "-date_joined")
    return qs, active7, active30


def directory_status(params) -> str:
    """``archived`` or ``active`` (anything else means active)."""
    return "archived" if (params.get("status") or "").strip().lower() == "archived" else "active"


def _activity_row(user) -> dict:
    """The directory's per-user engagement columns (needs the annotations above)."""
    seen = [
        value
        for value in (
            user.last_view_at, user.last_search_at, user.last_precon_at,
            user.last_assist_at, user.last_favorite_at, user.last_inquiry_at,
        )
        if value
    ]
    return {
        "last_active_at": _iso(max(seen)) if seen else None,
        "views_30d": user.views_30d,
        "searches_30d": user.searches_30d,
        "favorites_total": user.favorites_total,
        "saved_searches_total": user.saved_searches_total,
        "inquiries_total": user.inquiries_total,
    }


class StudioUserDirectoryAPIView(APIView):
    """GET /api/mls/studio/users/?status=active|archived&q=&sort=active|recent|joined|views&segment=&page=

    One row per account with last sign-in, last activity and 30-day engagement.
    ``status`` defaults to ``active``: archived accounts show only under
    ``archived``. The summary counts active accounts, plus ``archived``.
    ``segment``: ``active7`` (did something in 7 days), ``new7`` (joined in 7
    days), ``leads`` (sent an inquiry), ``dormant`` (nothing in 30 days).
    """

    permission_classes = [ModulePermission]
    access_module = "customers"

    def get(self, request):
        now = timezone.now()
        since7 = now - timedelta(days=7)
        qs, active7, active30 = _directory_queryset(request.query_params, now)

        paginator = UserDirectoryPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        rows = [{**_account(user), **_activity_row(user)} for user in page]
        response = paginator.get_paginated_response(rows)
        active_users = User.objects.filter(archived_at__isnull=True)
        response.data["summary"] = {
            "total": active_users.count(),
            "archived": User.objects.filter(archived_at__isnull=False).count(),
            "new_7d": active_users.filter(date_joined__gte=since7).count(),
            "active_7d": len(active7),
            "active_30d": len(active30),
            "with_leads": PropertyInquiry.objects.filter(user__isnull=False).values("user").distinct().count(),
        }
        return response


# Column title -> value for one exported user. Order here is column order.
EXPORT_COLUMNS = (
    ("User ID", lambda u, a: u.pk),
    ("Name", lambda u, a: u.full_name),
    ("First name", lambda u, a: u.first_name),
    ("Last name", lambda u, a: u.last_name),
    ("Email", lambda u, a: u.email),
    ("Phone", lambda u, a: u.phone or ""),
    ("Phone verified", lambda u, a: _yes(u.phone_verified)),
    ("Email verified", lambda u, a: _yes(u.is_active or u.deletion_scheduled_at)),
    ("Sign-in methods", lambda u, a: ", ".join(p.capitalize() for p in _providers(u))),
    ("Staff", lambda u, a: _yes(u.is_staff)),
    ("In CRM", lambda u, a: _yes(u.ghl_contact_id)),
    ("Joined", lambda u, a: _local(u.date_joined)),
    ("Last sign-in", lambda u, a: _local(u.last_login)),
    ("Last active", lambda u, a: _local(parse_datetime(a["last_active_at"])) if a["last_active_at"] else ""),
    ("Listing views (30 days)", lambda u, a: a["views_30d"]),
    ("Searches (30 days)", lambda u, a: a["searches_30d"]),
    ("Saved homes", lambda u, a: a["favorites_total"]),
    ("Saved searches", lambda u, a: a["saved_searches_total"]),
    ("Inquiries", lambda u, a: a["inquiries_total"]),
    ("Account deleted on", lambda u, a: _local(u.deletion_scheduled_at)),
    ("Archived on", lambda u, a: _local(u.archived_at)),
)


def _yes(value) -> str:
    return "Yes" if value else "No"


def _local(value) -> str:
    """Toronto time, the way the team reads it, e.g. 2026-12-15 09:30."""
    return timezone.localtime(value).strftime("%Y-%m-%d %H:%M") if value else ""


def _csv_safe(value):
    """Stop a spreadsheet from running a cell as a formula (CSV injection).

    Names, emails and phones are typed by users; one starting with =, +, - or
    @ would otherwise be evaluated when the file is opened in Excel or Sheets.
    """
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


class _Echo:
    """csv.writer target that hands each row back instead of buffering it."""

    def write(self, value):
        return value


class StudioUserExportAPIView(APIView):
    """GET /api/mls/studio/users/export/?status=&q=&segment=&sort=

    The user directory as a CSV download, with the same filters as the list
    and every page, not just the one on screen. Needs customers.export; each
    export is logged and audited with who ran it, since the file holds
    contact details.
    """

    permission_classes = [ModulePermission]
    access_module = "customers"
    access_actions = {"GET": "export", "HEAD": "export"}

    def get(self, request):
        now = timezone.now()
        qs, _active7, _active30 = _directory_queryset(request.query_params, now)
        logger.info(
            "Studio user export by user id=%s (q=%r segment=%r)",
            request.user.pk, request.query_params.get("q", ""), request.query_params.get("segment", ""),
        )
        record(
            request,
            action="customers.export",
            module="customers",
            metadata={
                "format": "csv",
                "filters": {key: request.query_params.get(key, "") for key in ("status", "q", "segment", "sort")},
            },
        )

        writer = csv.writer(_Echo())

        def rows():
            # BOM first so Excel opens accented names as UTF-8.
            yield "\ufeff" + writer.writerow([title for title, _ in EXPORT_COLUMNS])
            for user in qs.iterator(chunk_size=500):
                activity = _activity_row(user)
                yield writer.writerow([_csv_safe(get(user, activity)) for _, get in EXPORT_COLUMNS])

        filename = f"homeatlas-users-{timezone.localtime(now):%Y-%m-%d}.csv"
        response = StreamingHttpResponse(rows(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "private, no-store"
        return response


def models_nulls_last(field: str):
    from django.db.models import F

    return F(field).desc(nulls_last=True)


# --------------------------------------------------------------------------
# Profile
# --------------------------------------------------------------------------

_BROWSERS = (
    ("Edge", r"Edg/"), ("Opera", r"OPR/"), ("Samsung Internet", r"SamsungBrowser"),
    ("Chrome", r"Chrome/|CriOS"), ("Firefox", r"Firefox/|FxiOS"), ("Safari", r"Safari/"),
)
_SYSTEMS = (
    ("iPhone", r"iPhone"), ("iPad", r"iPad"), ("Android", r"Android"), ("Windows", r"Windows"),
    ("macOS", r"Mac OS X|Macintosh"), ("Linux", r"Linux"),
)


def describe_user_agent(ua: str) -> dict:
    """Browser / OS / device class from a user-agent string (best effort)."""
    ua = ua or ""
    browser = next((name for name, pattern in _BROWSERS if re.search(pattern, ua)), "Unknown browser")
    system = next((name for name, pattern in _SYSTEMS if re.search(pattern, ua)), "Unknown OS")
    if re.search(r"iPad|Tablet", ua):
        device = "Tablet"
    elif re.search(r"Mobi|iPhone|Android", ua):
        device = "Mobile"
    elif ua:
        device = "Desktop"
    else:
        device = "Unknown"
    return {"browser": browser, "os": system, "device": device}


def _filter_label(filters: dict) -> str:
    if not isinstance(filters, dict):
        return ""
    bits = []
    for key in ("city", "transaction_type", "property_type", "home_type", "beds", "min_price", "max_price",
                "price_min", "price_max", "q", "search"):
        value = filters.get(key)
        if value in (None, "", []):
            continue
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value[:3])
        label = key.replace("_", " ")
        bits.append(f"{label}: {value}")
    return " · ".join(bits[:6])


TEAM_NEEDS_ADMIN = "Only a full admin can delete a team account."
TEAM_NEEDS_OWNER = {
    "archive": "Only the Owner can archive a team account.",
    "restore": "Only the Owner can restore a team account.",
}
LAST_ADMIN = "This is the only admin account. Make someone else an admin first."
LAST_OWNER = "This is the only active Owner. Make someone else an Owner first."


def is_team_account(user) -> bool:
    return bool(user.is_staff or user.is_superuser or getattr(user, "can_author", False))


def account_role(user) -> str:
    if user.is_superuser:
        return "admin"
    if user.is_staff:
        return "staff"
    if getattr(user, "can_author", False):
        return "author"
    return "member"


def _acts_as_owner(actor) -> bool:
    return bool(getattr(actor, "is_superuser", False) or is_owner(actor))


def _last_owner_refusal(user) -> str | None:
    """Refusal if ``user`` is the last active full admin / Owner, else None.

    An archived account is already out of the count, so erasing it never
    leaves the Studio without an Owner.
    """
    if getattr(user, "archived_at", None) is not None:
        return None
    if user.is_superuser and not (
        User.objects.filter(is_superuser=True, is_active=True, archived_at__isnull=True).exclude(pk=user.pk).exists()
    ):
        return LAST_ADMIN
    if holds_owner_role(user) and active_owner_count(exclude=user) == 0:
        return LAST_OWNER
    return None


def account_action_refusal(actor, user, verb: str = "delete") -> str | None:
    """Why ``actor`` may not ``verb`` (delete, archive, restore) ``user``, or None.

    The Owner (or a full admin) acts on anyone; other staff act on members
    only. Nobody archives or deletes themselves here (Account -> Delete keeps
    the 30-day grace), and the last active Owner / full admin always stays.
    Permission codes are checked separately.
    """
    if user.pk == actor.pk:
        if verb == "delete":
            return "You can't delete your own account here. Use Account → Delete account instead."
        return f"You can't {verb} your own account."
    if is_team_account(user) and not _acts_as_owner(actor):
        return TEAM_NEEDS_OWNER.get(verb, TEAM_NEEDS_ADMIN)
    if verb != "restore":
        return _last_owner_refusal(user)
    return None


def deletion_refusal(actor, user) -> str | None:
    """Why ``actor`` may not permanently delete ``user`` from Studio, or None."""
    return account_action_refusal(actor, user, "delete")


def _refusal_status(refusal: str) -> int:
    return 403 if refusal == TEAM_NEEDS_ADMIN or refusal in TEAM_NEEDS_OWNER.values() else 400


def deletion_recipients(user):
    """Active team members who can take over a deleted person's listings."""
    return (
        User.objects.filter(is_active=True)
        .filter(Q(is_staff=True) | Q(is_superuser=True) | Q(can_author=True))
        .exclude(pk=user.pk)
        .order_by("first_name", "last_name", "email")
    )


def _person(user) -> dict:
    return {"id": user.pk, "name": user.full_name or user.email, "email": user.email, "role": account_role(user)}


class StudioUserDeletePreviewAPIView(APIView):
    """GET /api/mls/studio/users/<id>/delete-preview/ — what archiving or deleting would do.

    ``archived`` (and ``archived_at``); ``can_archive`` / ``archive_reason``
    (customers.delete; false once archived); ``can_restore`` /
    ``restore_reason`` (customers.delete; only when archived);
    ``can_permanently_delete`` / ``permanent_delete_reason``
    (customers.permanent_delete; works on active and archived accounts).
    ``can_delete`` / ``reason`` mirror the permanent-delete pair for older
    clients. Also: whether it is a team account (the delete dialog then asks
    for their email), how many listings move and to whom they can go, and how
    many blog posts lose their author. Needs customers.view.
    """

    permission_classes = [ModulePermission]
    access_module = "customers"

    def get(self, request, pk):
        user = User.objects.filter(pk=pk).first()
        if user is None:
            return Response({"error": "User not found."}, status=404)
        from vlog.models import VlogPost

        listings = ListingSubmission.objects.filter(submitted_by=user)
        live = listings.filter(status=ListingSubmission.Status.APPROVED).count()
        archived = user.archived_at is not None

        def reason_for(verb, code):
            if not user_has(request.user, code):
                return denied_message(code)
            return account_action_refusal(request.user, user, verb)

        delete_reason = reason_for("delete", "customers.permanent_delete")
        if archived:
            archive_reason = "This account is already archived."
            restore_reason = reason_for("restore", "customers.delete")
        else:
            archive_reason = reason_for("archive", "customers.delete")
            restore_reason = "This account isn't archived."
        recipients = [_person(member) for member in deletion_recipients(user)[:200]]
        return Response(
            {
                "archived": archived,
                "archived_at": _iso(user.archived_at),
                "can_archive": archive_reason is None,
                "archive_reason": archive_reason,
                "can_restore": restore_reason is None,
                "restore_reason": restore_reason,
                "can_permanently_delete": delete_reason is None,
                "permanent_delete_reason": delete_reason,
                "can_delete": delete_reason is None,
                "reason": delete_reason,
                "is_team": is_team_account(user),
                "role": account_role(user),
                "name": user.full_name or user.email,
                "email": user.email,
                "listings": listings.count(),
                "live_listings": live,
                "blog_posts": VlogPost.objects.filter(author=user).count(),
                "recipients": recipients,
                "default_recipient": request.user.pk if any(r["id"] == request.user.pk for r in recipients) else None,
            }
        )


def _hidden_listing_count(user) -> int:
    return ListingSubmission.objects.filter(
        submitted_by=user, status=ListingSubmission.Status.APPROVED, publication_consent=True
    ).count()


class StudioUserArchiveAPIView(APIView):
    """POST /api/mls/studio/users/<id>/archive/ — archive an account (reversible).

    They can't sign in and every token they hold stops working, their listings
    are hidden from the public site and alerts stop. Nothing is erased; see
    accounts/archive.py. Same refusals as deleting (not yourself, team
    accounts only by the Owner, never the last active Owner). Needs
    customers.delete; audited as ``customers.archive``.
    """

    permission_classes = [ModulePermission]
    access_module = "customers"
    access_actions = {"POST": "delete"}

    def post(self, request, pk):
        user = User.objects.filter(pk=pk).first()
        if user is None:
            return Response({"error": "User not found."}, status=404)
        if user.archived_at is not None:
            return Response({"error": "This account is already archived."}, status=400)
        refusal = account_action_refusal(request.user, user, "archive")
        if refusal:
            return Response({"error": refusal}, status=_refusal_status(refusal))
        hidden = _hidden_listing_count(user)
        archive_account(user, actor=request.user)
        record(
            request,
            action="customers.archive",
            module="customers",
            target_type="accounts.user",
            target_id=str(user.pk),
            target_repr=user.email or "",
            changes={"archived": {"from": False, "to": True}},
            metadata={"role": account_role(user), "listings_hidden": hidden},
        )
        return Response({"archived": True, "archived_at": _iso(user.archived_at), "listings_hidden": hidden})


class StudioUserRestoreAPIView(APIView):
    """POST /api/mls/studio/users/<id>/restore/ — undo an archive.

    They can sign in again (old sessions stay ended), their listings return
    and alerts resume. Needs customers.delete; audited as ``customers.restore``.
    """

    permission_classes = [ModulePermission]
    access_module = "customers"
    access_actions = {"POST": "delete"}

    def post(self, request, pk):
        user = User.objects.filter(pk=pk).first()
        if user is None:
            return Response({"error": "User not found."}, status=404)
        if user.archived_at is None:
            return Response({"error": "This account isn't archived."}, status=400)
        refusal = account_action_refusal(request.user, user, "restore")
        if refusal:
            return Response({"error": refusal}, status=_refusal_status(refusal))
        archived_at = user.archived_at
        restore_account(user, actor=request.user)
        record(
            request,
            action="customers.restore",
            module="customers",
            target_type="accounts.user",
            target_id=str(user.pk),
            target_repr=user.email or "",
            changes={"archived": {"from": True, "to": False}},
            metadata={"role": account_role(user), "archived_at": _iso(archived_at),
                      "listings_restored": _hidden_listing_count(user)},
        )
        return Response({"archived": False, "archived_at": None})


class StudioUserProfileAPIView(APIView):
    """GET /api/mls/studio/users/<id>/?days=90 — everything about one account.

    DELETE permanently erases an account at once (no grace period), active or
    archived: their saved homes, searches, alerts and notes go with it; their
    submitted listings move to a team member; inquiries, analytics and blog
    posts stay, detached. The Owner deletes anyone but themselves and the last
    Owner; other staff delete members only. Every deletion is recorded in
    AccountDeletionLog and the audit log. GET needs customers.view; DELETE
    needs customers.permanent_delete and, as a sensitive action, a fresh
    re-authentication (X-Reauth-Token, see access.permissions.require_reauth).
    Archiving (StudioUserArchiveAPIView) is the everyday alternative.
    """

    permission_classes = [ModulePermission]
    access_module = "customers"
    # permanent_delete is in SENSITIVE_ACTIONS, so ModulePermission also asks
    # for re-authentication (403 reauth_required) when ACCESS_REQUIRE_REAUTH.
    access_actions = {"DELETE": "permanent_delete"}

    def delete(self, request, pk):
        """Erase the account now. Body (or query): ``transfer_to`` (team member
        id who receives their listings; defaults to you) and, for a team
        account, ``confirm_email`` (their email, typed out)."""
        user = User.objects.filter(pk=pk).first()
        if user is None:
            return Response({"error": "User not found."}, status=404)
        refusal = deletion_refusal(request.user, user)
        if refusal:
            return Response({"error": refusal}, status=_refusal_status(refusal))

        data = request.data if isinstance(request.data, dict) else {}
        team = is_team_account(user)
        if team:
            typed = str(data.get("confirm_email") or request.query_params.get("confirm_email") or "").strip()
            if typed.lower() != (user.email or "").strip().lower():
                return Response({"error": "Type their email exactly to confirm."}, status=400)

        listings = ListingSubmission.objects.filter(submitted_by=user)
        listing_count = listings.count()
        recipient = None
        if listing_count:
            raw = data.get("transfer_to") or request.query_params.get("transfer_to")
            try:
                recipient_id = int(raw) if raw not in (None, "") else request.user.pk
            except (TypeError, ValueError):
                return Response({"error": "Choose who receives their listings."}, status=400)
            recipient = deletion_recipients(user).filter(pk=recipient_id).first()
            if recipient is None:
                return Response({"error": "Their listings can only move to an active team member."}, status=400)

        from vlog.models import VlogPost

        posts = VlogPost.objects.filter(author=user).count()
        with transaction.atomic():
            # .update() moves them without the review emails a save could send.
            moved = listings.update(submitted_by=recipient) if recipient else 0
            AccountDeletionLog.objects.create(
                deleted_by=request.user,
                deleted_by_email=request.user.email or "",
                deleted_user_id=user.pk,
                deleted_email=user.email or "",
                deleted_name=(user.full_name or "")[:255],
                deleted_role=account_role(user),
                listings_moved=moved,
                moved_to=recipient,
                moved_to_email=(recipient.email if recipient else "") or "",
                blog_posts_unassigned=posts,
            )
            user_id = user.pk
            deleted_email = user.email or ""
            deleted_role = account_role(user)
            was_archived = user.archived_at is not None
            user.delete()
        record(
            request,
            action="customers.delete",
            module="customers",
            target_type="accounts.user",
            target_id=str(user_id),
            target_repr=deleted_email,
            metadata={
                "role": deleted_role,
                "was_archived": was_archived,
                "listings_moved": moved,
                "moved_to": recipient.pk if recipient else None,
                "blog_posts_unassigned": posts,
            },
        )
        logger.info(
            "Studio user %s deleted account id=%s (%s listings moved to %s)",
            request.user.pk,
            user_id,
            moved,
            recipient.pk if recipient else None,
        )
        return Response(
            {
                "listings_moved": moved,
                "moved_to": _person(recipient) if recipient else None,
                "blog_posts_unassigned": posts,
            }
        )

    def get(self, request, pk):
        user = User.objects.filter(pk=pk).first()
        if user is None:
            return Response({"error": "User not found."}, status=404)
        days = _window(request.query_params.get("days"))
        now = timezone.now()
        since = now - timedelta(days=days)

        views = ListingViewEvent.objects.filter(user=user)
        views_w = views.filter(created_at__gte=since)
        precon = PreconActivityEvent.objects.filter(user=user)
        precon_w = precon.filter(created_at__gte=since)
        searches = SearchEvent.objects.filter(user=user)
        searches_w = searches.filter(created_at__gte=since)
        ai_w = AISearchLog.objects.filter(user=user, created_at__gte=since)
        assist = AIAssistLog.objects.filter(user=user)
        assist_w = assist.filter(created_at__gte=since)
        inquiries = PropertyInquiry.objects.filter(user=user)
        favorites = UserFavorite.objects.filter(user=user)
        saved = SavedSearch.objects.filter(user=user)
        submissions = ListingSubmission.objects.filter(submitted_by=user).exclude(status=ListingSubmission.Status.DRAFT)
        alerts = NearbyAlert.objects.filter(user=user) if NearbyAlert is not None else None

        # --- engagement ---------------------------------------------------
        daily_counter: Counter = Counter()
        for qs in (views_w, precon_w, searches_w, assist_w, ai_w):
            for row in qs.annotate(day=TruncDate("created_at")).values("day").annotate(n=Count("id")):
                if row["day"]:
                    daily_counter[row["day"].isoformat()] += row["n"]
        daily = []
        for offset in range(days - 1, -1, -1):
            day = (now - timedelta(days=offset)).date().isoformat()
            daily.append({"date": day, "count": daily_counter.get(day, 0)})

        first_seen_candidates = [
            qs.order_by("created_at").values_list("created_at", flat=True).first()
            for qs in (views, precon, searches, assist)
        ]
        last_seen_candidates = [
            qs.aggregate(m=Max("created_at"))["m"] for qs in (views, precon, searches, assist, favorites, inquiries)
        ]
        first_seen = min((v for v in first_seen_candidates if v), default=None)
        last_seen = max((v for v in last_seen_candidates if v), default=None)

        sessions = set()
        for qs in (views_w, precon_w, searches_w):
            sessions.update(v for v in qs.exclude(session_key="").values_list("session_key", flat=True).distinct())

        stats = {
            "window_days": days,
            "listing_views": views_w.count(),
            "unique_listings": views_w.values("listing_key").distinct().count(),
            "precon_views": precon_w.filter(event=PreconActivityEvent.EVENT_VIEW).count(),
            "precon_clicks": precon_w.exclude(event=PreconActivityEvent.EVENT_VIEW).count(),
            "searches": searches_w.count() + ai_w.count(),
            "ai_questions": assist_w.count(),
            "inquiries": inquiries.count(),
            "favorites": favorites.count(),
            "saved_searches": saved.count(),
            "alerts": alerts.count() if alerts is not None else 0,
            "submissions": submissions.count(),
            "active_days": sum(1 for row in daily if row["count"]),
            "sessions": len(sessions),
            "first_seen_at": _iso(first_seen),
            "last_seen_at": _iso(last_seen),
        }

        # --- most viewed listings + interests -------------------------------
        top_rows = list(
            views_w.values("listing_key")
            .annotate(views=Count("id"), last=Max("created_at"))
            .order_by("-views", "-last")[:10]
        )
        all_keys = list(views_w.values_list("listing_key", flat=True).distinct()[:400])
        props = _props_by_key(all_keys + [f.property_key for f in favorites[:50]])

        top_listings = []
        for row in top_rows:
            snap = _property_snapshot(props.get(row["listing_key"]), row["listing_key"])
            top_listings.append({**snap, "views": row["views"], "last_viewed_at": _iso(row["last"])})

        cities: Counter = Counter()
        types: Counter = Counter()
        beds: Counter = Counter()
        prices: list[float] = []
        for key in all_keys:
            snap = _property_snapshot(props.get(key), key)
            if snap["city"]:
                cities[snap["city"]] += 1
            if snap["property_type"]:
                types[snap["property_type"]] += 1
            if snap["beds"] is not None:
                beds[str(snap["beds"])] += 1
            if snap["price"]:
                prices.append(snap["price"])
        for row in searches_w.exclude(city="").values("city").annotate(n=Count("id")):
            cities[row["city"]] += row["n"]

        interests = {
            "cities": [{"label": k, "count": v} for k, v in cities.most_common(6)],
            "property_types": [{"label": k, "count": v} for k, v in types.most_common(5)],
            "beds": [{"label": k, "count": v} for k, v in sorted(beds.items(), key=lambda kv: kv[0])],
            "price": (
                {
                    "min": min(prices),
                    "median": median(prices),
                    "max": max(prices),
                    "sample": len(prices),
                }
                if prices
                else None
            ),
            "top_queries": [
                {"label": row["query"], "count": row["n"]}
                for row in searches_w.exclude(query="").values("query").annotate(n=Count("id")).order_by("-n")[:6]
            ],
        }

        # --- devices / locations -------------------------------------------
        device_rows: dict[str, dict] = {}
        ip_rows: dict[str, dict] = {}
        for qs in (views, precon):
            for row in (
                qs.exclude(user_agent="")
                .values("user_agent")
                .annotate(n=Count("id"), last=Max("created_at"))
                .order_by("-last")[:20]
            ):
                described = describe_user_agent(row["user_agent"])
                key = f"{described['device']}|{described['os']}|{described['browser']}"
                bucket = device_rows.setdefault(key, {**described, "events": 0, "last_seen_at": None})
                bucket["events"] += row["n"]
                if not bucket["last_seen_at"] or row["last"].isoformat() > bucket["last_seen_at"]:
                    bucket["last_seen_at"] = row["last"].isoformat()
            for row in (
                qs.exclude(ip_address__isnull=True)
                .values("ip_address")
                .annotate(n=Count("id"), last=Max("created_at"))
                .order_by("-last")[:10]
            ):
                bucket = ip_rows.setdefault(row["ip_address"], {"ip": row["ip_address"], "events": 0, "last_seen_at": None})
                bucket["events"] += row["n"]
                if not bucket["last_seen_at"] or row["last"].isoformat() > bucket["last_seen_at"]:
                    bucket["last_seen_at"] = row["last"].isoformat()
        devices = sorted(device_rows.values(), key=lambda d: d["last_seen_at"] or "", reverse=True)[:8]
        ips = sorted(ip_rows.values(), key=lambda d: d["last_seen_at"] or "", reverse=True)[:8]

        # --- saved things and leads ----------------------------------------
        favorite_rows = []
        for fav in favorites.order_by("-created_at")[:50]:
            snap = _property_snapshot(props.get(fav.property_key), fav.property_key)
            stored = fav.property_snapshot_json if isinstance(fav.property_snapshot_json, dict) else {}
            if snap["address"] in (fav.property_key, "Unknown listing") and stored:
                snap["address"] = str(stored.get("address") or stored.get("title") or snap["address"])
            favorite_rows.append({**snap, "saved_at": _iso(fav.created_at)})

        saved_rows = [
            {
                "id": row.id,
                "name": row.name,
                "summary": _filter_label(row.filters_json),
                "filters": row.filters_json if isinstance(row.filters_json, dict) else {},
                "alert_cadence": row.alert_cadence,
                "alert_label": row.get_alert_cadence_display(),
                "last_result_count": row.last_result_count,
                "last_alert_sent_at": _iso(row.last_alert_sent_at),
                "created_at": _iso(row.created_at),
            }
            for row in saved.order_by("-updated_at")[:30]
        ]

        alert_rows = (
            [
                {
                    "id": row.id,
                    "label": row.label,
                    "radius_km": float(row.radius_km),
                    "is_active": row.is_active,
                    "created_at": _iso(row.created_at),
                    "last_notified_at": _iso(row.last_notified_at),
                }
                for row in alerts.order_by("-created_at")[:20]
            ]
            if alerts is not None
            else []
        )

        inquiry_props = _props_by_key([row.listing_key for row in inquiries[:30] if row.listing_key])
        inquiry_rows = []
        for row in inquiries.select_related("project").order_by("-created_at")[:30]:
            snap = _property_snapshot(inquiry_props.get(row.listing_key), row.listing_key) if row.listing_key else None
            project = getattr(row, "project", None) if row.project_id else None
            inquiry_rows.append(
                {
                    "id": row.id,
                    "created_at": _iso(row.created_at),
                    "intent": row.intent,
                    "intent_label": row.get_intent_display(),
                    "message": (row.message or "").strip()[:600],
                    "phone": row.phone or None,
                    "email": row.email,
                    "subject": (
                        snap["address"]
                        if snap
                        else (getattr(project, "title", None) or getattr(project, "address", None) or "General inquiry")
                    ),
                    "href": snap["href"] if snap else None,
                }
            )

        submission_rows = [
            {
                "id": row.id,
                "title": (row.project_name or "").strip() or row.address_line_1,
                "purpose": row.purpose,
                "purpose_label": row.get_purpose_display(),
                "status": row.status,
                "status_label": row.get_status_display(),
                "submitted_at": _iso(row.submitted_at),
            }
            for row in submissions.order_by("-submitted_at")[:20]
        ]

        newsletter = None
        if NewsletterSubscriber is not None:
            sub = NewsletterSubscriber.objects.filter(Q(user=user) | Q(email__iexact=user.email)).first()
            if sub:
                newsletter = {
                    "subscribed_at": _iso(sub.created_at),
                    "unsubscribed_at": _iso(sub.unsubscribed_at),
                    "source": sub.source,
                }

        return Response(
            {
                "account": _account(user),
                "stats": stats,
                "daily": daily,
                "interests": interests,
                "devices": devices,
                "ips": ips,
                "top_listings": top_listings,
                "favorites": favorite_rows,
                "saved_searches": saved_rows,
                "alerts": alert_rows,
                "inquiries": inquiry_rows,
                "submissions": submission_rows,
                "newsletter": newsletter,
            }
        )


# --------------------------------------------------------------------------
# Timeline
# --------------------------------------------------------------------------


def build_user_timeline(user, *, before: datetime | None, limit: int, kinds: set[str] | None, skip: int = 0):
    """Merge every event source for ``user``, newest first, ``limit`` rows.

    The cursor is (``before``, ``skip``): rows at or before ``before``, minus the
    ``skip`` rows exactly AT ``before`` that the previous page already showed.
    Timestamps tie (coarse clocks, several writes per request), so a plain
    "older than" cursor would silently drop the tied rows. Every source and the
    merge sort by (time, kind, id) descending, so tied rows keep one order.
    """
    want = (lambda kind: kind in kinds) if kinds else (lambda kind: True)
    items: list[dict] = []
    take = limit + skip + 1

    def older(qs, field="created_at"):
        if before is not None:
            qs = qs.filter(**{f"{field}__lte": before})
        return qs.order_by(f"-{field}", "-pk")[:take]

    if want("listing_view"):
        rows = list(older(ListingViewEvent.objects.filter(user=user)))
        props = _props_by_key([r.listing_key for r in rows])
        for row in rows:
            snap = _property_snapshot(props.get(row.listing_key), row.listing_key)
            device = describe_user_agent(row.user_agent)
            items.append({
                "at": row.created_at, "_id": row.pk, "kind": "listing_view", "label": snap["address"], "detail": snap["detail"],
                **{k: snap[k] for k in ("listing_key", "mls", "address", "city", "price", "beds", "baths", "href")},
                "device": f"{device['device']} · {device['browser']}" if row.user_agent else None,
            })

    if want("favorite"):
        rows = list(older(UserFavorite.objects.filter(user=user)))
        props = _props_by_key([r.property_key for r in rows])
        for row in rows:
            snap = _property_snapshot(props.get(row.property_key), row.property_key)
            items.append({
                "at": row.created_at, "_id": row.pk, "kind": "favorite", "label": snap["address"], "detail": snap["detail"],
                "href": snap["href"], "price": snap["price"], "city": snap["city"],
            })

    if want("saved_search"):
        for row in older(SavedSearch.objects.filter(user=user)):
            items.append({
                "at": row.created_at, "_id": row.pk, "kind": "saved_search", "label": row.name,
                "detail": " · ".join(filter(None, [_filter_label(row.filters_json), f"Alerts: {row.get_alert_cadence_display()}"])),
            })

    if want("search"):
        for row in older(SearchEvent.objects.filter(user=user)):
            bits = [row.city] if row.city else []
            bits.append(f"{row.result_count} result{'s' if row.result_count != 1 else ''}")
            label = _filter_label(row.filters_json)
            if label:
                bits.append(label)
            items.append({
                "at": row.created_at, "_id": row.pk, "kind": "search", "label": (row.query or "").strip() or "Browse search",
                "detail": " · ".join(bits), "city": row.city or None, "result_count": row.result_count,
            })

    if want("ai_search"):
        for row in older(AISearchLog.objects.filter(user=user)):
            items.append({
                "at": row.created_at, "_id": row.pk, "kind": "ai_search", "label": row.query,
                "detail": _filter_label(row.filters) or "Smart search",
            })

    if want("ai_assist"):
        for row in older(AIAssistLog.objects.filter(user=user)):
            items.append({
                "at": row.created_at, "_id": row.pk, "kind": "ai_assist", "label": row.question,
                "detail": (row.answer or "").strip()[:200] or "Assistant",
                "message": None,
            })

    precon_kinds = {"precon_view", "precon_floor_plans", "precon_pricing", "precon_contact"}
    if precon_kinds & (kinds or precon_kinds):
        for row in older(PreconActivityEvent.objects.filter(user=user).select_related("project__content")):
            kind = f"precon_{row.event}"
            if not want(kind):
                continue
            project = row.project
            content = getattr(project, "content", None)
            title = ((getattr(content, "title", None) or "").strip()
                     or (getattr(project, "address", None) or "").strip() or f"Project {row.project_id}")
            items.append({
                "at": row.created_at, "_id": row.pk, "kind": kind, "label": title,
                "detail": " · ".join(filter(None, [(getattr(project, "address", None) or "").strip(),
                                                   (getattr(project, "developer_name", None) or "").strip()])) or "Pre-construction",
                "href": f"/property/precon-{row.project_id}", "project_id": row.project_id,
            })

    if want("inquiry"):
        rows = list(older(PropertyInquiry.objects.filter(user=user).select_related("project")))
        props = _props_by_key([r.listing_key for r in rows if r.listing_key])
        for row in rows:
            snap = _property_snapshot(props.get(row.listing_key), row.listing_key) if row.listing_key else None
            project = getattr(row, "project", None) if row.project_id else None
            items.append({
                "at": row.created_at, "_id": row.pk, "kind": "inquiry",
                "label": snap["address"] if snap else (getattr(project, "title", None) or "General inquiry"),
                "detail": " · ".join(filter(None, [f"Intent: {row.get_intent_display()}", snap["detail"] if snap else None, row.phone])),
                "href": snap["href"] if snap else None, "intent": row.intent,
                "message": (row.message or "").strip()[:400] or None,
            })

    if want("submission"):
        qs = ListingSubmission.objects.filter(submitted_by=user, submitted_at__isnull=False)
        for row in older(qs, "submitted_at"):
            items.append({
                "at": row.submitted_at, "_id": row.pk, "kind": "submission",
                "label": (row.project_name or "").strip() or row.address_line_1,
                "detail": f"{row.get_purpose_display()} · {row.get_status_display()}",
                "href": f"/studio/assignments/{row.id}", "internal": True,
            })

    if want("alert") and NearbyAlert is not None:
        for row in older(NearbyAlert.objects.filter(user=user)):
            items.append({
                "at": row.created_at, "_id": row.pk, "kind": "alert", "label": row.label,
                "detail": f"Neighbour sales within {row.radius_km} km" + ("" if row.is_active else " · turned off"),
            })

    if want("newsletter") and NewsletterSubscriber is not None:
        for row in older(NewsletterSubscriber.objects.filter(Q(user=user) | Q(email__iexact=user.email))):
            items.append({
                "at": row.created_at, "_id": row.pk, "kind": "newsletter", "label": "Subscribed to the newsletter",
                "detail": f"From {row.source}" + (" · unsubscribed" if row.unsubscribed_at else ""),
            })

    if want("signup") and (before is None or user.date_joined <= before):
        items.append({
            "at": user.date_joined, "_id": 0, "kind": "signup", "label": "Created an account",
            "detail": " · ".join(p.capitalize() for p in _providers(user)) or None,
        })

    items.sort(key=lambda item: (item["at"], item["kind"], item["_id"]), reverse=True)
    if before is not None and skip:
        tied = [item for item in items if item["at"] == before]
        shown = {id(item) for item in tied[:skip]}
        items = [item for item in items if id(item) not in shown]
    page = items[:limit]
    has_more = len(items) > limit
    next_cursor = None
    if has_more and page:
        last_at = page[-1]["at"]
        tied_here = sum(1 for item in page if item["at"] == last_at)
        carried = skip if before is not None and last_at == before else 0
        next_cursor = f"{last_at.isoformat()}~{tied_here + carried}"
    for item in page:
        item["at"] = item["at"].isoformat()
        item.pop("_id", None)
    return {"results": page, "next_before": next_cursor}


class StudioUserTimelineAPIView(APIView):
    """GET /api/mls/studio/users/<id>/timeline/?before=ISO&limit=50&kind=views"""

    permission_classes = [ModulePermission]
    access_module = "customers"

    def get(self, request, pk):
        user = User.objects.filter(pk=pk).first()
        if user is None:
            return Response({"error": "User not found."}, status=404)
        params = request.query_params
        # Cursor "<iso>~<n>" from next_before; a bare ISO time also works.
        raw_cursor = (params.get("before") or "").strip()
        stamp, _, raw_skip = raw_cursor.partition("~")
        before = parse_datetime(stamp) if stamp else None
        if before is not None and timezone.is_naive(before):
            before = timezone.make_aware(before)
        try:
            skip = max(0, min(int(raw_skip or 0), 1000)) if before is not None else 0
        except ValueError:
            skip = 0
        try:
            limit = max(10, min(int(params.get("limit") or 50), 100))
        except (TypeError, ValueError):
            limit = 50
        group = (params.get("kind") or "").strip()
        kinds = KIND_GROUPS.get(group) or ({group} if group in TIMELINE_KINDS else None)
        return Response(build_user_timeline(user, before=before, limit=limit, kinds=kinds, skip=skip))
