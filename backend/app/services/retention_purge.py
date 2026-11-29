"""Read-only-policy-gated retention purge service (Issue #191).

This service removes only the exam-specific personal and operational data that
Issue #191 explicitly authorizes, while preserving minimal assessment records,
the global Candidate row, exam question content, invitations, and processing
state. It never deletes an Exam, Candidate, ExamInvitation, question, option,
or ``AssessmentRetentionProcessing`` row.

Policy status
-------------
The original PRD treats the 90-day window as an assumption requiring business
approval; Issue #190/#191 describe it as fixed policy. That conflict is *not*
resolved here. Purge execution is therefore fail-closed: it does nothing unless
the deployment environment explicitly enables and approves the policy (see
``load_purge_policy``). There is no caller-supplied approval object and no
alternate path around that gate. Setting the environment flags is a technical
precondition only; it does not itself constitute business approval of the
retention policy. This module has no scheduler, worker, endpoint, or startup
trigger, so it never deletes anything automatically.

Transaction responsibility
--------------------------
This service never commits or rolls back. The caller owns the transaction.
Storage objects are deleted through the injected ``ObjectStorage`` before the
matching metadata row is removed, and a genuine storage failure keeps that
metadata row so it can be retried. Because storage deletion is idempotent, a
caller that rolls back after a partial failure can safely invoke the service
again.

Issue #192 owns persistent processing state, leases, claims, retries, and
stage resumption. This module neither reads nor writes those transitions beyond
the eligibility service's read-only ``ALREADY_PROCESSED`` classification.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import os
from typing import Mapping, Sequence

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt
from app.models.attempt_event import AttemptEvent
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.candidate import Candidate
from app.models.candidate_answer import CandidateAnswer
from app.models.candidate_consent import CandidateConsent
from app.models.exam import Exam
from app.models.exam_invitation import ExamInvitation
from app.models.recording_metadata import RecordingMetadata
from app.services.candidate_identity import anonymize_candidate
from app.services.retention_eligibility import (
    RetentionEligibility,
    classify_retention_eligibility,
    load_retention_days,
)
from app.storage.storage_interface import (
    ObjectStorage,
    StorageDeletionError,
    validate_storage_reference,
)

PURGE_ENABLED_ENV = "RETENTION_PURGE_ENABLED"
PURGE_POLICY_APPROVED_ENV = "RETENTION_POLICY_APPROVED"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

# The single canonical purge stage sequence. Issue #192 imports this tuple
# rather than keeping its own copy, so the two cannot drift apart.
PURGE_STAGES: tuple[str, ...] = (
    "candidate_answers",
    "attempt_question_orders",
    "attempt_events",
    "recording_objects",
    "recording_metadata",
    "candidate_consents",
    "candidate_anonymization",
)

_STAGE_INDEX = {name: index for index, name in enumerate(PURGE_STAGES)}


def resolve_stage_selection(stages: Sequence[str] | None) -> tuple[str, ...]:
    """Validate a requested stage selection and return it in canonical order.

    ``None`` selects every stage, preserving the original Issue #191 behavior.
    An explicit selection must be a non-empty, contiguous run of the canonical
    order: skipping a stage would let a caller delete metadata whose objects
    were never removed, or anonymize identity before the purge stages ran.
    """

    if stages is None:
        return PURGE_STAGES
    if isinstance(stages, str):
        raise ValueError("stages must be a sequence of stage names, not a string")

    selected = tuple(stages)
    if not selected:
        raise ValueError("stages must not be empty")

    indices: list[int] = []
    for name in selected:
        if name not in _STAGE_INDEX:
            raise ValueError(
                f"Unknown purge stage {name!r}; expected one of {PURGE_STAGES}"
            )
        indices.append(_STAGE_INDEX[name])

    expected = list(range(indices[0], indices[0] + len(indices)))
    if indices != expected:
        raise ValueError(
            "stages must be a contiguous run in canonical order "
            f"{PURGE_STAGES}; got {selected}"
        )
    return selected


class PurgeStatus(str, Enum):
    """Outcome of one purge invocation."""

    PURGED = "Purged"
    REJECTED = "Rejected"
    POLICY_DISABLED = "Policy Disabled"
    STORAGE_FAILED = "Storage Failed"


@dataclass(frozen=True)
class PurgePolicy:
    """Explicit opt-in proving the retention policy was enabled and approved."""

    enabled: bool = False
    policy_approved: bool = False

    @property
    def allows_purge(self) -> bool:
        return self.enabled and self.policy_approved


def load_purge_policy(environ: Mapping[str, str] | None = None) -> PurgePolicy:
    """Read the fail-closed purge gate from configuration.

    Both flags must be explicitly truthy. Missing or malformed values disable
    purging, so an unapproved deployment cannot delete data by default.
    """

    source = os.environ if environ is None else environ

    def _flag(name: str) -> bool:
        return str(source.get(name, "")).strip().casefold() in _TRUTHY

    return PurgePolicy(
        enabled=_flag(PURGE_ENABLED_ENV),
        policy_approved=_flag(PURGE_POLICY_APPROVED_ENV),
    )


@dataclass(frozen=True)
class StorageFailure:
    """A safe, non-sensitive description of one failed object deletion."""

    reference: str
    error_type: str
    message: str


@dataclass(frozen=True)
class PurgeResult:
    """Structured, deterministic outcome of one purge invocation."""

    exam_id: int
    status: PurgeStatus
    reason: str | None = None
    stages_completed: tuple[str, ...] = ()
    deletion_counts: dict[str, int] = field(default_factory=dict)
    storage_failures: tuple[StorageFailure, ...] = ()
    candidate_anonymized: tuple[int, ...] = ()
    candidates_preserved: tuple[int, ...] = ()
    retryable: bool = False

    @property
    def succeeded(self) -> bool:
        return self.status is PurgeStatus.PURGED


def _validate_retention_days(retention_days: int | None) -> int:
    days = retention_days if retention_days is not None else load_retention_days()
    if not isinstance(days, int) or isinstance(days, bool) or days <= 0:
        raise ValueError("retention_days must be a positive integer")
    return days


def _attempt_ids(db: Session, exam_id: int):
    """Subquery of attempt IDs belonging only to the target exam."""

    return select(AssessmentAttempt.id).where(AssessmentAttempt.exam_id == exam_id)


def _invitation_ids(db: Session, exam_id: int):
    """Subquery of invitation IDs belonging only to the target exam."""

    return select(ExamInvitation.id).where(ExamInvitation.exam_id == exam_id)


def _bulk_delete(db: Session, model, condition) -> int:
    """Execute a bulk delete and return the affected row count."""

    result = db.execute(
        delete(model).where(condition).execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)


def _delete_recording_objects(
    db: Session, attempt_ids, storage: ObjectStorage
) -> tuple[list[int], list[StorageFailure]]:
    """Delete recording objects and return metadata IDs safe to remove.

    Storage deletion is idempotent: an object that is already absent counts as
    success, so this helper can safely run again for a retried or resumed stage.
    A metadata row is only returned when its object is confirmed gone, which is
    what keeps a failed object's metadata available for a later retry.
    """

    recordings = list(
        db.scalars(
            select(RecordingMetadata).where(
                RecordingMetadata.attempt_id.in_(attempt_ids)
            )
        ).all()
    )
    deleted_metadata_ids: list[int] = []
    failures: list[StorageFailure] = []
    for recording in recordings:
        reference = recording.storage_reference
        if reference is not None and str(reference).strip():
            try:
                safe_reference = validate_storage_reference(reference)
                storage.delete_object(safe_reference)
            except StorageDeletionError as error:
                failures.append(
                    StorageFailure(
                        reference=str(reference),
                        error_type=type(error).__name__,
                        message=str(error),
                    )
                )
                continue
            except ValueError as error:
                # Invalid persisted reference: keep metadata and fail closed.
                failures.append(
                    StorageFailure(
                        reference=str(reference),
                        error_type=type(error).__name__,
                        message=str(error),
                    )
                )
                continue
        deleted_metadata_ids.append(recording.id)
    return deleted_metadata_ids, failures


def _candidate_ids_for_exam(db: Session, exam_id: int) -> list[int]:
    return list(
        db.scalars(
            select(ExamInvitation.candidate_id)
            .where(ExamInvitation.exam_id == exam_id)
            .distinct()
        ).all()
    )


def _other_exams_require_identity(
    db: Session,
    *,
    candidate_id: int,
    excluded_exam_id: int,
    now: datetime | None,
    days: int,
) -> bool:
    """Conservatively decide whether another exam still needs this identity.

    Reuses the #190 classifier rather than re-deriving the retention window.
    A not-yet-elapsed exam or an exam with missing/invalid retention data
    blocks anonymization. Eligible and already-processed exams do not.
    """

    other_exam_ids = db.scalars(
        select(ExamInvitation.exam_id)
        .where(
            ExamInvitation.candidate_id == candidate_id,
            ExamInvitation.exam_id != excluded_exam_id,
        )
        .distinct()
    ).all()

    for other_exam_id in other_exam_ids:
        try:
            other_exam = db.get(Exam, other_exam_id)
        except (ValueError, TypeError):
            # Corrupt stored timestamp: fail closed and preserve identity. The
            # failed load leaves the session usable; no rollback is performed
            # because the caller owns the transaction boundary.
            return True
        if other_exam is None:
            # An invitation references an exam we cannot load: preserve identity.
            return True
        try:
            decision = classify_retention_eligibility(
                other_exam, now=now, retention_days=days
            )
        except (ValueError, TypeError):
            return True
        if decision.status in (
            RetentionEligibility.NOT_ELAPSED,
            RetentionEligibility.INDETERMINATE,
        ):
            return True
    return False


def purge_exam_data(
    db: Session,
    exam_id: int,
    *,
    storage: ObjectStorage,
    now: datetime | None = None,
    retention_days: int | None = None,
    environ: Mapping[str, str] | None = None,
    stages: Sequence[str] | None = None,
) -> PurgeResult:
    """Purge authorized exam-specific data for one already-eligible exam.

    ``storage`` must be an ``ObjectStorage`` implementation supplied by the
    caller; no provider is selected here. Purge execution always requires the
    fail-closed environment gate: ``environ`` is only the mapping used to read
    it (defaulting to ``os.environ``) for a controlled configuration, never a
    way to supply an already-approved policy. Enabling the flags is a technical
    precondition and does not by itself approve the retention policy.

    ``stages`` selects which purge stages to execute. Omitting it runs the
    complete Issue #191 sequence. A selection must be a contiguous run of
    ``PURGE_STAGES`` so a caller can resume mid-sequence without skipping a
    prerequisite stage; see ``resolve_stage_selection``.

    The caller owns the transaction: this function never commits or rolls back.
    """

    active_policy = load_purge_policy(environ)
    if not active_policy.allows_purge:
        return PurgeResult(
            exam_id=exam_id,
            status=PurgeStatus.POLICY_DISABLED,
            reason="Retention purge is disabled until the policy is explicitly approved and enabled",
        )

    selected = resolve_stage_selection(stages)
    days = _validate_retention_days(retention_days)

    try:
        exam = db.get(Exam, exam_id)
    except (ValueError, TypeError):
        # A persisted timestamp the ORM cannot deserialize (for example a
        # corrupt available_until) makes eligibility undeterminable. Reject
        # before touching any row, storage object, or candidate identity.
        return PurgeResult(
            exam_id=exam_id,
            status=PurgeStatus.REJECTED,
            reason="Exam eligibility is indeterminate: stored retention timestamp is invalid",
        )
    if exam is None:
        return PurgeResult(
            exam_id=exam_id,
            status=PurgeStatus.REJECTED,
            reason="Exam not found",
        )

    try:
        decision = classify_retention_eligibility(exam, now=now, retention_days=days)
    except (ValueError, TypeError):
        return PurgeResult(
            exam_id=exam_id,
            status=PurgeStatus.REJECTED,
            reason="Exam eligibility is indeterminate: stored retention timestamp is invalid",
        )
    if decision.status is not RetentionEligibility.ELIGIBLE:
        return PurgeResult(
            exam_id=exam_id,
            status=PurgeStatus.REJECTED,
            reason=f"Exam is not eligible for purge: {decision.status.value}",
        )

    counts: dict[str, int] = {}
    stages_run: list[str] = []
    failures: list[StorageFailure] = []

    attempt_ids = _attempt_ids(db, exam_id)
    invitation_ids = _invitation_ids(db, exam_id)

    # Answers reference attempt_question_orders through a composite FK, so they
    # must be removed first. Orders then reference attempts through a composite
    # FK and must go before any attempt-level cleanup.
    if "candidate_answers" in selected:
        counts["candidate_answers"] = _bulk_delete(
            db, CandidateAnswer, CandidateAnswer.attempt_id.in_(attempt_ids)
        )
        stages_run.append("candidate_answers")

    if "attempt_question_orders" in selected:
        counts["attempt_question_orders"] = _bulk_delete(
            db, AttemptQuestionOrder, AttemptQuestionOrder.attempt_id.in_(attempt_ids)
        )
        stages_run.append("attempt_question_orders")

    if "attempt_events" in selected:
        counts["attempt_events"] = _bulk_delete(
            db, AttemptEvent, AttemptEvent.attempt_id.in_(attempt_ids)
        )
        stages_run.append("attempt_events")

    # Delete objects before their metadata. A failed object keeps its metadata
    # row so a later retry can find the reference again.
    failures: list[StorageFailure] = []
    confirmed_metadata_ids: list[int] | None = None
    if "recording_objects" in selected:
        confirmed_metadata_ids, failures = _delete_recording_objects(
            db, attempt_ids, storage
        )
        if not failures:
            stages_run.append("recording_objects")

    if "recording_metadata" in selected:
        if confirmed_metadata_ids is None:
            # The object stage is not part of this call, which is the resume
            # path. Re-verify idempotently rather than assuming the objects are
            # gone: an already-deleted object reports ALREADY_ABSENT, so this is
            # safe to repeat, and a still-present object is never orphaned.
            confirmed_metadata_ids, metadata_failures = _delete_recording_objects(
                db, attempt_ids, storage
            )
            failures.extend(metadata_failures)
        else:
            metadata_failures = []

        if confirmed_metadata_ids:
            counts["recording_metadata"] = _bulk_delete(
                db, RecordingMetadata, RecordingMetadata.id.in_(confirmed_metadata_ids)
            )
        else:
            counts["recording_metadata"] = 0
        if not metadata_failures:
            stages_run.append("recording_metadata")

    if "candidate_consents" in selected:
        counts["candidate_consents"] = _bulk_delete(
            db, CandidateConsent, CandidateConsent.exam_invitation_id.in_(invitation_ids)
        )
        stages_run.append("candidate_consents")

    candidate_ids = _candidate_ids_for_exam(db, exam_id)
    anonymized: list[int] = []
    preserved: list[int] = []

    # Bulk deletes above do not expire identity-map objects. Refresh so the
    # anonymization step reads the current persisted Candidate state.
    db.expire_all()

    # Identity is anonymized last, and only when no storage deletion failed.
    if "candidate_anonymization" in selected:
        if not failures:
            for candidate_id in candidate_ids:
                if _other_exams_require_identity(
                    db,
                    candidate_id=candidate_id,
                    excluded_exam_id=exam_id,
                    now=now,
                    days=days,
                ):
                    preserved.append(candidate_id)
                    continue
                candidate = db.get(Candidate, candidate_id)
                if candidate is None:
                    preserved.append(candidate_id)
                    continue
                anonymize_candidate(candidate)
                anonymized.append(candidate_id)
            if anonymized:
                # Flush (not commit) so anonymization is part of the caller's
                # transaction and survives an expire_all or a later commit.
                db.flush()
            stages_run.append("candidate_anonymization")
        else:
            preserved.extend(candidate_ids)

    if failures:
        return PurgeResult(
            exam_id=exam_id,
            status=PurgeStatus.STORAGE_FAILED,
            reason="One or more recording objects could not be deleted",
            stages_completed=tuple(stages_run),
            deletion_counts=counts,
            storage_failures=tuple(failures),
            candidate_anonymized=tuple(anonymized),
            candidates_preserved=tuple(preserved),
            retryable=True,
        )

    return PurgeResult(
        exam_id=exam_id,
        status=PurgeStatus.PURGED,
        stages_completed=tuple(stages_run),
        deletion_counts=counts,
        candidate_anonymized=tuple(anonymized),
        candidates_preserved=tuple(preserved),
    )
