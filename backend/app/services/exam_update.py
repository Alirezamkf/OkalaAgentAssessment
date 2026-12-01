"""Exam configuration update service (Issue #65).

This module owns the persistence rules for changing an exam's duration and
availability window. Like every other service in ``app/services/``, it does not
own the transaction: it flushes and returns the ORM object, and the API route
commits after it returns successfully.

The governing rule is FR-01 (page 6, section 7.1) of the approved PRD:

    HR creates the exam in ``Created`` and, *before the first attempt enters
    ``In Progress``*, may change the questions, the duration, and the
    availability window. After that, the questions, the answer key, the
    duration, and the window are locked.

The lock is therefore a **historical** condition, not a check of the current
attempt status: once any attempt has entered ``In Progress`` the configuration
stays locked even if that attempt has since reached a terminal state.

Determining "has entered ``In Progress``"
-----------------------------------------
The PRD's attempt lifecycle (sections 5.2, 5.3, and 6.2, pages 4-5) makes the
statuses reachable only along these paths:

* ``Not Started -> In Progress`` by entering the exam link
* ``In Progress -> Submitted`` by the candidate's final submission
* ``In Progress -> Timed Out`` when the server deadline passes
* ``In Progress -> Interrupted`` after a recording gap
* ``In Progress -> Cancelled`` by HR cancelling the exam
* ``Not Started -> Cancelled`` by HR cancelling the exam

``Submitted``, ``Timed Out``, and ``Interrupted`` are reachable only from
``In Progress``, so each proves prior entry. ``Cancelled`` is reachable from
``Not Started`` as well, so a cancelled attempt does **not** by itself prove
that the exam was ever started. That is why this module does not reuse
``TERMINAL_ATTEMPT_STATUSES`` from ``app.services.invitation_validation``: that
set answers "is this attempt finished?", which is a different question from "was
this exam ever started?", and treating the two as the same would lock an exam
that HR cancelled before any candidate opened it.

The persisted evidence used here is therefore:

* ``status`` in ``In Progress``, ``Submitted``, ``Timed Out``, or ``Interrupted``
  (each proves entry), or
* ``started_at`` is not null (the attempt was started at some point, which also
  covers ``In Progress -> Cancelled``).

``AssessmentAttempt.started_at`` already exists in the approved data model, so
no new column and no migration is needed. It is populated by the attempt-start
operation, which does not exist yet; until it does, the status-based half of the
predicate is what carries the decision, and the ``started_at`` half is what will
keep it correct once attempts can be cancelled after starting.

Fields
------
Only the fields FR-01 authorizes and ``ExamUpdateRequest`` exposes are touched:
``duration_minutes``, ``available_from``, and ``available_until``. The name is
excluded because renaming is not authorized by the PRD, and questions and the
answer key belong to other services.

Concurrency
-----------
The exam row is selected ``FOR UPDATE`` before the lock check and the write, so
on PostgreSQL a concurrent update of the same exam serializes against this one.
This alone does **not** close the race against a future attempt-start operation:
that operation must acquire the same exam-row lock before transitioning an
attempt to ``In Progress``. See the module-level note in ``update_exam``. SQLite
ignores ``FOR UPDATE``, so the SQLite test suite cannot demonstrate the
guarantee.
"""

import logging
from datetime import datetime, timezone

from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.exam import Exam
from app.schemas.exam import MAX_DURATION_MINUTES, MIN_DURATION_MINUTES, ExamUpdateRequest

logger = logging.getLogger(__name__)


class ExamUpdateError(Exception):
    """Base class for every failure the exam update service reports."""


class ExamUpdateNotFoundError(ExamUpdateError):
    """The requested exam does not exist."""


class ExamUpdateLockedError(ExamUpdateError):
    """An attempt has entered ``In Progress``, so FR-01 locks the configuration."""


class ExamUpdateWindowError(ExamUpdateError):
    """The merged availability window would violate FR-08."""


class ExamUpdateDurationError(ExamUpdateError):
    """The duration would violate FR-04.

    Kept distinct from ``ExamUpdateWindowError`` because the two are different
    failure categories with different caller responses: a bad duration is a bad
    duration, not a bad window. Issue #66 maps each to its own client error, so
    collapsing them would force the route to guess which field was wrong.
    """


# Statuses that prove an attempt has entered ``In Progress``, because the PRD
# lifecycle reaches each of them only from ``In Progress``. ``Cancelled`` is
# deliberately absent: it is also reachable from ``Not Started``.
ENTRY_PROVING_STATUSES = frozenset(
    {
        AttemptStatus.IN_PROGRESS,
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
    }
)


def _as_utc(value: datetime) -> datetime:
    """Normalize a stored timestamp for comparison.

    PostgreSQL returns timezone-aware values, but SQLite drops ``tzinfo`` on
    round-trip. Comparing an aware value with a naive one raises ``TypeError``,
    so both sides are normalized here. A naive value is treated as UTC, which is
    what the column stores.
    """

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _load_exam_for_update(db: Session, exam_id: int) -> Exam | None:
    """Select the exam row and lock it for the duration of the transaction.

    ``FOR UPDATE`` is a no-op on SQLite, which the test suite runs on; on
    PostgreSQL it serializes concurrent updates of the same exam.
    """

    return db.scalars(
        select(Exam).where(Exam.id == exam_id).with_for_update()
    ).one_or_none()


