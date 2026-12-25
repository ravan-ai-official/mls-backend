from django.urls import path

from . import views

urlpatterns = [
    path("me/", views.MeView.as_view(), name="access-me"),
    path("me/logins/", views.MyLoginsView.as_view(), name="access-me-logins"),
    path("catalogue/", views.CatalogueView.as_view(), name="access-catalogue"),
    path("roles/", views.RoleListView.as_view(), name="access-roles"),
    path("roles/<slug:key>/", views.RoleDetailView.as_view(), name="access-role-detail"),
    path("staff/", views.StaffListView.as_view(), name="access-staff"),
    path("staff/<int:user_id>/", views.StaffDetailView.as_view(), name="access-staff-detail"),
    path("staff/<int:user_id>/logins/", views.StaffLoginsView.as_view(), name="access-staff-logins"),
    path(
        "accounts/<int:user_id>/suspend/",
        views.AccountActionView.as_view(action_name="suspend"),
        name="access-account-suspend",
    ),
    path(
        "accounts/<int:user_id>/reinstate/",
        views.AccountActionView.as_view(action_name="reinstate"),
        name="access-account-reinstate",
    ),
    path(
        "accounts/<int:user_id>/revoke-sessions/",
        views.AccountActionView.as_view(action_name="revoke-sessions"),
        name="access-account-revoke-sessions",
    ),
    path(
        "accounts/<int:user_id>/reset-mfa/",
        views.ResetMfaView.as_view(),
        name="access-account-reset-mfa",
    ),
    # Two-step verification and re-authentication (Phase 2)
    path("mfa/enroll/start/", views.MfaEnrollStartView.as_view(), name="access-mfa-enroll-start"),
    path("mfa/enroll/confirm/", views.MfaEnrollConfirmView.as_view(), name="access-mfa-enroll-confirm"),
    path("mfa/verify/", views.MfaVerifyView.as_view(), name="access-mfa-verify"),
    path("mfa/status/", views.MfaStatusView.as_view(), name="access-mfa-status"),
    path("mfa/backup-codes/", views.BackupCodesView.as_view(), name="access-mfa-backup-codes"),
    path("reauth/", views.ReauthView.as_view(), name="access-reauth"),
    path("audit/", views.AuditListView.as_view(), name="access-audit"),
    path("audit/verify/", views.AuditVerifyView.as_view(), name="access-audit-verify"),
    path("audit/export.csv", views.AuditExportView.as_view(), name="access-audit-export"),
    # The same, for the Studio proxy (its path segments can't hold a dot).
    path("audit/export/", views.AuditExportView.as_view(), name="access-audit-export-slash"),
    path("overview/", views.OverviewView.as_view(), name="access-overview"),
]
