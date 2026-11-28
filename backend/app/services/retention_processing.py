"""Persistent retention-processing state management (Issue #192).

This module owns *state*, not deletion. It provides database-backed exclusive
claims, leases, heartbeats, valid state transitions, safe failure diagnostics,
and resume-from-stage bookkeeping for assessment retention processing. It does
not delete data, implement a scheduler, expose an endpoint, or duplicate the
Issue #191 purge implementation.

Design summary
--------------
Ownership token
    A claim is identified by a random UUID4 hex token stored in ``lease_owner``.
    A hostname or process ID is never sufficient on its own: two processes on
    two hosts can share a hostname, and a PID is reused. The token is generated
    per claim attempt and must be presented for every subsequent state change.

Atomic claim
    Claiming is a conditional ``UPDATE`` whose ``WHERE`` clause requires the
    row to be unowned or to have an expired lease. The database decides the
    winner, so two workers cannot both observe success. On PostgreSQL the
    candidate row is additionally selected with ``FOR UPDATE SKIP LOCKED`` so
    concurrent workers walk past each other instead of blocking.

Lease and heartbeat
    Every claim carries ``lease_expires_at``. A heartbeat extends the lease only
    while the caller still owns it and the lease has not already expired. An
    expired lease is reclaimable by another worker, which replaces the token and
    permanently invalidates the previous owner.

Transaction boundaries
    No function here commits or rolls back. Each function issues its own SQL and
    leaves transaction control to the caller, matching the project convention
    used by the eligibility and purge services. Callers should commit after a
    successful claim so the ownership is durable before destructive work starts.

Resume semantics
    ``PURGE_STAGES`` mirrors the stage order actually implemented by
    ``app.services.retention_purge``. ``last_successful_stage`` only ever moves
    forward, and ``next_stage`` tells a resumed worker where to continue.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import re
import uuid
from typing import Any, Mapping

from sqlalchemy import func, null, or_, select, update
from sqlalchemy.orm import Session

from app.models.assessment_retention_processing import (
    AssessmentRetentionProcessing,
    RetentionProcessingStatus,
)
from app.models.exam import Exam
from app.services.retention_purge import (
    PURGE_STAGES,
    PurgeResult,
    PurgeStatus,
    purge_exam_data,
)
from app.storage.storage_interface import ObjectStorage

DEFAULT_LEASE_SECONDS = 300
MAX_CLAIM_ATTEMPTS = 5

_STAGE_INDEX = {stage: index for index, stage in enumerate(PURGE_STAGES)}

# Failure categories are a closed set so diagnostics stay operational and
# bounded rather than free-form exception text.
class FailureCategory(str, Enum):
    """Safe, non-sensitive failure classifications."""

    STORAGE_UNAVAILABLE = "Storage Unavailable"
    STORAGE_DELETION_FAILED = "Storage Deletion Failed"
    DATABASE_ERROR = "Database Error"
    ELIGIBILITY_INDETERMINATE = "Eligibility Indeterminate"
    LEASE_EXPIRED = "Lease Expired"
    UNEXPECTED_ERROR = "Unexpected Error"


class RetentionProcessingError(Exception):
    """Base class for retention state-management failures."""


class InvalidStageError(RetentionProcessingError):
    """A stage name is not part of the canonical purge stage sequence."""


class InvalidTransitionError(RetentionProcessingError):
    """A requested state change is not allowed from the current state."""


class SensitiveDiagnosticError(RetentionProcessingError):
    """Diagnostics contained a value that must never be persisted."""


class ClaimNotOwnedError(RetentionProcessingError):
    """The supplied claim is no longer the valid owner of the record.

    Raised before any destructive work so a worker whose lease expired or was
    replaced cannot delete data or call storage.
    """


@dataclass(frozen=True)
class ProcessingClaim:
    """A durable, verifiable claim held by one worker for one exam."""

    processing_id: int
    exam_id: int
    owner_token: str
    lease_expires_at: datetime
    attempt_count: int
    last_successful_stage: str | None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Normalize a timestamp to UTC, treating naive values as UTC.

    Matches the convention in ``retention_eligibility`` so SQLite round-trips
    and PostgreSQL ``timestamptz`` values compare consistently.
    """

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def new_owner_token() -> str:
    """Return a fresh, unguessable ownership token for one claim."""

    return uuid.uuid4().hex