def _attempt_has_entered_in_progress(db: Session, exam_id: int) -> bool:
    """Report whether any attempt on this exam has ever entered ``In Progress``."""

    found = db.scalars(
        select(AssessmentAttempt.id)
        .where(AssessmentAttempt.exam_id == exam_id)
        .where(
            or_(
                AssessmentAttempt.status.in_(ENTRY_PROVING_STATUSES),
                AssessmentAttempt.started_at.is_not(None),
            )
        )
        .limit(1)
    ).first()
    return found is not None


def _validate_merged_window(
    *,
    available_from: datetime,
    available_until: datetime,
) -> None:
    """FR-08 applied to the merged result, not just to the supplied fields.

    ``ExamUpdateRequest`` can only order the window when both ends are supplied.
    A payload carrying one end must be checked against the value already
    persisted for the other, which the schema cannot see.
    """

    if _as_utc(available_until) <= _as_utc(available_from):
        raise ExamUpdateWindowError(
            "available_until must be later than available_from"
        )


def _validate_duration(duration_minutes: int) -> None:
    """FR-04 applied at the service boundary.

    ``ExamUpdateRequest`` already restricts the duration to 20-25, so this is
    unreachable through the API. It exists so a direct caller cannot push an
    out-of-range value into the database, where it would surface as an
    ``IntegrityError`` from the column CHECK instead of a domain error. The
    bounds are imported from the schema module rather than restated.
    """

    if not MIN_DURATION_MINUTES <= duration_minutes <= MAX_DURATION_MINUTES:
        raise ExamUpdateDurationError(
            f"duration_minutes must be between {MIN_DURATION_MINUTES} and "
            f"{MAX_DURATION_MINUTES}"
        )


def update_exam(
    db: Session,
    *,
    exam_id: int,
    request: ExamUpdateRequest,
) -> Exam:
    """Apply a partial configuration update to one exam and flush it.

    The caller owns the transaction: this function flushes but never commits, so
    the route decides whether the change is kept.

    Only fields present in the payload are written. Omitted fields keep their
    persisted values, which is why the update is built from
    ``model_dump(exclude_unset=True)`` rather than a bare dump that would write
    ``None`` over every omitted column.

    An empty payload is a no-op: the exam is returned unchanged and nothing is
    written. The PRD does not define an empty update, and a no-op is the
    behaviour that cannot contradict it. The lock check still runs first, so an
    empty payload on a locked exam is rejected like any other update instead of
    reporting a success that implies editability.

    Concurrency: the exam row is locked ``FOR UPDATE`` before the lock check, so
    on PostgreSQL a concurrent update of the same exam serializes here. This does
    not by itself close the race against attempt start. The attempt-start
    operation must acquire the same exam-row lock before it transitions an
    attempt to ``In Progress``; until it does, an update can still commit just
    after an attempt starts. SQLite ignores ``FOR UPDATE``, so the SQLite tests
    verify behaviour, not this guarantee.

    Args:
        db: Caller-owned session. Not committed by this function.
        exam_id: Persistent identifier of the exam to update.
        request: A validated partial update payload.

    Returns:
        The updated, flushed ``Exam``.

    Raises:
        ExamUpdateNotFoundError: No exam has that id.
        ExamUpdateLockedError: An attempt has entered ``In Progress``.
        ExamUpdateDurationError: The duration is outside the FR-04 range.
        ExamUpdateWindowError: The merged window violates FR-08.
        SQLAlchemyError: A database failure at any of the three database steps
            (row-lock read, attempt-lock check, flush), after the session is
            rolled back. The original exception is re-raised unchanged.
    """

    # Every database operation in this function sits inside one handler: the
    # row-lock read, the attempt-lock check, and the flush. A failure at any of
    # them leaves the session in a failed transaction, so all three need the same
    # rollback-and-re-raise treatment. Domain errors raised in here are not
    # ``SQLAlchemyError``, so they pass through untouched.
    try:
        exam = _load_exam_for_update(db, exam_id)
        if exam is None:
            raise ExamUpdateNotFoundError(f"Exam {exam_id} does not exist")

        # FR-01: the decision comes from persisted attempt data, never from a
        # client-supplied flag or from the exam's own status.
        if _attempt_has_entered_in_progress(db, exam_id):
            logger.info(
                "exam_update_rejected exam_id=%s reason=attempt_in_progress", exam_id
            )
            raise ExamUpdateLockedError(
                "Exam configuration is locked because an attempt has entered In Progress"
            )

        updates = request.model_dump(exclude_unset=True)
        if not updates:
            logger.info("exam_update_noop exam_id=%s reason=empty_payload", exam_id)
            return exam

        if "duration_minutes" in updates:
            _validate_duration(updates["duration_minutes"])

        # Validate the merged window before mutating anything, so a rejected
        # update leaves the ORM object untouched as well as the database.
        if "available_from" in updates or "available_until" in updates:
            _validate_merged_window(
                available_from=updates.get("available_from", exam.available_from),
                available_until=updates.get("available_until", exam.available_until),
            )

        for field_name, value in updates.items():
            setattr(exam, field_name, value)

        db.flush()
    except SQLAlchemyError:
        # The caller must not treat the session as holding a partially applied
        # update, so the failed unit of work is discarded before re-raising. The
        # log line carries the exam id and a fixed reason only: no SQL, no bound
        # parameters, no driver message.
        db.rollback()
        logger.warning("exam_update_failed exam_id=%s reason=database_error", exam_id)
        raise

    logger.info(
        "exam_updated exam_id=%s fields=%s",
        exam_id,
        ",".join(sorted(updates)),
    )
    return exam
