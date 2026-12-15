"""Issue #85: read-only validation of an invitation bearer token.

The raw token is the only credential accepted here. It is hashed with the
existing ``invitation_token`` helper and matched against the unique digest on
``ExamInvitation``; the resolved Candidate, Exam and optional
``AssessmentAttempt`` are reached strictly through that invitation.

This service never writes, commits, rolls back, creates attempts, changes
statuses, or exposes questions, answers, scores or candidate contact details.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.candidate import Candidate
from app.models.exam import Exam, ExamStatus
from app.models.exam_invitation import ExamInvitation, InvitationStatus
from app.schemas.invitation_validation import (
    InvitationValidationOutcome,
    InvitationValidationResponse,
)
from app.services.invitation_token import hash_invitation_token

# Generous upper bound: only rejects obvious garbage, not a token format policy.
MAX_TOKEN_LENGTH = 1024

TERMINAL_ATTEMPT_STATUSES = frozenset(
    {
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    }
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Normalize stored timestamps for comparison.

    SQLite drops ``tzinfo`` on round-trip; PostgreSQL preserves it. A naive
    stored value is interpreted as UTC, matching how the service writes it.
    """
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _has_consistent_attempt_timing(attempt: AssessmentAttempt) -> bool:
    """Whether a running attempt carries the timing data its status requires.

    Issue #110 makes ``deadline_at`` nullable so a prepared attempt can exist in
    ``Not Started`` with no clock. That nullability must not leak into
    ``In Progress``: section 5.3 makes the server deadline the authority for the
    end of a running attempt, and FR-17 makes the server start time the
    authority for its beginning. An ``In Progress`` row missing either value
    cannot be resumed or expired, because neither answer would be true.
    """

    return attempt.started_at is not None and attempt.deadline_at is not None


def _usable_token(token: object) -> bool:
    if not isinstance(token, str):
        return False
    candidate = token.strip()
    if not candidate or len(candidate) > MAX_TOKEN_LENGTH:
        return False
    # Whitespace or control characters never occur in the generated token.
    return all(not character.isspace() and character.isprintable() for character in candidate)


@dataclass(frozen=True)
class InvitationValidationResult:
    """Internal resolution plus the only object safe to serialize.

    ``response`` is the public contract. The ORM attributes exist so callers
    can use the resolved entities internally; they must never be serialized.
    """

    response: InvitationValidationResponse
    invitation: ExamInvitation | None = None
    candidate: Candidate | None = None
    exam: Exam | None = None
    attempt: AssessmentAttempt | None = None

    @property
    def outcome(self) -> InvitationValidationOutcome:
        return self.response.outcome


def _invalid() -> InvitationValidationResult:
    """Generic outcome that reveals nothing about candidates or exams."""
    return InvitationValidationResult(
        response=InvitationValidationResponse(outcome=InvitationValidationOutcome.INVALID_TOKEN)
    )


# Outcomes that let a candidate proceed to identity verification. Contact
# availability is disclosed for these and for nothing else: a refusal must not
# reveal which contact details HR recorded (FR-12, section 9).
CONTACT_AVAILABILITY_OUTCOMES = frozenset(
    {
        InvitationValidationOutcome.ELIGIBLE,
        InvitationValidationOutcome.IN_PROGRESS,
    }
)


def _contact_availability(
    outcome: InvitationValidationOutcome, candidate: Candidate
) -> tuple[bool | None, bool | None]:
    """Return the ``(has_phone, has_email)`` availability flags for an outcome.

    Only presence is reported. The stored values themselves never leave this
    module, and a refusal outcome reports nothing at all, so the response cannot
    be used to probe whether a candidate exists or what contact details HR
    recorded for them.
    """

    if outcome not in CONTACT_AVAILABILITY_OUTCOMES:
        return None, None
    return bool(candidate.phone), bool(candidate.email)


def _response(
    outcome: InvitationValidationOutcome,
    *,
    candidate: Candidate,
    exam: Exam,
    invitation: ExamInvitation,
    attempt: AssessmentAttempt | None,
) -> InvitationValidationResponse:
    has_phone, has_email = _contact_availability(outcome, candidate)
    return InvitationValidationResponse(
        outcome=outcome,
        exam_name=exam.name,
        exam_duration_minutes=exam.duration_minutes,
        exam_available_from=_as_utc(exam.available_from),
        exam_available_until=_as_utc(exam.available_until),
        invitation_expires_at=_as_utc(invitation.expires_at),
        attempt_deadline_at=(
            _as_utc(attempt.deadline_at)
            if attempt is not None and attempt.deadline_at is not None
            else None
        ),
        has_phone=has_phone,
        has_email=has_email,
    )