def _validate_stage(stage: str) -> str:
    if stage not in _STAGE_INDEX:
        raise InvalidStageError(
            f"Unknown purge stage {stage!r}; expected one of {PURGE_STAGES}"
        )
    return stage


def _validate_lease_seconds(lease_seconds: int) -> int:
    if not isinstance(lease_seconds, int) or isinstance(lease_seconds, bool) or lease_seconds <= 0:
        raise ValueError("lease_seconds must be a positive integer")
    return lease_seconds


# --- Failure diagnostics ----------------------------------------------------

_MAX_DIAGNOSTIC_KEYS = 12
_MAX_DIAGNOSTIC_STRING = 200

# Keys whose values could carry personal data or secrets are never persisted.
_FORBIDDEN_KEY_PATTERN = re.compile(
    r"name|email|e-mail|phone|mobile|contact|address|answer|question|option|"
    r"recording|token|secret|password|credential|payload|body|content|"
    r"first|last|national|ssn|passport",
    re.IGNORECASE,
)

# Values that look like contact details or credentials are rejected outright.
_SENSITIVE_VALUE_PATTERNS = (
    re.compile(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}"),          # email address
    re.compile(r"\+?\d[\d\s().-]{7,}\d"),                   # phone-like number
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}"),                   # JWT-like token
    re.compile(r"(?i)bearer\s+\S+"),                        # bearer credential
)


def _looks_sensitive(value: str) -> bool:
    return any(pattern.search(value) for pattern in _SENSITIVE_VALUE_PATTERNS)


