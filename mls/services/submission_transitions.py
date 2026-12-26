"""Status changes for listing submissions, shared by the Studio and Django admin.

Every reviewer move goes through ``apply_decision`` so the same rules apply
wherever it starts: which moves are allowed from each status, the note a
seller must be given, what is stamped, the geocoding of a newly live
assignment, and the emails. The caller checks permissions first
(``decision_permissions`` lists the codes a move needs).

The owner's own moves live here too: ``archive_for_withdrawal`` (a withdrawal
request takes the listing off the site at once) and
``restore_from_withdrawal`` (the owner cancels, or staff restore it).

``reviewed_at`` doubles as the public "published" date (cards, newest-first
sorting, saved-search alerts), so archiving and restoring never move it;
``status_changed_at`` records the latest status change instead.
"""
from __future__ import annotations

import logging

from django.utils import timezone

from mls.models import ListingSubmission
from mls.services.assignment_geocode import ensure_assignment_coordinates
from mls.services.submission_notifications import send_owner_withdrawal_email, send_submission_decision_email

logger = logging.getLogger(__name__)

Status = ListingSubmission.Status

# Which decisions a reviewer may make from each status. Archived is handled
# in ``allowed_decisions`` (where it goes back to depends on why it was archived).
ALLOWED_DECISIONS = {
    Status.SUBMITTED: {Status.UNDER_REVIEW, Status.NEEDS_CHANGES, Status.APPROVED, Status.REJECTED},
    Status.UNDER_REVIEW: {Status.NEEDS_CHANGES, Status.APPROVED, Status.REJECTED},
    # Waiting on the seller: it can't be approved until they resubmit.
    Status.NEEDS_CHANGES: {Status.REJECTED},
    # Unpublishing an approved listing, or sending it back for edits.
    Status.APPROVED: {Status.NEEDS_CHANGES, Status.REJECTED},
    Status.REJECTED: {Status.UNDER_REVIEW},
    # Restore a listing staff archived: straight back live, or back into review.
    Status.ARCHIVED: {Status.APPROVED, Status.UNDER_REVIEW},
}
NOTE_REQUIRED = {Status.NEEDS_CHANGES, Status.REJECTED}
# Statuses the owner can withdraw from: the listing is archived at once.
OWNER_ARCHIVABLE = {Status.SUBMITTED, Status.UNDER_REVIEW, Status.NEEDS_CHANGES, Status.APPROVED}

_UNSET = object()


