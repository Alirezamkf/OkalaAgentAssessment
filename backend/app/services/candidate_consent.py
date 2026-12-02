"""Issue #97: persist a candidate's one-time positive recording consent.

This module answers one question: may this invitation's candidate record an
affirmative recording consent right now, and if so, what exactly did they accept?

It does not re-implement anything it can reuse. The invitation token is resolved
by ``validate_invitation_token`` (Issue #85), which owns the link window, exam
status, cancellation, and attempt-status rules. The identity precondition is read
from ``ExamInvitation.identity_verified_at`` (Issue #96), which the verification
service stamps. This service only adds the consent-specific rules and the write.

PRD rules enforced here
-----------------------
* Section 5.2 (page 4) fixes the order: identity, then consent, then the camera
  and screen checks. Step 4 shows the consent text, and rejecting it stops the
  flow, leaving the attempt ``Not Started``.
* FR-15 (page 7): before recording, the text is shown with an identified
  version, and acceptance is stored with its time *and* that version. Rejection
  stops the start.
* Section 9 (page 12): a rejected consent means the start and the recording stop
  and the attempt stays ``Not Started``.
* Section 11.3 item 4 (page 13): a rejected consent produces no recording.
* FR-16 (page 8): the start stays inactive while consent is not established, so
  consent is a prerequisite of the start, not the trigger for it.
* NFR-08 (page 13): no raw token, digest, or contact value is logged or returned.

What this service deliberately does not do
------------------------------------------
No ``AssessmentAttempt`` is created, modified, or started. No timer is started, no
recording is initialized, and no question or answer is read or exposed. There is
no revocation or update operation: once a consent row exists it is never changed,
because Issue #97 and the PRD both treat the decision as one-time. There is also
no rejection path, because rejection is a frontend-only interaction that never
reaches the backend (Issue #93, section 9).

Transaction ownership
---------------------
The caller owns the transaction, matching ``candidate_identity_lockout`` and
``exam_publication``. This module flushes but never commits or rolls back. The row
lock taken on the invitation is held until the caller ends the transaction, which
is what makes the read-then-insert atomic.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AttemptStatus
from app.models.candidate_consent import CandidateConsent
from app.schemas.candidate_consent import (
    CandidateConsentSubmissionRequest,
    CandidateConsentSubmissionResponse,
    validate_consent_submission,
)
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.services.invitation_validation import (
    InvitationValidationResult,
    validate_invitation_token,
)

# The version of the consent text this backend is serving.
#
# FR-15 (page 7) requires the accepted version to be recorded, and DD-15 (page
# 18) makes the wording itself a Frontend concern. The version therefore has to
# be a single server-controlled identifier: the Frontend renders the text and
# this constant names which text that is. It is deliberately a plain module
# constant rather than a request field, so a client cannot claim to have accepted
# a version it was never shown.
#
# Bump this whenever the displayed wording changes, and add a migration only if
# the column's type or nullability changes; the column stores the identifier, so
# a new version needs no schema change.
CONSENT_TEXT_VERSION = 1

# The UNIQUE constraint that enforces one consent per invitation (Issue #94).
CONSENT_UNIQUE_CONSTRAINT = "uq_candidate_consents_exam_invitation_id"

# Invitation states in which a candidate may record consent.
#
# ELIGIBLE is the only state that permits *creating* a consent row, because
# section 5.2 (page 4) fixes the order: identity (step 3), then consent (step 4),
# then the camera and screen checks (step 5), and only then the start (step 6).
# A consent recorded after the start would be consent obtained after the
# recording it authorizes had already begun, which is the opposite of FR-15's
# informed consent.
#
# IN_PROGRESS is deliberately absent. Section 5.3 (page 4) permits re-entry with
# the same link before the attempt deadline, but re-entry is not authorization to
# create a consent record that was never collected. An in-progress invitation is
# still *readable* so a repeat submission can return the consent already on
# record; it is never *writable*.
#
# Every other outcome (invalid token, not yet active, expired, cancelled,
# terminal attempt) means the invitation cannot be used right now, so consent
# must not be recorded against it.
CONSENT_SUBMITTABLE_OUTCOMES = frozenset({InvitationValidationOutcome.ELIGIBLE})

# Outcomes in which an existing consent row may still be reported back.
#
# IN_PROGRESS belongs here for the re-entry path: the candidate reopens the link,
# the Frontend asks again, and the honest answer is "you already accepted, here
# is when". Nothing is written in that case.
CONSENT_READABLE_OUTCOMES = frozenset(
    {
        InvitationValidationOutcome.ELIGIBLE,
        InvitationValidationOutcome.IN_PROGRESS,
    }
)


class ConsentSubmissionStatus(str, Enum):
    """Why a consent submission did or did not produce a record.

    These are internal status names, not a client contract. NFR-10 (page 13)
    confines English status names to data and reports; the candidate-facing
    wording is Persian and belongs to the Frontend.

    ``ACCEPTED`` and ``ALREADY_ACCEPTED`` both mean a consent row exists; they
    differ only in whether this call created it. ``IDENTITY_NOT_VERIFIED`` is the
    FR-15 ordering rule. ``ATTEMPT_ALREADY_STARTED`` is the section 5.2 ordering
    rule: consent is collected before the start, so a missing consent on an
    invitation whose attempt is already running cannot be created now.
    ``UNUSABLE_INVITATION`` covers every outcome the invitation service rejects,
    without saying which one, so a caller cannot use the difference to probe for a
    candidate or an exam (section 9).
    """

    ACCEPTED = "Accepted"
    ALREADY_ACCEPTED = "Already Accepted"
    IDENTITY_NOT_VERIFIED = "Identity Not Verified"
    ATTEMPT_ALREADY_STARTED = "Attempt Already Started"
    UNUSABLE_INVITATION = "Unusable Invitation"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Normalize a stored timestamp for comparison.

    SQLite drops ``tzinfo`` on round-trip while PostgreSQL preserves it, so a
    naive stored value is read as UTC. That matches how the rest of the codebase
    reads timestamptz columns.
    """

    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class ConsentSubmissionResult:
    """The outcome of a consent submission, plus the internal resolution.

    ``response`` is the only part safe to serialize, and it is present only when
    a consent row exists. The remaining fields are internal: they exist so the
    API layer can map a status to the right guidance and so tests can assert on
    the persisted row without re-querying.

    ``created`` distinguishes the first acceptance from a repeat. It is internal
    because a candidate-facing response must not reveal whether a row already
    existed: both cases are the same successful acceptance from the candidate's
    point of view.
    """

    status: ConsentSubmissionStatus
    response: CandidateConsentSubmissionResponse | None
    invitation: InvitationValidationResult
    consent: CandidateConsent | None = None
    created: bool = False

    @property
    def accepted(self) -> bool:
        """Whether a consent row exists after this call."""

        return self.status in {
            ConsentSubmissionStatus.ACCEPTED,
            ConsentSubmissionStatus.ALREADY_ACCEPTED,
        }


