"""Read-only assessment retention eligibility evaluation (Issue #190).

This service decides *when* exam data may become eligible for retention
processing. It never deletes, anonymizes, or modifies data, and it does not
implement a scheduled worker.

Policy status
-------------
The 90-day period is an assumption from the original PRD that still requires
business approval. It is therefore configurable through ``RETENTION_DAYS``
rather than being hard-coded into an irreversible policy. The default of 90
preserves the current Issue #190 contract until the business decision is made.
Configuration is not permission to silently change an approved policy.

Reference timestamp
-------------------
``Exam.available_until`` is the single authoritative retention clock. Invitation
expiry, exam creation/publication, and individual attempt timestamps are never
used to calculate the deadline.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import os
from typing import Any, Mapping

from sqlalchemy import exists, select
from sqlalchemy.orm import Session, selectinload

from app.models.assessment_retention_processing import (
    AssessmentRetentionProcessing,
    RetentionProcessingStatus,
)
from app.models.exam import Exam

DEFAULT_RETENTION_DAYS = 90
RETENTION_DAYS_ENV = "RETENTION_DAYS"
DEFAULT_BATCH_SIZE = 100


class InvalidRetentionTimestampError(ValueError):
    """The exam has no usable ``available_until`` value."""


class RetentionEligibility(str, Enum):
    """The four eligibility states required by Issue #190."""

    NOT_ELAPSED = "Not Elapsed"
    ELIGIBLE = "Eligible"
    ALREADY_PROCESSED = "Already Processed"
    INDETERMINATE = "Indeterminate"


@dataclass(frozen=True)
class ExamEligibility:
    """A deterministic, read-only eligibility decision for one exam."""

    exam_id: int
    status: RetentionEligibility
    available_until: datetime | None
    retention_deadline: datetime | None


def load_retention_days(environ: Mapping[str, str] | None = None) -> int:
    """Read the configurable retention window, defaulting to the 90-day assumption.

    Invalid or non-positive values are rejected rather than silently falling
    back, so a misconfigured deployment cannot shorten the retention period.
    """

    source = os.environ if environ is None else environ
    raw = source.get(RETENTION_DAYS_ENV)
    if raw is None or not str(raw).strip():
        return DEFAULT_RETENTION_DAYS
    try:
        days = int(str(raw).strip())
    except ValueError:
        raise ValueError(f"{RETENTION_DAYS_ENV} must be a positive integer") from None
    if days <= 0:
        raise ValueError(f"{RETENTION_DAYS_ENV} must be a positive integer")
    return days


def _as_utc(value: datetime) -> datetime:
    """Normalize a stored timestamp to UTC for comparison.

    SQLite drops ``tzinfo`` on round-trip while PostgreSQL preserves it. A
    naive stored value is interpreted as UTC, matching the convention already
    used by the invitation validation service.
    """

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def retention_deadline(
    available_until: datetime | None,
    *,
    retention_days: int | None = None,
) -> datetime:
    """Return ``available_until`` plus the configured retention window.

    Raises ``InvalidRetentionTimestampError`` for a missing or non-datetime
    value. Naive datetimes are interpreted as UTC for consistent comparison.
    """

    if not isinstance(available_until, datetime):
        raise InvalidRetentionTimestampError("Exam available_until is missing or invalid")

    days = retention_days if retention_days is not None else load_retention_days()
    if not isinstance(days, int) or isinstance(days, bool) or days <= 0:
        raise ValueError("retention_days must be a positive integer")

    return _as_utc(available_until) + timedelta(days=days)