def _result(
    outcome: InvitationValidationOutcome,
    *,
    invitation: ExamInvitation,
    candidate: Candidate,
    exam: Exam,
    attempt: AssessmentAttempt | None,
) -> InvitationValidationResult:
    return InvitationValidationResult(
        response=_response(
            outcome,
            candidate=candidate,
            exam=exam,
            invitation=invitation,
            attempt=attempt,
        ),
        invitation=invitation,
        candidate=candidate,
        exam=exam,
        attempt=attempt,
    )


def refresh_validation_response(
    result: InvitationValidationResult,
) -> InvitationValidationResult:
    """Rebuild the public response from the currently resolved entities.

    ``response`` is a snapshot taken when the token was validated. A caller that
    changes an entity afterwards (Issue #110 clears an obsolete provisional
    deadline on a Not Started attempt) would otherwise return a response that
    contradicts the row it just persisted. The outcome is carried over
    unchanged, because this only refreshes the values the response is derived
    from; it never re-decides eligibility.

    A result without resolved entities has nothing to rebuild from and is
    returned as-is, so every generic invalid outcome keeps its exact shape.
    """

    if (
        result.invitation is None
        or result.candidate is None
        or result.exam is None
    ):
        return result

    return _result(
        result.outcome,
        invitation=result.invitation,
        candidate=result.candidate,
        exam=result.exam,
        attempt=result.attempt,
    )


def identity_lock_is_active(invitation: ExamInvitation, now: datetime) -> bool:
    """Whether a server-side identity lockout currently blocks a new start.

    FR-11 blocks a new start while the lockout is active. It does not invalidate
    an already-running attempt, so this predicate must never be applied to an
    ``In Progress`` attempt; the eligibility evaluation below applies it only on
    the not-yet-started path.

    ``identity_verified_at`` is deliberately not consulted here. A later run of
    failed checks can lock an invitation that was verified earlier, and the two
    columns answer different questions: one is the historical fact that identity
    was proved, the other is a current block on starting.
    """

    locked_until = invitation.identity_locked_until
    if locked_until is None:
        return False
    return _as_utc(now) < _as_utc(locked_until)


def evaluate_invitation_eligibility(
    *,
    invitation: ExamInvitation,
    exam: Exam,
    attempt: AssessmentAttempt | None,
    now: datetime,
) -> InvitationValidationOutcome:
    """Decide invitation usability from already-resolved, authoritative entities.

    This is the single implementation of the eligibility rules, shared by the
    token entry point (:func:`validate_invitation_token`, Issue #85) and the
    attempt-id entry point (Issue #120's startup orchestration). Issue #120
    receives an attempt id rather than a bearer token, so it cannot use the
    token interface, and duplicating these rules there would let two entry points
    disagree about whether the same invitation may be used.

    The caller owns resolution. Every entity passed here must already be the
    authoritative row: the token path refreshes and locks them before calling,
    and the orchestration locks them in the approved ``exam -> invitation ->
    attempt`` order. This function takes no lock and reads no database, so it
    cannot be the thing that makes a stale decision.

    ``INVALID_TOKEN`` is returned for a corrupt or inconsistent lifecycle value
    rather than a specific refusal, matching the fail-closed convention the
    token path already uses for a mismatched attempt identity. Callers that
    serialize a public response must map it to their uniform invalid outcome,
    which is what keeps a refusal from revealing which check failed.

    Args:
        invitation: The resolved invitation.
        exam: The resolved exam the invitation belongs to.
        attempt: The invitation's attempt, or ``None`` when none was prepared.
        now: Server-side instant. A naive value is interpreted as UTC.

    Returns:
        The eligibility outcome. ``ELIGIBLE`` is the only value that permits a
        new start.
    """

    now = _as_utc(now)

    # Cancellation is authoritative for the exam and the invitation, and
    # overrides an otherwise resumable in-progress attempt.
    if (
        invitation.status == InvitationStatus.CANCELLED
        or exam.status == ExamStatus.CANCELLED
    ):
        return InvitationValidationOutcome.CANCELLED

    if attempt is not None:
        if attempt.status == AttemptStatus.IN_PROGRESS:
            # An In Progress attempt is resumable only while its own server
            # deadline is still ahead. Section 5.3 makes that deadline the
            # authority for the end of the attempt, independent of the
            # invitation's original start window.
            #
            # A running attempt must therefore carry both timestamps. A NULL
            # deadline or a missing start is a corrupt row, not an expired
            # attempt and not a resumable one: reporting EXPIRED would claim a
            # deadline that was never persisted, and reporting IN_PROGRESS would
            # hand the candidate a timer with no authority behind it. This
            # follows the same fail-closed convention the structural checks in
            # the token path already use for a mismatched attempt identity.
            if not _has_consistent_attempt_timing(attempt):
                return InvitationValidationOutcome.INVALID_TOKEN
            if now < _as_utc(attempt.deadline_at):
                return InvitationValidationOutcome.IN_PROGRESS
            return InvitationValidationOutcome.EXPIRED
        if attempt.status in TERMINAL_ATTEMPT_STATUSES:
            return InvitationValidationOutcome.TERMINAL_ATTEMPT
        if attempt.status != AttemptStatus.NOT_STARTED:
            return InvitationValidationOutcome.INVALID_TOKEN

    # Starting (or restarting a Not Started attempt) uses the normal window.
    if (
        invitation.status == InvitationStatus.EXPIRED
        or now >= _as_utc(invitation.expires_at)
        or now >= _as_utc(exam.available_until)
    ):
        return InvitationValidationOutcome.EXPIRED

    if exam.status == ExamStatus.CREATED or now < _as_utc(exam.available_from):
        return InvitationValidationOutcome.NOT_YET_ACTIVE

    if exam.status != ExamStatus.PUBLISHED:
        return InvitationValidationOutcome.INVALID_TOKEN

    return InvitationValidationOutcome.ELIGIBLE


