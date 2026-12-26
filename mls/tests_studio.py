"""Staff Studio (scope #2d). SimpleTestCase: models are faked, no database."""
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from access.catalogue import DEFAULT_ROLES
from mls import views_studio
from mls.models import ListingSubmission
from mls.serializers_studio import StudioPreconWriteSerializer
from mls.services import submission_notifications as notes
from mls.services import submission_transitions as transitions

Status = ListingSubmission.Status


def submission(**overrides):
    values = dict(
        pk=7, status=Status.SUBMITTED, purpose="assignment", project_name="Line 5 Condos",
        address_line_1="1 Main St", city="Vaughan", contact_name="Ana", contact_email="ana@example.com",
        review_note="",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


ROLE_PERMISSIONS = {role["key"]: frozenset(role["permissions"]) for role in DEFAULT_ROLES}


def staff(role="manager", *, perms=None):
    """A fake signed-in account holding ``role`` (None: a customer).

    ``_access_perms`` is the per-request cache access.permissions reads, so
    no StaffProfile (or database) is needed. ``perms`` overrides the role.
    """
    if perms is None:
        perms = ROLE_PERMISSIONS[role] if role else frozenset()
    return SimpleNamespace(
        is_authenticated=True, is_active=True, is_superuser=False, is_staff=bool(perms), pk=1,
        email="staff@example.com", _access_perms=frozenset(perms),
    )


def no_audit():
    """Denials are audited in the database, which these tests don't have."""
    return mock.patch("access.permissions._audit_denial")


@override_settings(FRONTEND_URL="https://estate4u.test")
class DecisionEmailTests(SimpleTestCase):
    def test_approved_assignment_links_to_public_page(self):
        subject, body = notes.build_decision_email(submission(status=Status.APPROVED))
        self.assertIn("live", subject)
        self.assertIn("https://estate4u.test/property/assignment-7", body)

    def test_needs_changes_includes_note_and_account_link(self):
        _, body = notes.build_decision_email(
            submission(status=Status.NEEDS_CHANGES, review_note="Add a floor plan.")
        )
        self.assertIn("Add a floor plan.", body)
        self.assertIn("/watched?tab=listings", body)

    def test_owner_actions_send_nothing(self):
        for state in (Status.DRAFT, Status.SUBMITTED):
            self.assertIsNone(notes.build_decision_email(submission(status=state)))

    def test_staff_deactivation_tells_the_owner(self):
        # Withdrawn is only reached through this email path when staff act on
        # an owner's withdrawal request; owners withdrawing a draft get no email.
        subject, body = notes.build_decision_email(submission(status=Status.WITHDRAWN))
        self.assertIn("deactivated", subject)
        self.assertIn("/watched?tab=listings", body)

    def test_send_never_raises(self):
        with mock.patch.object(notes, "send_mail", side_effect=RuntimeError("smtp down")):
            self.assertFalse(notes.send_submission_decision_email(submission(status=Status.APPROVED)))


class DecisionViewTests(SimpleTestCase):
    def post(self, current, body, user=None):
        request = APIRequestFactory().post("/x/", body, format="json")
        force_authenticate(request, user=user or staff())
        subject = submission(status=current)
        with mock.patch.object(views_studio, "get_object_or_404", return_value=subject), mock.patch.object(
            views_studio, "_submission_queryset"
        ), no_audit():
            return views_studio.StudioSubmissionDecisionAPIView.as_view()(request, pk=7)

    def test_non_staff_is_refused(self):
        response = self.post(Status.SUBMITTED, {"status": "approved"}, user=staff(role=None))
        self.assertEqual(response.status_code, 403)

    def test_disallowed_transition_is_a_conflict(self):
        response = self.post(Status.REJECTED, {"status": "approved"})
        self.assertEqual(response.status_code, 409)

    def test_needs_changes_cannot_be_approved_until_resubmitted(self):
        self.assertEqual(self.post(Status.NEEDS_CHANGES, {"status": "approved"}).status_code, 409)
        self.assertNotIn(Status.APPROVED, transitions.ALLOWED_DECISIONS[Status.NEEDS_CHANGES])

    def test_reject_requires_a_note(self):
        response = self.post(Status.SUBMITTED, {"status": "rejected", "review_note": "  "})
        self.assertEqual(response.status_code, 400)
        self.assertIn("review_note", response.data)

    def test_approve_saves_stamps_and_emails(self):
        request = APIRequestFactory().post("/x/", {"status": "approved"}, format="json")
        user = staff()
        force_authenticate(request, user=user)
        subject = submission()
        subject.save = mock.Mock()
        with mock.patch.object(views_studio, "get_object_or_404", return_value=subject), mock.patch.object(
            views_studio, "_submission_queryset"
        ), mock.patch.object(views_studio, "StudioSubmissionDetailSerializer") as serializer, mock.patch.object(
            transitions, "send_submission_decision_email", return_value=True
        ) as send, mock.patch.object(transitions, "ensure_assignment_coordinates"):
            serializer.return_value.data = {}
            response = views_studio.StudioSubmissionDecisionAPIView.as_view()(request, pk=7)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(subject.status, Status.APPROVED)
        self.assertIs(subject.reviewed_by, user)
        self.assertIsNotNone(subject.reviewed_at)
        self.assertNotIn("precon_property", subject.save.call_args.kwargs["update_fields"])
        send.assert_called_once_with(subject)
        self.assertTrue(response.data["emailed"])


class DecisionPermissionTests(SimpleTestCase):
    """Approving publishes, unpublishing needs unpublish, archive and restore need archive."""

    EDIT = {"submissions.view", "submissions.edit"}

    def decide(self, current, decision, perms):
        request = APIRequestFactory().post("/x/", {"status": decision, "review_note": "Because."}, format="json")
        force_authenticate(request, user=staff(perms=perms))
        subject = submission(status=current, withdrawal_requested_at=None)
        subject.save = mock.Mock()
        with mock.patch.object(views_studio, "get_object_or_404", return_value=subject), mock.patch.object(
            views_studio, "_submission_queryset"
        ), mock.patch.object(views_studio, "StudioSubmissionDetailSerializer") as serializer, mock.patch.object(
            transitions, "send_submission_decision_email", return_value=False
        ), mock.patch.object(transitions, "send_owner_withdrawal_email", return_value=False), mock.patch.object(
            transitions, "ensure_assignment_coordinates"
        ), no_audit():
            serializer.return_value.data = {}
            response = views_studio.StudioSubmissionDecisionAPIView.as_view()(request, pk=7)
        return response, subject

    def assertRefused(self, current, decision, perms):
        response, subject = self.decide(current, decision, perms)
        self.assertEqual(response.status_code, 403, (current, decision))
        subject.save.assert_not_called()

    def assertDecided(self, current, decision, perms):
        response, subject = self.decide(current, decision, perms)
        self.assertEqual(response.status_code, 200, (current, decision, getattr(response, "data", None)))
        self.assertEqual(subject.status, decision)

    def test_listing_data_role_approves(self):
        self.assertDecided(Status.SUBMITTED, Status.APPROVED, ROLE_PERMISSIONS["listing_data"])

    def test_view_only_roles_cannot_decide(self):
        for role in ("analyst", "marketing", "support"):
            self.assertRefused(Status.SUBMITTED, Status.UNDER_REVIEW, ROLE_PERMISSIONS[role])

    def test_edit_covers_review_moves_but_not_publishing(self):
        self.assertDecided(Status.SUBMITTED, Status.UNDER_REVIEW, self.EDIT)
        self.assertDecided(Status.SUBMITTED, Status.NEEDS_CHANGES, self.EDIT)
        self.assertRefused(Status.SUBMITTED, Status.APPROVED, self.EDIT)
        self.assertDecided(Status.SUBMITTED, Status.APPROVED, self.EDIT | {"submissions.publish"})

    def test_taking_an_approved_listing_down_needs_unpublish(self):
        self.assertRefused(Status.APPROVED, Status.NEEDS_CHANGES, self.EDIT)
        self.assertRefused(Status.APPROVED, Status.REJECTED, self.EDIT)
        self.assertDecided(Status.APPROVED, Status.REJECTED, self.EDIT | {"submissions.unpublish"})
        # Deactivating on the owner's request is an unpublish whatever the status.
        self.assertRefused(Status.SUBMITTED, Status.WITHDRAWN, self.EDIT | {"submissions.publish"})

    def test_archive_and_restore_need_archive(self):
        self.assertRefused(Status.APPROVED, Status.ARCHIVED, self.EDIT | {"submissions.unpublish"})
        self.assertDecided(Status.APPROVED, Status.ARCHIVED, self.EDIT | {"submissions.archive"})
        self.assertRefused(Status.ARCHIVED, Status.UNDER_REVIEW, self.EDIT)
        self.assertDecided(Status.ARCHIVED, Status.UNDER_REVIEW, self.EDIT | {"submissions.archive"})
        # Straight back live: archive and publish.
        self.assertRefused(Status.ARCHIVED, Status.APPROVED, self.EDIT | {"submissions.archive"})
        self.assertDecided(
            Status.ARCHIVED, Status.APPROVED, self.EDIT | {"submissions.archive", "submissions.publish"}
        )


class PreconPermissionTests(SimpleTestCase):
    """precon.* on the Studio project endpoints; status changes need their own action."""

    EDIT = {"precon.view", "precon.edit"}

    def patch(self, current, body, perms):
        request = APIRequestFactory().patch("/x/", body, format="json")
        force_authenticate(request, user=staff(perms=perms))
        instance = SimpleNamespace(content=SimpleNamespace(status=current))
        with mock.patch.object(views_studio, "get_object_or_404", return_value=instance), mock.patch.object(
            views_studio, "_precon_queryset"
        ), mock.patch.object(views_studio, "save_precon", return_value=instance) as save, mock.patch.object(
            views_studio, "ensure_precon_coordinates"
        ), mock.patch.object(views_studio, "StudioPreconDetailSerializer") as serializer, no_audit():
            serializer.return_value.data = {}
            response = views_studio.StudioPreconDetailAPIView.as_view()(request, pk=3)
        return response.status_code, save.called

    def test_plain_edits_need_edit_only(self):
        self.assertEqual(self.patch("publish", {"title": "New name"}, self.EDIT), (200, True))
        self.assertEqual(self.patch("draft", {"status": "draft"}, self.EDIT), (200, True))

    def test_going_live_needs_publish(self):
        self.assertEqual(self.patch("draft", {"status": "publish"}, self.EDIT), (403, False))
        self.assertEqual(self.patch("draft", {"status": "publish"}, self.EDIT | {"precon.publish"}), (200, True))

    def test_leaving_publish_needs_unpublish(self):
        for target in ("draft", "private"):
            self.assertEqual(self.patch("publish", {"status": target}, self.EDIT), (403, False))
            self.assertEqual(self.patch("publish", {"status": target}, self.EDIT | {"precon.unpublish"}), (200, True))

    def test_archive_and_restore_need_archive(self):
        self.assertEqual(self.patch("publish", {"status": "archived"}, self.EDIT | {"precon.unpublish"}), (403, False))
        self.assertEqual(self.patch("publish", {"status": "archived"}, self.EDIT | {"precon.archive"}), (200, True))
        self.assertEqual(self.patch("archived", {"status": "draft"}, self.EDIT), (403, False))
        self.assertEqual(self.patch("archived", {"status": "publish"}, self.EDIT | {"precon.publish"}), (403, False))
        self.assertEqual(
            self.patch("archived", {"status": "publish"}, self.EDIT | {"precon.publish", "precon.archive"}), (200, True)
        )

    def test_marketing_and_analyst_cannot_write_projects(self):
        for role in ("marketing", "analyst"):
            self.assertEqual(self.patch("draft", {"title": "X"}, ROLE_PERMISSIONS[role]), (403, False))

    def test_create_checks_add_and_the_starting_status(self):
        def create(body, perms):
            request = APIRequestFactory().post("/x/", body, format="json")
            force_authenticate(request, user=staff(perms=perms))
            with mock.patch.object(views_studio, "save_precon") as save, no_audit():
                response = views_studio.StudioPreconListCreateAPIView.as_view()(request)
            return response.status_code, save.called

        self.assertEqual(create({"title": "New"}, ROLE_PERMISSIONS["marketing"]), (403, False))
        self.assertEqual(create({"title": "New"}, {"precon.edit"}), (403, False))
        self.assertEqual(create({"title": "New", "status": "publish"}, {"precon.add"}), (403, False))
        self.assertEqual(create({"title": "New", "status": "archived"}, {"precon.add"}), (403, False))

    def test_asset_upload_needs_add_or_edit(self):
        def upload(perms):
            request = APIRequestFactory().post("/x/", {}, format="multipart")
            force_authenticate(request, user=staff(perms=perms))
            with no_audit():
                return views_studio.StudioPreconAssetUploadAPIView.as_view()(request).status_code

        self.assertEqual(upload(ROLE_PERMISSIONS["marketing"]), 403)
        self.assertEqual(upload({"precon.view"}), 403)
        # Past the permission check: no file sent.
        self.assertEqual(upload({"precon.edit"}), 400)
        self.assertEqual(upload({"precon.add"}), 400)


class TransitionTableTests(SimpleTestCase):
    def test_owner_states_have_no_reviewer_moves(self):
        self.assertNotIn(Status.DRAFT, views_studio.ALLOWED_DECISIONS)
        self.assertNotIn(Status.WITHDRAWN, views_studio.ALLOWED_DECISIONS)

    def test_queue_never_lists_drafts(self):
        for statuses in views_studio.QUEUE_FILTERS.values():
            self.assertNotIn(Status.DRAFT, statuses)


class PreconWriteSerializerTests(SimpleTestCase):
    def test_meta_keys_must_be_snake_case(self):
        serializer = StudioPreconWriteSerializer(data={"meta": {"Bad Key": "x"}}, partial=True)
        self.assertFalse(serializer.is_valid())
        self.assertIn("meta", serializer.errors)

    def test_meta_accepts_null_to_delete(self):
        serializer = StudioPreconWriteSerializer(
            data={"meta": {"occupancy_year": "2028", "price_display": None}}, partial=True
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertIsNone(serializer.validated_data["meta"]["price_display"])

    def test_create_requires_title(self):
        self.assertFalse(StudioPreconWriteSerializer(data={}).is_valid())

    def test_attachment_urls_allow_cloudinary_length(self):
        long_url = "https://res.cloudinary.com/" + "a" * 180 + ".jpg"
        serializer = StudioPreconWriteSerializer(data={"attachments": [{"url": long_url}]}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_attachment_urls_reject_extreme_length(self):
        long_url = "https://res.cloudinary.com/" + "a" * 2100 + ".jpg"
        serializer = StudioPreconWriteSerializer(data={"attachments": [{"url": long_url}]}, partial=True)
        self.assertFalse(serializer.is_valid())


class StudioWpIdTests(SimpleTestCase):
    def test_studio_ids_start_above_the_floor(self):
        with mock.patch.object(views_studio.Content.objects, "aggregate", return_value={"top": 55_000}):
            self.assertEqual(views_studio._next_wp_id(), views_studio.STUDIO_WP_ID_FLOOR + 1)
        with mock.patch.object(views_studio.Content.objects, "aggregate", return_value={"top": 10_000_005}):
            self.assertEqual(views_studio._next_wp_id(), 10_000_006)


class SavePreconCreateTests(SimpleTestCase):
    def test_create_reuses_row_inserted_by_content_signal(self):
        """Content post_save already creates PreComProperty — create must not insert twice."""
        content = mock.Mock()
        content.status = "draft"
        content.published_at = None
        content.pk = 42
        content.attachments = mock.Mock()
        content.attachments.all.return_value = []
        content.attachments.all().delete = mock.Mock()

        precon = mock.Mock()
        precon.is_featured = False
        precon.content = content
        precon.pk = 7

        content_ctor = mock.Mock(return_value=content)
        get_or_create = mock.Mock(return_value=(precon, True))

        with mock.patch.object(views_studio, "_next_wp_id", return_value=10_000_001), mock.patch.object(
            views_studio, "Content", content_ctor
        ), mock.patch.object(
            views_studio.PreComProperty.objects, "get_or_create", get_or_create
        ), mock.patch.object(views_studio.Attachment.objects, "bulk_create"):
            result = views_studio.save_precon(None, {"title": "Test name", "developer_name": "Acme"})

        content.save.assert_called_once()
        get_or_create.assert_called_once_with(content=content)
        precon.save.assert_called_once()
        self.assertIs(result, precon)
        self.assertEqual(precon.developer_name, "Acme")


class SubmissionDeleteTests(SimpleTestCase):
    """DELETE /studio/submissions/<id>/: staff permanently removes a submission."""

    def delete(self, user=None, subject=None):
        request = APIRequestFactory().delete("/x/")
        force_authenticate(request, user=user or staff())
        subject = subject or submission()
        subject.media = mock.Mock()
        subject.media.all.return_value = []
        subject.delete = mock.Mock()
        with mock.patch.object(views_studio, "get_object_or_404", return_value=subject), mock.patch.object(
            views_studio, "_submission_queryset"
        ), no_audit():
            response = views_studio.StudioSubmissionDetailAPIView.as_view()(request, pk=7)
        return response, subject

    def test_non_staff_is_refused(self):
        response, subject = self.delete(user=staff(role=None))
        self.assertEqual(response.status_code, 403)
        subject.delete.assert_not_called()

    def test_staff_deletes_the_submission(self):
        response, subject = self.delete()
        self.assertEqual(response.status_code, 204)
        subject.delete.assert_called_once_with()


class SubmissionEditTests(SimpleTestCase):
    """PATCH /studio/submissions/<id>/: staff corrections to submitted details."""

    def patch(self, body, user=None, subject=None):
        request = APIRequestFactory().patch("/x/", body, format="json")
        force_authenticate(request, user=user or staff())
        subject = subject or submission()
        subject.save = mock.Mock()
        with mock.patch.object(views_studio, "get_object_or_404", return_value=subject), mock.patch.object(
            views_studio, "_submission_queryset"
        ), mock.patch.object(views_studio, "StudioSubmissionDetailSerializer") as serializer, no_audit():
            serializer.return_value.data = {}
            response = views_studio.StudioSubmissionDetailAPIView.as_view()(request, pk=7)
        return response, subject

    def test_non_staff_is_refused(self):
        response, subject = self.patch({"city": "Toronto"}, user=staff(role=None))
        self.assertEqual(response.status_code, 403)
        subject.save.assert_not_called()

    def test_saves_only_the_sent_fields(self):
        response, subject = self.patch({"city": "Toronto", "asking_price": "899000.00", "parking": "1 owned"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(subject.city, "Toronto")
        self.assertEqual(str(subject.asking_price), "899000.00")
        self.assertEqual(
            sorted(subject.save.call_args.kwargs["update_fields"]),
            sorted(["city", "asking_price", "parking", "updated_at"]),
        )

    def test_status_and_consents_are_not_editable(self):
        response, subject = self.patch({"status": "approved", "publication_consent": True, "city": "Brampton"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(subject.status, Status.SUBMITTED)
        self.assertNotIn("status", subject.save.call_args.kwargs["update_fields"])
        self.assertNotIn("publication_consent", subject.save.call_args.kwargs["update_fields"])

    def test_rejects_blank_required_field(self):
        response, subject = self.patch({"address_line_1": "  "})
        self.assertEqual(response.status_code, 400)
        self.assertIn("address_line_1", response.data)
        subject.save.assert_not_called()

    def test_rejects_negative_amounts(self):
        response, subject = self.patch({"deposit_paid": "-5", "assignment_fee": "-1"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("deposit_paid", response.data)
        self.assertIn("assignment_fee", response.data)
        subject.save.assert_not_called()

    def test_edits_garage_lot_size_and_signing_amount(self):
        response, subject = self.patch({"garage": "2-car attached", "lot_size": "40 x 110 ft", "signing_amount": "5000"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(subject.garage, "2-car attached")
        self.assertEqual(subject.lot_size, "40 x 110 ft")
        self.assertEqual(str(subject.signing_amount), "5000.00")

    def test_rejects_negative_signing_amount(self):
        response, subject = self.patch({"signing_amount": "-1"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("signing_amount", response.data)
        subject.save.assert_not_called()

    def test_public_serializer_shows_new_fields(self):
        from mls.serializers import ListingSubmissionSerializer, PublicListingSubmissionSerializer

        for fields in (PublicListingSubmissionSerializer.Meta.fields, ListingSubmissionSerializer.Meta.fields):
            for name in ("garage", "lot_size", "signing_amount"):
                self.assertIn(name, fields)
        self.assertNotIn("original_purchase_price", PublicListingSubmissionSerializer.Meta.fields)

    def test_condo_apartment_needs_floor_and_locker(self):
        response, subject = self.patch({"property_type": "Condo Apartment"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("floors", response.data)
        self.assertIn("locker", response.data)
        subject.save.assert_not_called()

    def test_switch_to_condo_clears_house_details(self):
        house = submission(property_type="Detached", storeys=2, garage="2-car", lot_size="40 x 110", floors="", locker="")
        response, subject = self.patch(
            {"property_type": "Condo Apartment", "floors": "12", "locker": "1 owned"}, subject=house
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual((subject.storeys, subject.garage, subject.lot_size), (None, "", ""))
        self.assertEqual((subject.floors, subject.locker), ("12", "1 owned"))

    def test_switch_to_house_clears_condo_details(self):
        condo = submission(property_type="Condo Apartment", floors="12", locker="1 owned", storeys=None, garage="")
        response, subject = self.patch({"property_type": "Townhouse", "storeys": 3}, subject=condo)
        self.assertEqual(response.status_code, 200)
        self.assertEqual((subject.floors, subject.locker, subject.storeys), ("", "", 3))

    def test_unrelated_edit_of_old_condo_is_not_blocked(self):
        old = submission(property_type="Condo Apartment", floors="", locker="")
        response, _ = self.patch({"city": "Toronto"}, subject=old)
        self.assertEqual(response.status_code, 200)

    def test_empty_body_saves_nothing(self):
        response, subject = self.patch({})
        self.assertEqual(response.status_code, 200)
        subject.save.assert_not_called()