def is_consent_unique_violation(error: IntegrityError) -> bool:
    """Report whether ``error`` is the one-consent-per-invitation UNIQUE violation.

    Mirrors ``exam_name.is_exam_name_unique_violation``: PostgreSQL names the
    constraint, SQLite does not, so the fallback matches the SQLite message text.
    Only this constraint is treated as a lost race; any other integrity error is a
    real failure and must not be swallowed.
    """

    original = error.orig
    constraint_name = getattr(original, "constraint_name", None)
    if constraint_name is None:
        constraint_name = getattr(getattr(original, "diag", None), "constraint_name", None)

    if constraint_name == CONSENT_UNIQUE_CONSTRAINT:
        return True

    sqlstate = getattr(original, "pgcode", None) or getattr(original, "sqlstate", None)
    message = str(original)

    if sqlstate == "23505":
        if constraint_name is not None:
            return constraint_name == CONSENT_UNIQUE_CONSTRAINT
        return (
            CONSENT_UNIQUE_CONSTRAINT in message
            or "candidate_consents.exam_invitation_id" in message
        )

    return "UNIQUE constraint failed: candidate_consents.exam_invitation_id" in message


def _existing_consent(db: Session, invitation_id: int) -> CandidateConsent | None:
    """Return the invitation's consent row, if one exists.

    ``populate_existing`` again, so a repeat submission inside a long-lived
    session cannot read a stale cached object and report the wrong timestamp.
    """

    return db.scalars(
        select(CandidateConsent)
        .where(CandidateConsent.exam_invitation_id == invitation_id)
        .execution_options(populate_existing=True)
    ).one_or_none()


