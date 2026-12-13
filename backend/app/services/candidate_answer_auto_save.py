"""Issue #128: candidate answer auto-save service (FR-19, FR-22, FR-23).

Scope
-----
This service persists one candidate's selection, or their explicit clear, for the
question their attempt is currently on. It resolves the candidate, invitation,
exam, and attempt from the validated invitation token, and it writes exactly one
``CandidateAnswer`` row. It does not expose an endpoint (Issue #129), does not
advance the question position, does not submit or end the attempt (Issue #133),
does not compute a score (Issue #135), and does not record or evaluate recording
state (Issue #140).

Authority
---------
* FR-19 (page 8): «هر انتخاب یا تغییر گزینه همان لحظه به سرور ذخیره می‌شود. پاسخ
  ذخیره شده پس از قطع مرورگر، اگر تلاش هنوز In Progress باشد، هنگام ورود مجدد
  بازیابی می‌شود.» Every selection or change is saved to the server at that
  moment, and a saved answer is restored on re-entry while the attempt is still
  ``In Progress``. Saving therefore happens on the selection itself, not on
  "Next" and not on final submission.
* FR-23 (page 8): when the camera or the screen share drops, «تایمر و پذیرش پاسخ
  جدید متوقف می‌شود» — the timer *and the acceptance of new answers* stop. A
  network drop does not clear saved answers and the same attempt continues.
* FR-22 (page 8): «بعد از وضعیت پایانی، تغییر پاسخ ممکن است» is not the rule;
  after a terminal status, changing an answer is not possible.
* FR-06 (page 6): after confirming "Next" the previous question does not reopen,
  which is why only the persisted current question accepts a write.
* FR-26 (page 9): start, end, and net duration come from the server clock, so the
  stored submission instant is the server's, never the client's.
* NFR-04 (page 12): a server-confirmed answer is not deleted by a brief network
  drop or a browser close.
* NFR-08 (page 13): support logs carry no question text, no answer, no key, and no
  full invitation token.

Why the token, and never a caller-supplied identifier
----------------------------------------------------
The request carries a selection and nothing else. The invitation token is the
only credential, and the candidate, exam, and attempt are reached strictly
through it, exactly as the identity, consent, and start services do. A caller
cannot name an attempt or a question, so it cannot aim a write at a target it
chose. Issue #127's contract already refuses a smuggled ``attempt_id`` or
``exam_question_id`` through ``extra="forbid"``.

Why the current question comes from persisted state
---------------------------------------------------
``AssessmentAttempt.current_question_position`` is the authority for where the
candidate is (Issue #126), and ``AttemptQuestionOrder`` is the authority for what
sits at that position. The service reads both and accepts nothing else: an
unassigned question, a question from another exam, and a question at another
position are all unreachable, because the only question identifier this service
ever uses is the one the attempt's own order row names at the attempt's own
persisted position.

The position is read and never written. Advancing it belongs to the question
navigation flow, not to saving an answer, and a save that moved the candidate
forward would be a navigation side effect disguised as persistence.

Why an active recording interruption is a second gate, not a status check
------------------------------------------------------------------------
A terminal status is refused by requiring ``In Progress``. That is necessary and
not sufficient. Issue #140 deliberately keeps an attempt ``In Progress`` while
its cumulative recording outage is still within the 120-second budget, so an
in-budget camera or screen outage leaves the status untouched. A status check
alone would therefore accept answers during exactly the window FR-23 says must
stop accepting them.

Internet connectivity is deliberately excluded from that gate (Issue #313). A
request that has reached this service proves the client is currently connected,
so a still-open historical ``NetworkDisconnected`` event must not refuse the
write after reconnection. While the client is genuinely offline it cannot deliver
a request at all, and answers already persisted remain preserved.

The service consequently asks Issue #140's read-only
:func:`~app.services.recording_interruption.get_interruption_state` after locking
the attempt, and refuses while a recording source is still open. It creates no
pause flag, no timer, and no second interruption authority: the event log stays
the one source of truth, and recovery needs no new state either, because a closed
interval simply stops being reported as open.

Why clearing keeps the row
--------------------------
``CandidateAnswer.selected_option_id`` is nullable, and a cleared answer is a
deliberate act: the candidate removed the selection they had made. The row is
kept and the column is set to ``NULL``, so "answered and then cleared" stays
distinguishable from "never answered" and a later selection updates the same row
rather than creating a second one. ``uq_candidate_answers_attempt_question``
makes the duplicate unreachable regardless.

Issue #135 already reads a ``NULL`` selection as zero, so a cleared answer needs
no special handling at scoring time.

Why every accepted write refreshes ``submitted_at``
---------------------------------------------------
Issue #127's response reports the server instant of the state it describes, so a
write that changed the stored selection but kept an older instant would return a
timestamp for a state that no longer exists. Every accepted write, including a
clear, therefore stamps the server clock, and the value is timezone-aware because
the response contract refuses a naive one.

Transaction ownership
---------------------
The caller owns the transaction: this service flushes but never commits, never
rolls back, and never begins one, matching every other service in this package.

Lock order is **invitation → attempt**. The invitation is locked first by
``validate_invitation_token(..., for_update=True)``, which is the order Issue #97
established for a caller that writes from a validation outcome, and the attempt
row is locked second. Issue #140 locks only the attempt, so this order adds no
cycle.

The attempt lock is what makes the read-then-write safe: two concurrent saves for
one attempt serialize, so the "find the row, then insert or update" step cannot
race into a unique-constraint violation. SQLite ignores ``FOR UPDATE``; the
SQLite tests prove the persistence rules and the eligibility gates, not row
locking or real concurrent serialization, which would need the PostgreSQL suite
and are out of scope for this issue.

Privacy
-------
Nothing here logs the invitation token, the selected option identifier, question
or option text, a correctness flag, or a score. The log line carries the attempt
identifier and the operation shape only.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timezone

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.candidate_answer import CandidateAnswer
from app.models.exam_question import ExamQuestion
from app.models.exam_question_option import ExamQuestionOption
from app.schemas.candidate_answer_submission import (
    CandidateAnswerSubmissionRequest,
    CandidateAnswerSubmissionResponse,
)
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.services.invitation_validation import validate_invitation_token
from app.services.recording_interruption import get_interruption_state

logger = logging.getLogger(__name__)

__all__ = [
    "AnswerNotWritableError",
    "CandidateAnswerAutoSaveError",
    "CurrentQuestionUnavailableError",
    "InvalidCurrentPositionError",
    "OptionNotInCurrentQuestionError",
    "save_candidate_answer",
]


class CandidateAnswerAutoSaveError(Exception):
    """Base class for every failure this service raises as a domain error."""


class AnswerNotWritableError(CandidateAnswerAutoSaveError):
    """The attempt cannot accept an answer right now.

    Raised for an attempt that is not ``In Progress`` and for one that is
    ``In Progress`` but currently paused by an open interruption. Both are
    lifecycle refusals: the attempt is not transitioned, no answer is written, and
    an existing answer is left exactly as it was.
    """


class InvalidCurrentPositionError(CandidateAnswerAutoSaveError):
    """The attempt has no usable persisted current question position.

    ``current_question_position`` is nullable and constrained to ``NULL`` or a
    positive integer. A ``NULL`` value means the candidate has not been placed on
    a question, and there is then no question an answer could belong to. The
    service refuses rather than assuming position 1, because assuming would let a
    write land on a question the candidate was never shown.
    """


class CurrentQuestionUnavailableError(CandidateAnswerAutoSaveError):
    """The attempt's persisted order has no question at its current position.

    A running attempt whose position does not resolve is inconsistent: the
    position is the authority for where the candidate is, and the order is the
    authority for what is there. Failing closed keeps the write off a question the
    attempt never assigned.
    """


class OptionNotInCurrentQuestionError(CandidateAnswerAutoSaveError):
    """The selected option is not an option of the current question.

    An option belongs to exactly one question. Selecting another question's
    option is refused here, and the composite foreign key
    ``fk_candidate_answers_selected_option_exam_question`` refuses the stored row
    independently, so a selection that slipped past this check still could not be
    persisted against the wrong question.
    """


def _utc_now() -> datetime:
    """The server clock. The only source of time in this module."""

    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Return an aware UTC datetime.

    PostgreSQL preserves the offset. SQLite drops ``tzinfo`` on the way out, and
    this service always writes UTC, so a naive value read back from SQLite is
    attached to UTC rather than guessed at.
    """

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _resolve_attempt(
    db: Session,
    token: object,
    now_fn: Callable[[], datetime],
) -> AssessmentAttempt:
    """Validate the token under a lock and return its ``In Progress`` attempt.

    The invitation lock is taken here, before the attempt lock, which is the
    approved order. ``for_update=True`` is required rather than optional because
    this caller makes a write decision from the outcome: without it the decision
    could rest on state that changed and committed in between.

    Every refusal that could reveal whether a candidate or an exam exists is
    reported as the same generic error, so the message never distinguishes an
    unknown token from an ineligible one.
    """

    result = validate_invitation_token(db, token, now_fn=now_fn, for_update=True)

    if result.outcome is not InvitationValidationOutcome.IN_PROGRESS:
        raise AnswerNotWritableError(
            "The invitation does not resolve to an attempt that is In Progress"
        )

    attempt = result.attempt
    invitation = result.invitation
    candidate = result.candidate
    if (
        attempt is None
        or invitation is None
        or candidate is None
        or attempt.exam_invitation_id != invitation.id
        or attempt.candidate_id != invitation.candidate_id
        or attempt.candidate_id != candidate.id
        or attempt.exam_id != invitation.exam_id
    ):
        # Defensive: an IN_PROGRESS outcome is only produced for a resolved
        # and consistent invitation/attempt/candidate chain.
        raise AnswerNotWritableError(
            "The invitation does not resolve to an attempt that is In Progress"
        )

    return attempt