def sanitize_diagnostics(diagnostics: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return bounded, non-sensitive diagnostics or raise.

    Only scalar values are accepted. Keys and string values that resemble
    personal data, question content, recording content, or credentials are
    rejected with ``SensitiveDiagnosticError`` rather than silently dropped, so
    a caller cannot believe it persisted information that was discarded.
    """

    if diagnostics is None:
        return None
    if not isinstance(diagnostics, Mapping):
        raise SensitiveDiagnosticError("Diagnostics must be a mapping of scalar values")
    if len(diagnostics) > _MAX_DIAGNOSTIC_KEYS:
        raise SensitiveDiagnosticError(
            f"Diagnostics may contain at most {_MAX_DIAGNOSTIC_KEYS} entries"
        )

    clean: dict[str, Any] = {}
    for key, value in diagnostics.items():
        if not isinstance(key, str) or not key.strip():
            raise SensitiveDiagnosticError("Diagnostic keys must be non-empty strings")
        if _FORBIDDEN_KEY_PATTERN.search(key):
            raise SensitiveDiagnosticError(
                f"Diagnostic key {key!r} is not permitted in persisted diagnostics"
            )
        if isinstance(value, bool) or isinstance(value, int):
            clean[key] = value
        elif isinstance(value, float):
            clean[key] = value
        elif isinstance(value, str):
            if _looks_sensitive(value):
                raise SensitiveDiagnosticError(
                    f"Diagnostic value for {key!r} looks like sensitive data"
                )
            if len(value) > _MAX_DIAGNOSTIC_STRING:
                raise SensitiveDiagnosticError(
                    f"Diagnostic value for {key!r} exceeds {_MAX_DIAGNOSTIC_STRING} characters"
                )
            clean[key] = value
        elif value is None:
            clean[key] = None
        else:
            raise SensitiveDiagnosticError(
                f"Diagnostic value for {key!r} must be a scalar, not {type(value).__name__}"
            )
    return clean


# --- Stage sequencing -------------------------------------------------------

def next_stage(last_successful_stage: str | None) -> str | None:
    """Return the stage a resumed worker should execute next.

    ``None`` means every stage is already recorded as complete.
    """

    if last_successful_stage is None:
        return PURGE_STAGES[0]
    _validate_stage(last_successful_stage)
    index = _STAGE_INDEX[last_successful_stage]
    if index + 1 >= len(PURGE_STAGES):
        return None
    return PURGE_STAGES[index + 1]


def completed_stages(last_successful_stage: str | None) -> tuple[str, ...]:
    """Return the ordered stages already completed for a record."""

    if last_successful_stage is None:
        return ()
    _validate_stage(last_successful_stage)
    return PURGE_STAGES[: _STAGE_INDEX[last_successful_stage] + 1]


# --- Record creation --------------------------------------------------------

def ensure_processing_record(db: Session, exam_id: int) -> AssessmentRetentionProcessing:
    """Return the single processing record for ``exam_id``, creating Pending.

    Uniqueness is enforced by the database (``exam_id`` is unique), so a race
    between two creators resolves to one row. This function does not commit.
    """

    existing = db.scalar(
        select(AssessmentRetentionProcessing).where(
            AssessmentRetentionProcessing.exam_id == exam_id
        )
    )
    if existing is not None:
        return existing

    if db.get(Exam, exam_id) is None:
        raise RetentionProcessingError(f"Exam {exam_id} does not exist")

    record = AssessmentRetentionProcessing(
        exam_id=exam_id,
        status=RetentionProcessingStatus.PENDING,
        attempt_count=0,
    )
    db.add(record)
    db.flush()
    return record


# --- Claiming ---------------------------------------------------------------

def _claimable_predicate(now: datetime):
    """Rows a worker may take: unowned, or owned under an expired lease."""

    return or_(
        AssessmentRetentionProcessing.lease_owner.is_(None),
        AssessmentRetentionProcessing.lease_expires_at.is_(None),
        AssessmentRetentionProcessing.lease_expires_at <= now,
    )


def _claimable_statuses():
    """Completed records are never claimable again."""

    return (
        RetentionProcessingStatus.PENDING,
        RetentionProcessingStatus.IN_PROGRESS,
        RetentionProcessingStatus.FAILED,
    )


def _apply_claim(
    db: Session,
    *,
    processing_id: int,
    owner_token: str,
    now: datetime,
    lease_seconds: int,
) -> bool:
    """Atomically take ownership of one row; return whether this caller won."""

    lease_expires_at = now + timedelta(seconds=lease_seconds)

    # A single statement keeps every status-consistency rule satisfied at once:
    # In Progress requires a start timestamp, a lease, and a heartbeat, and the
    # CHECK constraint is evaluated per row, so a two-step claim would fail.
    # The WHERE clause carries the whole ownership decision, so the database
    # arbitrates concurrent claims and a stale owner cannot re-enter.
    result = db.execute(
        update(AssessmentRetentionProcessing)
        .where(AssessmentRetentionProcessing.id == processing_id)
        .where(AssessmentRetentionProcessing.status.in_(_claimable_statuses()))
        .where(_claimable_predicate(now))
        .values(
            status=RetentionProcessingStatus.IN_PROGRESS,
            attempt_count=AssessmentRetentionProcessing.attempt_count + 1,
            processing_started_at=func.coalesce(
                AssessmentRetentionProcessing.processing_started_at, now
            ),
            processing_completed_at=None,
            failure_category=None,
            failure_diagnostics=null(),
            lease_owner=owner_token,
            lease_expires_at=lease_expires_at,
            heartbeat_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount)


def _claim_from_row(
    db: Session,
    row: AssessmentRetentionProcessing,
    *,
    owner_token: str,
    now: datetime,
    lease_seconds: int,
) -> ProcessingClaim | None:
    if not _apply_claim(
        db,
        processing_id=row.id,
        owner_token=owner_token,
        now=now,
        lease_seconds=lease_seconds,
    ):
        return None

    refreshed = db.get(AssessmentRetentionProcessing, row.id)
    if refreshed is None:
        return None
    # The claim was applied with synchronize_session=False, so the identity map
    # still holds pre-update values. Refresh to read the persisted state.
    db.refresh(refreshed)
    return ProcessingClaim(
        processing_id=refreshed.id,
        exam_id=refreshed.exam_id,
        owner_token=owner_token,
        lease_expires_at=now + timedelta(seconds=lease_seconds),
        attempt_count=refreshed.attempt_count,
        last_successful_stage=refreshed.last_successful_stage,
    )


def claim_exam(
    db: Session,
    exam_id: int,
    *,
    owner_token: str | None = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    now: datetime | None = None,
) -> ProcessingClaim | None:
    """Claim one specific exam, or return ``None`` if it cannot be claimed.

    Returns ``None`` when the exam has no processing record, is already
    completed, or is validly owned by another worker.
    """

    _validate_lease_seconds(lease_seconds)
    current = _as_utc(now) if now is not None else _utc_now()
    token = owner_token or new_owner_token()

    row = db.scalar(
        select(AssessmentRetentionProcessing).where(
            AssessmentRetentionProcessing.exam_id == exam_id
        )
    )
    if row is None:
        return None
    return _claim_from_row(
        db, row, owner_token=token, now=current, lease_seconds=lease_seconds
    )


def claim_next_exam(
    db: Session,
    *,
    owner_token: str | None = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    now: datetime | None = None,
    max_attempts: int = MAX_CLAIM_ATTEMPTS,
) -> ProcessingClaim | None:
    """Claim the lowest-id claimable exam, or return ``None``.

    On PostgreSQL the candidate row is selected with ``FOR UPDATE SKIP LOCKED``
    so concurrent workers do not block on each other. The subsequent conditional
    update is what actually grants ownership, so the lock is an optimization and
    the correctness guarantee holds on every backend.
    """

    _validate_lease_seconds(lease_seconds)
    current = _as_utc(now) if now is not None else _utc_now()
    token = owner_token or new_owner_token()

    for _ in range(max(1, max_attempts)):
        stmt = (
            select(AssessmentRetentionProcessing)
            .where(AssessmentRetentionProcessing.status.in_(_claimable_statuses()))
            .where(_claimable_predicate(current))
            .order_by(AssessmentRetentionProcessing.id)
            .limit(1)
        )
        if db.get_bind().dialect.name == "postgresql":
            stmt = stmt.with_for_update(skip_locked=True)

        row = db.scalar(stmt)
        if row is None:
            return None

        claim = _claim_from_row(
            db, row, owner_token=token, now=current, lease_seconds=lease_seconds
        )
        if claim is not None:
            return claim
        # Another worker won this row between selection and update; try again.
    return None


# --- Ownership-guarded transitions -----------------------------------------

def _owned_update(
    db: Session,
    claim: ProcessingClaim,
    *,
    now: datetime,
    values: Mapping[str, Any],
    require_unexpired: bool = True,
) -> bool:
    """Apply ``values`` only if ``claim`` still owns a valid lease."""

    stmt = (
        update(AssessmentRetentionProcessing)
        .where(AssessmentRetentionProcessing.id == claim.processing_id)
        .where(AssessmentRetentionProcessing.lease_owner == claim.owner_token)
        .where(AssessmentRetentionProcessing.status == RetentionProcessingStatus.IN_PROGRESS)
    )
    if require_unexpired:
        stmt = stmt.where(AssessmentRetentionProcessing.lease_expires_at > now)

    result = db.execute(
        stmt.values(**values).execution_options(synchronize_session=False)
    )
    return bool(result.rowcount)


def heartbeat_claim(
    db: Session,
    claim: ProcessingClaim,
    *,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    now: datetime | None = None,
) -> bool:
    """Extend a lease the caller still owns.

    Returns ``False`` when ownership was replaced or the lease already expired,
    so a stale worker cannot resurrect its claim.
    """

    _validate_lease_seconds(lease_seconds)
    current = _as_utc(now) if now is not None else _utc_now()
    return _owned_update(
        db,
        claim,
        now=current,
        values={
            "heartbeat_at": current,
            "lease_expires_at": current + timedelta(seconds=lease_seconds),
        },
    )


def record_stage_completed(
    db: Session,
    claim: ProcessingClaim,
    stage: str,
    *,
    now: datetime | None = None,
) -> bool:
    """Persist a successfully completed stage.

    The stage may only move forward. Re-recording the current stage is a no-op
    success; moving backwards raises ``InvalidStageError``. Returns ``False``
    when the caller no longer owns a valid lease.
    """

    _validate_stage(stage)
    current = _as_utc(now) if now is not None else _utc_now()

    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    if record is None:
        return False
    existing = record.last_successful_stage
    if existing is not None:
        _validate_stage(existing)
        if _STAGE_INDEX[stage] < _STAGE_INDEX[existing]:
            raise InvalidStageError(
                f"Cannot move last_successful_stage backwards from {existing!r} to {stage!r}"
            )
        if _STAGE_INDEX[stage] == _STAGE_INDEX[existing]:
            return True

    return _owned_update(
        db,
        claim,
        now=current,
        values={"last_successful_stage": stage, "heartbeat_at": current},
    )


def complete_processing(
    db: Session,
    claim: ProcessingClaim,
    *,
    now: datetime | None = None,
) -> bool:
    """Mark the exam Completed and release the lease.

    Completed records are never claimable again, which is what stops a later
    worker from scheduling a second purge.
    """

    current = _as_utc(now) if now is not None else _utc_now()
    return _owned_update(
        db,
        claim,
        now=current,
        values={
            "status": RetentionProcessingStatus.COMPLETED,
            "processing_completed_at": current,
            "failure_category": None,
            "failure_diagnostics": null(),
            "lease_owner": None,
            "lease_expires_at": None,
            "heartbeat_at": None,
        },
    )


def fail_processing(
    db: Session,
    claim: ProcessingClaim,
    *,
    category: FailureCategory | str,
    diagnostics: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> bool:
    """Mark the exam Failed with a safe category and bounded diagnostics.

    ``last_successful_stage`` is preserved so a controlled retry resumes from
    the correct stage. Diagnostics are sanitized before they reach the database.
    """

    current = _as_utc(now) if now is not None else _utc_now()
    category_value = category.value if isinstance(category, FailureCategory) else str(category)
    if not category_value.strip() or len(category_value) > 100:
        raise RetentionProcessingError("failure category must be 1-100 characters")
    clean = sanitize_diagnostics(diagnostics)

    return _owned_update(
        db,
        claim,
        now=current,
        values={
            "status": RetentionProcessingStatus.FAILED,
            "processing_completed_at": current,
            "failure_category": category_value,
            "failure_diagnostics": clean,
            "lease_owner": None,
            "lease_expires_at": None,
            "heartbeat_at": None,
        },
    )


def release_claim(
    db: Session,
    claim: ProcessingClaim,
    *,
    now: datetime | None = None,
) -> bool:
    """Voluntarily give up a claim, leaving the record retryable as Failed.

    Releasing is recorded as a failure with category ``Lease Expired`` so the
    record is explicitly retryable and the completed stages are preserved.
    """

    return fail_processing(
        db, claim, category=FailureCategory.LEASE_EXPIRED, now=now
    )


def recover_expired_claims(
    db: Session,
    *,
    now: datetime | None = None,
) -> int:
    """Convert stale In Progress rows into explicit, retryable failures.

    A worker that crashed leaves an expired lease. This makes that state
    visible and retryable instead of silently stale. Claiming an expired lease
    directly is also supported, so this helper is optional bookkeeping.
    """

    current = _as_utc(now) if now is not None else _utc_now()
    result = db.execute(
        update(AssessmentRetentionProcessing)
        .where(AssessmentRetentionProcessing.status == RetentionProcessingStatus.IN_PROGRESS)
        .where(AssessmentRetentionProcessing.lease_expires_at.is_not(None))
        .where(AssessmentRetentionProcessing.lease_expires_at <= current)
        .values(
            status=RetentionProcessingStatus.FAILED,
            processing_completed_at=current,
            failure_category=FailureCategory.LEASE_EXPIRED.value,
            failure_diagnostics=null(),
            lease_owner=None,
            lease_expires_at=None,
            heartbeat_at=None,
        )
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)


# --- Ownership fence and stage execution -----------------------------------

def lock_claim(
    db: Session,
    claim: ProcessingClaim,
    *,
    now: datetime | None = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> AssessmentRetentionProcessing:
    """Lock the processing row and prove ``claim`` may start a stage.

    The row lock is the ownership fence for destructive work. It is held for
    the remainder of the caller's transaction, so a competing worker cannot
    reclaim the record and start a conflicting stage while this one runs.

    Three checks are made while the lock is held, before any destructive work:

    * The record must still exist.
    * Ownership (``lease_owner``) must still match. A replaced claim is
      rejected here, before any deletion or storage call.
    * The lease must be unexpired at this moment. A worker whose lease lapsed
      before it acquired the lock is rejected rather than allowed to resurrect
      the claim, matching ``heartbeat_claim`` and ``_owned_update``.

    Expiry is checked **only** at stage entry. A stage that starts under a valid
    lease keeps the right to persist its own success even if the wall clock
    passes ``lease_expires_at`` while the lock is held: reclaiming an expired
    lease requires the same row lock, so it cannot happen mid-stage.

    ``lease_seconds`` is the duration granted to the refreshed lease, so a
    caller that asked for a long lease gets one.

    Raises ``ClaimNotOwnedError`` when the claim is no longer valid.
    """

    _validate_lease_seconds(lease_seconds)
    current = _as_utc(now) if now is not None else _utc_now()
    stmt = (
        select(AssessmentRetentionProcessing)
        .where(AssessmentRetentionProcessing.id == claim.processing_id)
        .with_for_update()
    )
    record = db.scalar(stmt)
    if record is None:
        raise ClaimNotOwnedError(
            f"Retention processing record {claim.processing_id} no longer exists"
        )
    if record.lease_owner != claim.owner_token:
        raise ClaimNotOwnedError(
            "Claim is no longer the valid owner of this retention processing record"
        )
    if record.status is not RetentionProcessingStatus.IN_PROGRESS:
        raise ClaimNotOwnedError(
            f"Retention processing record is {record.status.value}, not In Progress"
        )
    if record.lease_expires_at is None or _as_utc(record.lease_expires_at) <= current:
        # Rejected before the refresh below, so an expired claim cannot renew
        # itself and cannot reach a purge stage.
        raise ClaimNotOwnedError(
            "Lease expired before this stage started; the claim must be reacquired"
        )

    # Refresh the lease while the lock is held so the record cannot be
    # reclaimed before the caller commits this transaction.
    record.heartbeat_at = current
    record.lease_expires_at = current + timedelta(seconds=lease_seconds)
    return record


def execute_next_stage(
    db: Session,
    claim: ProcessingClaim,
    *,
    storage: ObjectStorage,
    now: datetime | None = None,
    retention_days: int | None = None,
    environ: Mapping[str, str] | None = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> PurgeResult:
    """Execute exactly one pending purge stage under a fenced claim.

    Contract
    --------
    The caller owns the transaction and must keep it open for the whole call,
    then commit once the returned result reports success. The row lock taken by
    ``lock_claim`` is what makes the stage exclusive; committing releases it.

    Order of operations, which is what makes resumption safe:

    1. Lock the processing row and verify ownership (fence).
    2. Read ``last_successful_stage`` to choose the next stage.
    3. Run only that stage through ``purge_exam_data``.
    4. Persist the stage as completed **only** if it actually succeeded.

    A failed stage leaves ``last_successful_stage`` untouched, so a retry
    re-runs that same stage. Completed stages are never re-executed, and a
    resumed worker therefore continues exactly where the previous one stopped.

    Returns the ``PurgeResult`` for the executed stage. When every stage is
    already complete, returns a successful result with no stages completed.
    """

    _validate_lease_seconds(lease_seconds)
    current = _as_utc(now) if now is not None else _utc_now()

    record = lock_claim(db, claim, now=current, lease_seconds=lease_seconds)

    stage = next_stage(record.last_successful_stage)
    if stage is None:
        return PurgeResult(
            exam_id=record.exam_id,
            status=PurgeStatus.PURGED,
            reason="All purge stages are already complete",
            stages_completed=(),
        )

    result = purge_exam_data(
        db,
        record.exam_id,
        storage=storage,
        now=current,
        retention_days=retention_days,
        environ=environ,
        stages=(stage,),
    )

    if result.succeeded and stage in result.stages_completed:
        record.last_successful_stage = stage
        db.flush()

    return result


def run_purge_until_complete(
    db: Session,
    claim: ProcessingClaim,
    *,
    storage: ObjectStorage,
    now: datetime | None = None,
    retention_days: int | None = None,
    environ: Mapping[str, str] | None = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> tuple[PurgeResult, ...]:
    """Execute pending stages one at a time until one fails or all are done.

    Each stage is committed by the caller's transaction boundary. This helper
    does not commit; a caller that wants per-stage durability should call
    ``execute_next_stage`` in a loop and commit between iterations.

    Stops at the first stage that does not succeed, leaving the record
    retryable at that stage. Marks the record Completed when every stage is done.
    """

    results: list[PurgeResult] = []
    while True:
        result = execute_next_stage(
            db,
            claim,
            storage=storage,
            now=now,
            retention_days=retention_days,
            environ=environ,
            lease_seconds=lease_seconds,
        )
        results.append(result)
        if not result.succeeded:
            return tuple(results)

        record = db.get(AssessmentRetentionProcessing, claim.processing_id)
        if record is None:
            return tuple(results)
        if next_stage(record.last_successful_stage) is None:
            complete_processing(db, claim, now=now)
            return tuple(results)