def classify_retention_eligibility(
    exam: Any,
    *,
    now: datetime | None = None,
    retention_days: int | None = None,
) -> ExamEligibility:
    """Classify one exam without reading any timestamp other than available_until.

    ``exam`` may be an ORM ``Exam`` or a lightweight object exposing ``id``,
    ``available_until``, and optionally ``retention_processing``. The optional
    processing record is consulted only to detect a completed retention run;
    it never changes the deadline itself.
    """

    exam_id = getattr(exam, "id", None)
    if exam_id is None:
        raise ValueError("Exam has no identifier")

    try:
        deadline = retention_deadline(
            getattr(exam, "available_until", None),
            retention_days=retention_days,
        )
    except InvalidRetentionTimestampError:
        return ExamEligibility(
            exam_id=exam_id,
            status=RetentionEligibility.INDETERMINATE,
            available_until=None,
            retention_deadline=None,
        )

    processing = getattr(exam, "retention_processing", None)
    if processing is not None and getattr(processing, "status", None) == RetentionProcessingStatus.COMPLETED:
        return ExamEligibility(
            exam_id=exam_id,
            status=RetentionEligibility.ALREADY_PROCESSED,
            available_until=_as_utc(exam.available_until),
            retention_deadline=deadline,
        )

    current = _as_utc(now) if now is not None else _utc_now()
    status = (
        RetentionEligibility.ELIGIBLE
        if current >= deadline
        else RetentionEligibility.NOT_ELAPSED
    )
    return ExamEligibility(
        exam_id=exam_id,
        status=status,
        available_until=_as_utc(exam.available_until),
        retention_deadline=deadline,
    )


def classify_exams(
    db: Session,
    *,
    now: datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    retention_days: int | None = None,
) -> list[ExamEligibility]:
    """Classify exams in a deterministic ``exam.id`` order.

    The batch size bounds both the SQL result set and the returned decisions,
    making the method suitable for repeated scheduled polls.
    """

    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size <= 0:
        raise ValueError("batch_size must be a positive integer")

    days = retention_days if retention_days is not None else load_retention_days()
    if not isinstance(days, int) or isinstance(days, bool) or days <= 0:
        raise ValueError("retention_days must be a positive integer")

    exams = db.scalars(
        select(Exam)
        .options(selectinload(Exam.retention_processing))
        .order_by(Exam.id)
        .limit(batch_size)
    ).all()
    return [
        classify_retention_eligibility(exam, now=now, retention_days=days)
        for exam in exams
    ]


def find_eligible_exams(
    db: Session,
    *,
    now: datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    retention_days: int | None = None,
) -> list[ExamEligibility]:
    """Return only exams ready for retention processing, in a bounded batch.

    Both the eligibility cutoff and the completed-processing exclusion are
    applied in SQL before ``LIMIT``, so neither a not-yet-due exam nor an
    already-completed exam can starve eligible exams with higher IDs. The
    cutoff uses only ``Exam.available_until`` and a UTC-normalized ``now``.
    Python-side classification remains the final safety check.
    """

    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size <= 0:
        raise ValueError("batch_size must be a positive integer")

    days = retention_days if retention_days is not None else load_retention_days()
    if not isinstance(days, int) or isinstance(days, bool) or days <= 0:
        raise ValueError("retention_days must be a positive integer")

    current = _as_utc(now) if now is not None else _utc_now()
    cutoff = current - timedelta(days=days)

    # Correlated NOT EXISTS avoids duplicate exam rows and keeps exams with no
    # processing record. Only a COMPLETED record suppresses eligibility; other
    # states remain eligible for processing or retry.
    completed_exists = exists(
        select(AssessmentRetentionProcessing.id).where(
            AssessmentRetentionProcessing.exam_id == Exam.id,
            AssessmentRetentionProcessing.status == RetentionProcessingStatus.COMPLETED,
        )
    )

    exams = db.scalars(
        select(Exam)
        .options(selectinload(Exam.retention_processing))
        .where(Exam.available_until <= cutoff)
        .where(~completed_exists)
        .order_by(Exam.id)
        .limit(batch_size)
    ).all()

    results = [
        classify_retention_eligibility(
            exam, now=current, retention_days=days
        )
        for exam in exams
    ]
    return [
        item
        for item in results
        if item.status is RetentionEligibility.ELIGIBLE
    ]