def _response(consent: CandidateConsent) -> CandidateConsentSubmissionResponse:
    """Build the public response from a persisted consent row.

    The version is deliberately not included: Issue #97 requires it to be stored
    but forbids exposing it, and the response contract from Issue #93 has no field
    for it.
    """

    return CandidateConsentSubmissionResponse(
        accepted=True,
        accepted_at=_as_utc(consent.accepted_at),
    )


def record_candidate_consent(
    db: Session,
    request: CandidateConsentSubmissionRequest,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> ConsentSubmissionResult:
    """Record one affirmative recording consent for the presented invitation.

    Order of operations, which is the contract:

    1. Validate the token shape. This runs before any database work, so a
       malformed submission costs no query and never echoes the token.
    2. Resolve the invitation through the Issue #85 service *under the invitation
       row lock*, so the outcome acted on here is the authoritative one and not a
       pre-lock snapshot. An unusable token resolves no invitation and is refused.
    3. Return the existing consent unchanged if one is already recorded. The
       original ``accepted_at`` and ``consent_text_version`` are preserved: a
       repeat submission is not an update, and the decision is one-time. This
       applies even when the attempt has since started or the window has closed,
       because reporting an existing row creates nothing.
    4. Refuse an invitation that is not usable for a new consent.
    5. Require ``identity_verified_at`` to be set. FR-15 and section 5.2 place
       consent after identity, so consent without a recorded verification is
       refused and nothing is written.
    6. Refuse when the attempt has already started. Section 5.2 places consent
       before the start, so a missing consent cannot be created after it.
    7. Otherwise insert exactly one row with the server clock as ``accepted_at``
       and ``CONSENT_TEXT_VERSION`` as the version. A concurrent insert that wins
       the unique constraint is treated as an already-accepted invitation rather
       than as an error.
    8. Flush. The caller commits.

    Args:
        db: Caller-owned session. Flushed, never committed or rolled back.
        request: The Issue #93 request contract. Its only fields are the
            invitation token and the affirmative decision; the version is not
            accepted from the caller.
        now_fn: Injectable server-side UTC clock, used for both the link-window
            decision and the acceptance timestamp so tests are deterministic.

    Returns:
        A result whose ``response`` is present exactly when a consent row exists.

    Raises:
        CandidateConsentInputError: The submission is structurally unusable, i.e.
            the token is not a usable bearer credential. Raised before any state
            is read, and the message carries no token or candidate identifier.
    """

    # Step 1: token shape, before any database work.
    token = validate_consent_submission(request)

    now = _as_utc((now_fn or _utc_now)())
    clock = lambda: now  # noqa: E731 - single fixed instant for the whole call

    # Step 2: resolve through the existing service, under the invitation row
    # lock, so the outcome this service acts on is the authoritative one.
    #
    # Validating first and locking afterwards would leave a window in which the
    # invitation or the exam is cancelled, or the attempt starts, and the
    # committed change is then invisible to this transaction: the outcome would
    # come from the pre-lock read, and a plain SELECT would hand back the
    # already-loaded object with its stale attributes. ``for_update=True`` closes
    # that window by locking the invitation and refreshing the invitation, exam
    # and attempt from the database before the outcome is computed. The business
    # rules stay in Issue #85; this service only asks for them under a lock.
    validation = validate_invitation_token(db, token, now_fn=clock, for_update=True)

    if validation.invitation is None:
        # An unusable token resolves no invitation, so there is nothing to lock
        # or read. Fail closed.
        return ConsentSubmissionResult(
            status=ConsentSubmissionStatus.UNUSABLE_INVITATION,
            response=None,
            invitation=validation,
        )

    invitation = validation.invitation

    # Step 3: a recorded consent is final. Never overwrite its timestamp or
    # version, and never create a second row.
    #
    # This runs before the usability gate on purpose. A candidate who already
    # accepted and then reopens the link after the attempt started, or after the
    # window closed, must still be told they already accepted, with the original
    # instant. Reading an existing row is not creating one, so this cannot
    # violate the ordering rule below.
    existing = _existing_consent(db, invitation.id)
    if existing is not None:
        return ConsentSubmissionResult(
            status=ConsentSubmissionStatus.ALREADY_ACCEPTED,
            response=_response(existing),
            invitation=validation,
            consent=existing,
            created=False,
        )

    # Step 4: the invitation must be usable for a *new* consent.
    if validation.outcome not in CONSENT_READABLE_OUTCOMES:
        return ConsentSubmissionResult(
            status=ConsentSubmissionStatus.UNUSABLE_INVITATION,
            response=None,
            invitation=validation,
        )

    # Step 5: FR-15 and section 5.2 order consent after identity.
    if invitation.identity_verified_at is None:
        return ConsentSubmissionResult(
            status=ConsentSubmissionStatus.IDENTITY_NOT_VERIFIED,
            response=None,
            invitation=validation,
        )

    # Step 6: section 5.2 orders consent before the start, so a missing consent
    # on an invitation whose attempt has already begun cannot be created now.
    # ``validation.attempt`` is the row read under the lock, so this sees a start
    # committed before the lock rather than a stale pre-lock copy.
    if validation.outcome not in CONSENT_SUBMITTABLE_OUTCOMES or (
        validation.attempt is not None
        and validation.attempt.status != AttemptStatus.NOT_STARTED
    ):
        return ConsentSubmissionResult(
            status=ConsentSubmissionStatus.ATTEMPT_ALREADY_STARTED,
            response=None,
            invitation=validation,
        )

    # Step 7: insert exactly one row. The version comes from the server constant,
    # never from the request.
    consent = CandidateConsent(
        exam_invitation_id=invitation.id,
        accepted_at=now,
        consent_text_version=CONSENT_TEXT_VERSION,
    )

    try:
        # The insert runs inside a SAVEPOINT so a lost race can be undone without
        # touching the caller's transaction. ``begin_nested`` releases the
        # savepoint on success and rolls back to it on failure, which leaves the
        # session usable for the follow-up read below.
        with db.begin_nested():
            db.add(consent)
            # Step 8: flush only. The caller owns the commit.
            db.flush()
    except IntegrityError as error:
        if not is_consent_unique_violation(error):
            # Some other constraint failed. That is a real error, not a race.
            raise
        # A concurrent submission for the same invitation won the unique
        # constraint between the read in step 5 and this flush. The database has
        # already refused this insert, so the winner's row is authoritative: read
        # it back and report the invitation as already accepted, exactly as a
        # sequential repeat would.
        winner = _existing_consent(db, invitation.id)
        if winner is None:
            # The conflicting row is not visible, so the race cannot be resolved
            # from this transaction. Re-raise rather than inventing a result.
            raise
        return ConsentSubmissionResult(
            status=ConsentSubmissionStatus.ALREADY_ACCEPTED,
            response=_response(winner),
            invitation=validation,
            consent=winner,
            created=False,
        )

    return ConsentSubmissionResult(
        status=ConsentSubmissionStatus.ACCEPTED,
        response=_response(consent),
        invitation=validation,
        consent=consent,
        created=True,
    )