def _lock_attempt(db: Session, attempt_id: int) -> AssessmentAttempt:
    """Lock and return the attempt, refreshing any instance already in the session.

    The row lock serializes concurrent saves for the same attempt. It is taken
    before the status and position are read, so what this service decides on is
    the locked row and cannot change underneath it.

    ``populate_existing`` is required because the attempt was already loaded by
    the invitation validation step; without it SQLAlchemy would hand back the
    identity-map copy and the lock would protect a row nobody re-read.
    """

    attempt = db.scalars(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.id == attempt_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()

    if attempt is None:
        raise AnswerNotWritableError(
            "The invitation does not resolve to an attempt that is In Progress"
        )

    return attempt


def _assert_answer_writable(db: Session, attempt: AssessmentAttempt) -> None:
    """Refuse an attempt that cannot accept an answer, for either reason.

    Two independent gates, because neither subsumes the other:

    * the status must be ``In Progress``, which refuses every terminal state;
    * no **recording** source may currently be unavailable, which refuses the
      in-budget window FR-23 (page 8) says must stop accepting answers.

    An open Internet outage is deliberately not a gate. A request that has reached
    the backend proves the client is currently connected, so a still-open
    historical ``NetworkDisconnected`` event must not block writes after
    reconnection (Issue #313; Section 8, page 11). While the client is genuinely
    offline it cannot deliver a request at all, and answers already persisted
    remain preserved.

    The interruption read is Issue #140's own read-only state function, so this
    service never re-derives the budget or the event pairing.
    """

    if attempt.status is not AttemptStatus.IN_PROGRESS:
        raise AnswerNotWritableError(
            f"Assessment attempt {attempt.id} is {attempt.status.value}; "
            "an answer may only be saved while an attempt is In Progress"
        )

    state = get_interruption_state(db, attempt.id)
    if state.recording_paused:
        raise AnswerNotWritableError(
            f"Assessment attempt {attempt.id} is paused by an active recording "
            "interruption"
        )


def _read_current_position(attempt: AssessmentAttempt) -> int:
    """The attempt's persisted current question position, or a refusal.

    ``NULL`` is refused rather than defaulted. The column is the authority for
    where the candidate is, and a default would invent a position the server never
    recorded.
    """

    position = attempt.current_question_position
    if position is None or position < 1:
        raise InvalidCurrentPositionError(
            f"Assessment attempt {attempt.id} has no persisted current question position"
        )
    return position


def _read_current_question_id(
    db: Session,
    attempt: AssessmentAttempt,
    position: int,
) -> int:
    """The question id the attempt's own order assigns to this position.

    The lookup is a composite equality on the attempt and the position, so no
    other attempt's order is reachable through it, and a position the order does
    not cover is a refusal rather than a fallback.
    """

    exam_question_id = db.execute(
        select(AttemptQuestionOrder.exam_question_id)
        .join(
            ExamQuestion,
            and_(
                ExamQuestion.id == AttemptQuestionOrder.exam_question_id,
                ExamQuestion.exam_invitation_id
                == AttemptQuestionOrder.exam_invitation_id,
            ),
        )
        .where(
            AttemptQuestionOrder.attempt_id == attempt.id,
            AttemptQuestionOrder.exam_invitation_id == attempt.exam_invitation_id,
            AttemptQuestionOrder.position == position,
            ExamQuestion.exam_invitation_id == attempt.exam_invitation_id,
        )
    ).scalar_one_or_none()

    if exam_question_id is None:
        raise CurrentQuestionUnavailableError(
            f"Assessment attempt {attempt.id} has no question at position {position}"
        )

    return exam_question_id


def _assert_option_belongs(
    db: Session,
    invitation_id: int,
    exam_question_id: int,
    selected_option_id: int,
) -> None:
    """Refuse an option that is not an option of this exact question.

    The question identifier is part of the query, so an option of another
    question or invitation is indistinguishable from a missing row here. That is
    the fail-closed outcome, and it is why a valid option identifier alone is
    insufficient.
    """

    exists = db.execute(
        select(ExamQuestionOption.id).where(
            ExamQuestionOption.id == selected_option_id,
            ExamQuestionOption.exam_question_id == exam_question_id,
            ExamQuestionOption.exam_invitation_id == invitation_id,
        )
    ).scalar_one_or_none()

    if exists is None:
        raise OptionNotInCurrentQuestionError(
            f"Option {selected_option_id} is not an option of the current question"
        )


def _upsert_answer(
    db: Session,
    attempt: AssessmentAttempt,
    exam_question_id: int,
    selected_option_id: int | None,
    submitted_at: datetime,
) -> CandidateAnswer:
    """Create the answer row, or update the one already stored for this question.

    The existing row is found by the same ``(attempt_id, exam_question_id)`` pair
    that ``uq_candidate_answers_attempt_question`` makes unique, so at most one
    row is ever reachable and a repeated save updates rather than duplicates.

    A clear is an update that writes ``NULL``. It never deletes the row, so the
    fact that the candidate answered and then cleared it survives, and a later
    selection updates that same row.
    """

    answer = db.scalars(
        select(CandidateAnswer).where(
            CandidateAnswer.attempt_id == attempt.id,
            CandidateAnswer.exam_question_id == exam_question_id,
        )
    ).one_or_none()

    if answer is None:
        answer = CandidateAnswer(
            attempt_id=attempt.id,
            exam_question_id=exam_question_id,
            selected_option_id=selected_option_id,
            submitted_at=submitted_at,
        )
        db.add(answer)
    else:
        answer.selected_option_id = selected_option_id
        answer.submitted_at = submitted_at

    db.flush()
    return answer


def save_candidate_answer(
    db: Session,
    token: object,
    request: CandidateAnswerSubmissionRequest,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> CandidateAnswerSubmissionResponse:
    """Save, update, or clear the candidate's answer for the current question.

    The caller owns the transaction: this function flushes and returns, and never
    commits, rolls back, or begins one.

    Args:
        db: Caller-owned session.
        token: The raw invitation bearer token. It is the only credential, and no
            attempt or question identifier is accepted as an alternative.
        request: The Issue #127 contract, carrying either a snapshot option
            identifier or an explicit clear.
        now_fn: Injectable server-side UTC clock for deterministic tests.

    Returns:
        The Issue #127 response: the stored selection (``None`` after a clear) and
        the timezone-aware server instant it was stored at. No correctness flag,
        no score, no question or option text.

    Raises:
        AnswerNotWritableError: The invitation does not resolve to an
            ``In Progress`` attempt, or the attempt is paused by an open
            interruption.
        InvalidCurrentPositionError: The attempt has no persisted current
            question position.
        CurrentQuestionUnavailableError: The attempt's order has no question at
            that position.
        OptionNotInCurrentQuestionError: The selected option is not an option of
            the current question.
    """

    clock = now_fn or _utc_now

    # Step 1: the invitation, locked, then the attempt it resolves. Lock order is
    # invitation -> attempt.
    resolved = _resolve_attempt(db, token, clock)
    attempt = _lock_attempt(db, resolved.id)

    # Step 2: both eligibility gates, before anything about the question is read.
    _assert_answer_writable(db, attempt)

    # Step 3: the persisted position, and the question the order puts there.
    position = _read_current_position(attempt)
    exam_question_id = _read_current_question_id(db, attempt, position)

    # Step 4: an option must belong to that exact question. A clear carries no
    # option, so there is nothing to check and nothing to resolve.
    selected_option_id = request.selected_option_id
    if selected_option_id is not None:
        _assert_option_belongs(
            db,
            attempt.exam_invitation_id,
            exam_question_id,
            selected_option_id,
        )

    # Step 5: one row per attempt and question, created or updated, stamped from
    # the server clock.
    submitted_at = _as_utc(clock())
    answer = _upsert_answer(
        db,
        attempt,
        exam_question_id,
        selected_option_id,
        submitted_at,
    )

    logger.info(
        "candidate_answer_saved attempt_id=%s position=%s cleared=%s",
        attempt.id,
        position,
        selected_option_id is None,
    )

    return CandidateAnswerSubmissionResponse(
        selected_option_id=answer.selected_option_id,
        submitted_at=_as_utc(answer.submitted_at),
    )