def validate_invitation_token(
    db: Session,
    token: object,
    *,
    now_fn: Callable[[], datetime] | None = None,
    for_update: bool = False,
) -> InvitationValidationResult:
    """Validate an invitation token and resolve its invitation-scoped entities.

    Args:
        db: Caller-owned session. No flush, commit or rollback is performed.
        token: Raw invitation bearer token. No candidate or exam identifier is
            accepted as an alternative credential.
        now_fn: Injectable server-side UTC clock for deterministic tests.
        for_update: Take a row lock on the resolved invitation and re-read the
            invitation, exam and attempt from the database instead of trusting
            whatever the session's identity map already holds.

            This exists for callers that make a *write* decision from the
            outcome (Issue #97 records consent). Without it, a caller that
            validated first and wrote later would decide on state that may have
            been changed and committed in between, and a plain ``SELECT`` would
            not even notice, because SQLAlchemy returns the already-loaded
            object with its stale attributes. With it, the lock and the
            refreshed reads make the outcome authoritative for the rest of the
            caller's transaction.

            It defaults to ``False`` so every existing read-only caller keeps
            its current behaviour. ``FOR UPDATE`` is a no-op on SQLite; on
            PostgreSQL it serializes concurrent writers for one invitation.

    Returns:
        A result whose ``response`` is the privacy-safe public outcome. Every
        rejection that could reveal identity information uses INVALID_TOKEN.
    """
    if not _usable_token(token):
        return _invalid()

    now = _as_utc((now_fn or _utc_now)())
    digest = hash_invitation_token(token.strip())

    # Autoflush is disabled so validation cannot flush caller-pending writes.
    with db.no_autoflush:
        invitation_query = select(ExamInvitation).where(
            ExamInvitation.token_hash == digest
        )
        if for_update:
            # Lock first, then read everything else under that lock, so the
            # whole decision sees one authoritative snapshot.
            invitation_query = invitation_query.with_for_update().execution_options(
                populate_existing=True
            )
        invitations = db.scalars(invitation_query).all()
        if len(invitations) != 1:
            return _invalid()
        invitation = invitations[0]

        # Explicit queries (rather than Session.get) keep every lookup inside
        # no_autoflush, so validation cannot flush caller-pending writes.
        candidates = db.scalars(
            select(Candidate).where(Candidate.id == invitation.candidate_id)
        ).all()

        # The exam and the attempt decide the outcome, so a write caller must
        # read them from the database rather than from the identity map. The
        # invitation lock already serializes writers for this invitation, and
        # these refreshed reads then see any transition committed before them.
        exam_query = select(Exam).where(Exam.id == invitation.exam_id)
        attempt_query = select(AssessmentAttempt).where(
            AssessmentAttempt.exam_invitation_id == invitation.id
        )
        if for_update:
            exam_query = exam_query.execution_options(populate_existing=True)
            attempt_query = attempt_query.execution_options(populate_existing=True)

        exams = db.scalars(exam_query).all()
        if len(candidates) != 1 or len(exams) != 1:
            return _invalid()
        candidate = candidates[0]
        exam = exams[0]
        if candidate.id != invitation.candidate_id or exam.id != invitation.exam_id:
            return _invalid()

        attempts = db.scalars(attempt_query).all()
        if len(attempts) > 1:
            return _invalid()
        attempt = attempts[0] if attempts else None
        if attempt is not None and (
            attempt.exam_invitation_id != invitation.id
            or attempt.candidate_id != invitation.candidate_id
            or attempt.exam_id != invitation.exam_id
        ):
            return _invalid()

        # The decision itself lives in ``evaluate_invitation_eligibility`` so the
        # attempt-id entry point (Issue #120) cannot drift from this one. The
        # structural checks above stay here: they are about the token path's own
        # resolution being coherent, not about invitation usability.
        outcome = evaluate_invitation_eligibility(
            invitation=invitation,
            exam=exam,
            attempt=attempt,
            now=now,
        )
        if outcome is InvitationValidationOutcome.INVALID_TOKEN:
            return _invalid()
        return _result(
            outcome,
            invitation=invitation, candidate=candidate, exam=exam, attempt=attempt,
        )