class TransitionError(Exception):
    """A move the rules don't allow. ``status_code`` is the HTTP status to answer with."""

    def __init__(self, message: str, *, status_code: int = 409, field: str | None = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.field = field

    def as_response_data(self) -> dict:
        return {self.field: [self.message]} if self.field else {"detail": self.message}


def archived_for_withdrawal(submission) -> bool:
    """Archived because the owner asked to withdraw it, and staff haven't settled it yet."""
    return (
        submission.status == Status.ARCHIVED
        and bool(getattr(submission, "archived_for_withdrawal", False))
        and getattr(submission, "withdrawal_requested_at", None) is not None
    )


def legacy_withdrawal_pending(submission) -> bool:
    """A request made before withdrawals archived at once: the listing is still up."""
    return getattr(submission, "withdrawal_requested_at", None) is not None and submission.status not in (
        Status.WITHDRAWN,
        Status.ARCHIVED,
    )


def withdrawal_pending(submission) -> bool:
    """The owner asked to withdraw and staff haven't confirmed, restored or dismissed it."""
    return archived_for_withdrawal(submission) or legacy_withdrawal_pending(submission)


def pending_withdrawals(queryset):
    """Rows in the Studio's Withdrawals queue (``withdrawal_pending`` as a filter)."""
    from django.db.models import Q

    return queryset.filter(withdrawal_requested_at__isnull=False).filter(
        ~Q(status__in=[Status.WITHDRAWN, Status.ARCHIVED])
        | Q(status=Status.ARCHIVED, archived_for_withdrawal=True)
    )


def restore_target(submission) -> str:
    """Where a withdrawal-archived listing goes back to: the status it had."""
    previous = getattr(submission, "status_before_archive", "") or ""
    return previous if previous in OWNER_ARCHIVABLE else Status.UNDER_REVIEW


def allowed_decisions(submission) -> list[str]:
    """Review decisions from the submission's current status.

    Staff can archive any listing (it leaves the public site, the record
    stays). A withdrawal-archived listing is either withdrawn for good or
    restored to the status it had.
    """
    if archived_for_withdrawal(submission):
        return sorted({Status.WITHDRAWN, restore_target(submission)})
    allowed = set(ALLOWED_DECISIONS.get(submission.status, ()))
    if submission.status not in (Status.ARCHIVED, Status.DRAFT):
        allowed.add(Status.ARCHIVED)
    if legacy_withdrawal_pending(submission):
        allowed.add(Status.WITHDRAWN)
        # The owner asked to take it down: deactivate or dismiss the request
        # before anyone can publish it.
        allowed.discard(Status.APPROVED)
    return sorted(allowed)


def decision_permissions(current: str, decision: str) -> list[str]:
    """Studio permission codes needed to move a submission from ``current`` to ``decision``.

    Every move needs submissions.edit. Approving publishes (submissions.publish).
    Withdrawing, or moving an approved listing anywhere but the archive,
    unpublishes (submissions.unpublish). Archiving, and restoring from the
    archive, needs submissions.archive.
    """
    codes = ["submissions.edit"]
    if Status.ARCHIVED in (decision, current):
        codes.append("submissions.archive")
    if decision == Status.APPROVED:
        codes.append("submissions.publish")
    elif decision == Status.WITHDRAWN or (current == Status.APPROVED and decision != Status.ARCHIVED):
        codes.append("submissions.unpublish")
    return codes


def apply_decision(submission, decision: str, *, actor, note: str = "", precon_property=_UNSET, notify: bool = True) -> bool:
    """Move ``submission`` to ``decision`` as reviewer ``actor``; return whether the owner was emailed.

    Raises ``TransitionError`` when the move isn't allowed (nothing is saved).
    Permissions are the caller's job (``decision_permissions``).
    """
    if decision == Status.APPROVED and legacy_withdrawal_pending(submission):
        raise TransitionError("The owner asked to withdraw this listing. Deactivate it or dismiss the request first.")
    if decision not in allowed_decisions(submission):
        raise TransitionError(f"A {Status(submission.status).label.lower()} submission can't be moved to that status.")
    previous = submission.status
    restoring = previous == Status.ARCHIVED
    withdrawal_restore = archived_for_withdrawal(submission) and decision != Status.WITHDRAWN
    note = (note or "").strip()
    # A restore puts back what was there, including the note the seller was given.
    if decision in NOTE_REQUIRED and not note and not withdrawal_restore:
        raise TransitionError(
            "Tell the submitter what to change or why it was declined.", status_code=400, field="review_note"
        )

    legacy_pending = legacy_withdrawal_pending(submission)
    now = timezone.now()
    submission.status = decision
    if note or not (restoring or decision == Status.ARCHIVED):
        submission.review_note = note
    submission.reviewed_by = actor
    submission.status_changed_at = now
    fields = ["status", "review_note", "reviewed_by", "status_changed_at", "updated_at"]
    # reviewed_at is the public "published" date: archiving or restoring keeps it.
    if not (restoring or decision == Status.ARCHIVED) or getattr(submission, "reviewed_at", None) is None:
        submission.reviewed_at = now
        fields.append("reviewed_at")
    if precon_property is not _UNSET:
        submission.precon_property = precon_property
        fields.append("precon_property")
    if decision == Status.ARCHIVED:
        submission.status_before_archive = previous
        submission.archived_for_withdrawal = False
        fields += ["status_before_archive", "archived_for_withdrawal"]
    elif restoring:
        submission.status_before_archive = ""
        submission.archived_for_withdrawal = False
        fields += ["status_before_archive", "archived_for_withdrawal"]
    # Archiving takes the listing off the site, which is what the owner asked
    # for; restoring an archived listing drops a request it already settled.
    settles_request = (decision == Status.ARCHIVED and legacy_pending) or (
        restoring and decision != Status.WITHDRAWN and getattr(submission, "withdrawal_requested_at", None) is not None
    )
    if settles_request:
        submission.withdrawal_requested_at = None
        submission.withdrawal_reason = ""
        fields += ["withdrawal_requested_at", "withdrawal_reason"]
    submission.save(update_fields=fields)
    if decision == Status.APPROVED and submission.purpose == ListingSubmission.Purpose.ASSIGNMENT:
        # Live now: it needs a pin for map search and "View on map".
        ensure_assignment_coordinates(submission)

    # The owner is always told what became of their withdrawal request.
    if decision == Status.ARCHIVED and legacy_pending:
        return send_owner_withdrawal_email(submission, "archived")
    if withdrawal_restore:
        return send_owner_withdrawal_email(submission, "restored")
    if decision == Status.WITHDRAWN:
        return send_submission_decision_email(submission)
    return send_submission_decision_email(submission) if notify else False


def archive_for_withdrawal(submission, reason: str = "") -> None:
    """The owner asked to withdraw: off the public site now, kept for staff to review."""
    now = timezone.now()
    submission.status_before_archive = submission.status
    submission.status = Status.ARCHIVED
    submission.archived_for_withdrawal = True
    submission.status_changed_at = now
    if submission.withdrawal_requested_at is None:
        submission.withdrawal_requested_at = now
    if reason or not submission.withdrawal_reason:
        submission.withdrawal_reason = reason
    submission.save(
        update_fields=[
            "status", "status_before_archive", "archived_for_withdrawal", "status_changed_at",
            "withdrawal_requested_at", "withdrawal_reason", "updated_at",
        ]
    )


def restore_from_withdrawal(submission) -> str:
    """Put a withdrawal-archived listing back as it was (the owner cancelled). Returns the status."""
    submission.status = restore_target(submission)
    submission.status_before_archive = ""
    submission.archived_for_withdrawal = False
    submission.status_changed_at = timezone.now()
    submission.withdrawal_requested_at = None
    submission.withdrawal_reason = ""
    submission.save(
        update_fields=[
            "status", "status_before_archive", "archived_for_withdrawal", "status_changed_at",
            "withdrawal_requested_at", "withdrawal_reason", "updated_at",
        ]
    )
    return submission.status
