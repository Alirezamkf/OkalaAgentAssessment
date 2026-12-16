"""Candidate-facing recording session endpoint (Issue #117 / Issue #142).

The route resolves the invitation bearer token, delegates source lifecycle
updates to Issue #116, and delegates interruption/recovery decisions to the
authoritative recording interruption service. It never activates an attempt;
Issue #120 remains the sole owner of assessment startup.
"""

from datetime import timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.models.assessment_attempt import AttemptStatus
from app.models.candidate_consent import CandidateConsent
from app.models.recording_metadata import RecordingStatus
from app.schemas.candidate_recording_session import (
    CandidateRecordingRecoveryState,
    CandidateRecordingSessionInputError,
    CandidateRecordingSessionRequest,
    CandidateRecordingSessionResponse,
    CandidateSessionTakeoverRequest,
    validate_candidate_recording_session_request,
)
from app.schemas.candidate_attempt_event import (
    CandidateAttemptEventRequest,
    CandidateAttemptEventResponse,
)
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.schemas.recording_session import (
    RecordingInitializationRequest,
    RecordingSource,
    RecordingSourceResult,
)
from app.services.recording_interruption import (
    InterruptionOutcome,
    InterruptionSource,
    RecordingInterruptionError,
    get_interruption_state,
    report_source_recovered,
    report_source_unavailable,
)
from app.services.candidate_reentry import (
    AttemptNotEligibleForSessionError,
    SessionClaimedError,
    SessionIdRejectedError,
    establish_session,
    takeover_session,
    require_active_session,
)
from app.services.invitation_validation import validate_invitation_token
from app.services.recording_session import (
    AttemptNotEligibleError,
    InvalidRecordingMetadataError,
    InvalidRecordingTransitionError,
    SourceNotInitializedError,
    get_session,
    initialize_source,
    retry_failed_source,
    transition_source,
)
from app.services.candidate_recording_media import finalize_recording, persist_chunk
from app.services.candidate_attempt_events import (
    CandidateEventAttemptUnavailableError,
    CandidateEventLimitReachedError,
    record_candidate_browser_event,
)
from app.models.recording_metadata import RecordingMetadata

router = APIRouter(prefix="/api/v1/candidates", tags=["candidates"])


@router.post(
    "/attempt-events",
    response_model=CandidateAttemptEventResponse,
    status_code=status.HTTP_200_OK,
)
def create_candidate_attempt_event(
    request: CandidateAttemptEventRequest,
    db: Session = Depends(get_db),
) -> CandidateAttemptEventResponse:
    """Record one approved browser event for the owned, active candidate attempt."""
    if not 16 <= len(request.token) <= 512 or not set(
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
    ).issuperset(request.token):
        raise _unavailable()
    try:
        invitation_result = validate_invitation_token(db, request.token, for_update=True)
        invitation, attempt = invitation_result.invitation, invitation_result.attempt
        if (
            invitation is None
            or attempt is None
            or invitation.identity_verified_at is None
            or attempt.status is not AttemptStatus.IN_PROGRESS
        ):
            db.rollback()
            raise _unavailable()
        consent = db.scalar(
            select(CandidateConsent).where(
                CandidateConsent.exam_invitation_id == invitation.id
            )
        )
        if consent is None:
            db.rollback()
            raise _unavailable()
        require_active_session(db, attempt.id, request.session_id, request.session_generation)
        accepted, event_id, occurred_at, duration_seconds = record_candidate_browser_event(
            db,
            attempt_id=attempt.id,
            event_id=request.event_id,
            event_type=request.event_type,
            idle_ended=request.idle_ended,
        )
        db.commit()
        return CandidateAttemptEventResponse(
            accepted=accepted,
            event_id=event_id,
            event_type=request.event_type,
            occurred_at=occurred_at,
            duration_seconds=duration_seconds,
        )
    except HTTPException:
        raise
    except CandidateEventLimitReachedError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Attempt event limit reached",
        ) from None
    except (
        CandidateEventAttemptUnavailableError,
        AttemptNotEligibleForSessionError,
        SessionClaimedError,
        SessionIdRejectedError,
    ):
        db.rollback()
        raise _unavailable() from None
    except ValueError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid candidate event",
        ) from None
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Attempt event could not be stored",
        ) from None


def _candidate_attempt_for_media(db: Session, token: str, session_id, session_generation: int):
    result = validate_invitation_token(db, token, for_update=True)
    invitation, attempt = result.invitation, result.attempt
    if invitation is None or attempt is None or invitation.identity_verified_at is None:
        raise _unavailable()
    consent = db.scalar(select(CandidateConsent).where(CandidateConsent.exam_invitation_id == invitation.id))
    if consent is None or attempt.status not in {AttemptStatus.NOT_STARTED, AttemptStatus.IN_PROGRESS}:
        raise _unavailable()
    require_active_session(db, attempt.id, session_id, session_generation)
    return attempt


@router.post("/recording-chunk", status_code=status.HTTP_200_OK)
def upload_candidate_recording_chunk(
    token: str = Form(...),
    session_id: str = Form(...),
    session_generation: int = Form(...),
    source: RecordingSource = Form(...),
    chunk_index: int = Form(...),
    media: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    """Store one real MediaRecorder chunk and acknowledge its source state."""
    from uuid import UUID
    try:
        attempt = _candidate_attempt_for_media(
            db, token, UUID(session_id), session_generation
        )
        if chunk_index < 0:
            raise ValueError("invalid chunk")
        recording = db.scalar(
            select(RecordingMetadata)
            .where(RecordingMetadata.attempt_id == attempt.id,
                   RecordingMetadata.source == source.value)
            .with_for_update()
        )
        if recording is None or recording.status not in {
            RecordingStatus.STARTING, RecordingStatus.RECORDING
        }:
            raise _invalid_transition()
        _, size, duplicate = persist_chunk(
            attempt_id=attempt.id, source=source.value,
            chunk_index=chunk_index, upload=media.file
        )
        if recording.status is RecordingStatus.STARTING:
            transition_source(db, attempt.id, source, RecordingStatus.RECORDING,
                               media_type=media.content_type, file_size_bytes=size)
        db.commit()
        return {"accepted": True, "duplicate": duplicate, "status": RecordingStatus.RECORDING.value}
    except HTTPException:
        db.rollback()
        raise
    except (ValueError, AttemptNotEligibleForSessionError, SessionIdRejectedError):
        db.rollback()
        raise HTTPException(status_code=400, detail="Invalid recording chunk") from None
    except Exception:
        db.rollback()
        raise HTTPException(status_code=500, detail="Recording chunk could not be stored") from None


@router.post("/recording-finalize", status_code=status.HTTP_200_OK)
def finalize_candidate_recording(
    token: str = Form(...), session_id: str = Form(...),
    session_generation: int = Form(...), source: RecordingSource = Form(...),
    db: Session = Depends(get_db),
):
    from uuid import UUID
    try:
        attempt = _candidate_attempt_for_media(db, token, UUID(session_id), session_generation)
        recording = db.scalar(select(RecordingMetadata).where(
            RecordingMetadata.attempt_id == attempt.id,
            RecordingMetadata.source == source.value).with_for_update())
        if recording is None:
            raise _invalid_transition()
        if recording.status is RecordingStatus.COMPLETED:
            # A repeat finalize for a source already completed is answered
            # idempotently, the same way a repeat chunk upload and a repeat
            # submission are: the caller's retry cannot tell a lost response
            # from a first attempt, and the stored state is already the one it
            # is asking for.
            db.rollback()
            return {"completed": True, "status": RecordingStatus.COMPLETED.value}
        if recording.status is not RecordingStatus.RECORDING:
            raise _invalid_transition()
        reference, file_size, media_type = finalize_recording(
            attempt_id=attempt.id, source=source.value
        )
        # Completed is written only after the atomic final file exists.
        recording.storage_reference = reference
        transition_source(db, attempt.id, source, RecordingStatus.COMPLETED)
        recording.file_size_bytes = file_size
        recording.media_type = media_type
        db.commit()
        return {"completed": True, "status": RecordingStatus.COMPLETED.value}
    except HTTPException:
        db.rollback(); raise
    except Exception:
        db.rollback()
        raise HTTPException(status_code=409, detail="Recording finalization is not available") from None


@router.post("/session-takeover", status_code=status.HTTP_200_OK)
def takeover_candidate_session(
    request: CandidateSessionTakeoverRequest,
    db: Session = Depends(get_db),
):
    """Explicitly take ownership; ordinary recording calls never do so."""
    try:
        token = request.token
        if not isinstance(token, str) or not (16 <= len(token) <= 512):
            raise CandidateRecordingSessionInputError("Invalid session takeover request")
        invitation_result = validate_invitation_token(db, token, for_update=True)
        invitation = invitation_result.invitation
        attempt = invitation_result.attempt
        if (
            invitation is None or attempt is None
            or attempt.status not in {AttemptStatus.NOT_STARTED, AttemptStatus.IN_PROGRESS}
            or invitation.identity_verified_at is None
        ):
            db.rollback()
            raise _unavailable()
        consent = db.scalar(select(CandidateConsent).where(CandidateConsent.exam_invitation_id == invitation.id))
        if consent is None:
            db.rollback()
            raise _unavailable()
        claim = takeover_session(db, attempt.id, request.session_id)
        db.commit()
        return {"session_id": request.session_id, "generation": attempt.session_generation}
    except HTTPException:
        raise
    except (CandidateRecordingSessionInputError, SessionClaimedError, AttemptNotEligibleForSessionError):
        db.rollback()
        raise _unavailable() from None
    except Exception:
        db.rollback()
        raise HTTPException(status_code=500, detail="Session takeover could not be completed") from None


def _unavailable() -> HTTPException:
    """One generic refusal for unknown, ineligible, or terminal invitations."""

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Recording session is not available for this invitation",
    )


def _invalid_transition() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Recording session status transition is not allowed",
    )


def _source_result(recording) -> RecordingSourceResult:
    """Project only approved public metadata; never expose storage_reference."""

    def aware_utc(value):
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    return RecordingSourceResult(
        source=recording.source,
        status=recording.status,
        started_at=aware_utc(recording.started_at),
        ended_at=aware_utc(recording.ended_at),
        media_type=recording.media_type,
        file_size_bytes=recording.file_size_bytes,
    )


def _recovery_result(db: Session, attempt_id: int) -> CandidateRecordingRecoveryState:
    """Project only the interruption service's persisted server-side state."""

    state = get_interruption_state(db, attempt_id)
    return CandidateRecordingRecoveryState(
        paused=state.recording_paused,
        open_sources=tuple(
            RecordingSource(source.value) for source in state.open_sources
        ),
        deadline_at=state.recovery_deadline_at,
        remaining_seconds=state.remaining_seconds,
    )


@router.post(
    "/recording-session",
    response_model=CandidateRecordingSessionResponse,
    status_code=status.HTTP_200_OK,
)
def update_candidate_recording_session(
    request: CandidateRecordingSessionRequest,
    db: Session = Depends(get_db),
) -> CandidateRecordingSessionResponse:
    """Initialize a source or report its interruption/recovery state.

    The invitation token is the only credential. The server resolves its prepared
    attempt; the client cannot supply an attempt id. Before a Not Started attempt
    can acquire recording metadata, identity and the one positive consent must
    already be persisted (PRD section 5.2 and FR-15/FR-16).

    An In Progress attempt may report source-specific lifecycle changes while its
    invitation remains resumable. Webcam and screen interruption/recovery is
    decided by the server-side service and returned from persisted state; a
    logical session id is only correlation data. Terminal attempts are refused.
    The services flush but do not commit; this route owns the transaction.
    """

    try:
        token = validate_candidate_recording_session_request(request)
        invitation_result = validate_invitation_token(db, token, for_update=True)

        invitation = invitation_result.invitation
        attempt = invitation_result.attempt
        expected_outcome = (
            InvitationValidationOutcome.ELIGIBLE
            if attempt is not None and attempt.status is AttemptStatus.NOT_STARTED
            else InvitationValidationOutcome.IN_PROGRESS
        )
        if (
            invitation is None
            or attempt is None
            or attempt.status not in {AttemptStatus.NOT_STARTED, AttemptStatus.IN_PROGRESS}
            or invitation_result.outcome is not expected_outcome
            or invitation.identity_verified_at is None
        ):
            db.rollback()
            raise _unavailable()

        consent = db.scalar(
            select(CandidateConsent).where(
                CandidateConsent.exam_invitation_id == invitation.id
            )
        )
        if consent is None:
            db.rollback()
            raise _unavailable()

        # Issue #144: every recording-session call passes through the session
        # ownership guard first. ``session_id`` is the browser-session ownership
        # key, so the first call on an unowned attempt claims it by storing only
        # the SHA-256 hash of that id; every later call must present the same id,
        # and a different browser is refused and recorded. This runs before any
        # source reaches Recording, so the attempt is never left unowned for a
        # second browser to take over.
        #
        # The same ``session_id`` arrives on the webcam request, the screen
        # request, and every retry of either, which is exactly why those are
        # treated as one browser session rather than as competing ones.
        #
        # ``generation`` is passed into the same call rather than checked by a
        # second ``require_active_session``: ``establish_session`` already holds
        # the attempt row lock for the whole ownership decision, so a second
        # locked read of the same row in the same transaction would add no
        # protection -- only a redundant round trip. The generation fence is
        # enforced under that one lock.
        establish_session(
            db,
            attempt.id,
            request.session_id,
            generation=request.session_generation,
        )

        if request.status is None:
            initialize_source(
                db,
                RecordingInitializationRequest(
                    attempt_id=attempt.id,
                    session_id=request.session_id,
                    source=request.source,
                ),
            )
        elif request.status is RecordingStatus.INTERRUPTED:
            if request.media_type is not None or request.file_size_bytes is not None:
                raise CandidateRecordingSessionInputError(
                    "Invalid recording session request"
                )
            report_source_unavailable(
                db,
                attempt.id,
                InterruptionSource(request.source.value),
            )
        elif request.status is RecordingStatus.RECORDING:
            prior_session = get_session(db, attempt.id, request.session_id)
            source_row = next(
                (
                    row
                    for row in prior_session.sources
                    if row.source == request.source.value
                ),
                None,
            )
            interruption_state = get_interruption_state(db, attempt.id)
            source_open = InterruptionSource(request.source.value) in (
                interruption_state.open_sources
            )
            if (
                source_row is not None
                and source_row.status is RecordingStatus.INTERRUPTED
            ):
                if not source_open:
                    db.rollback()
                    raise _invalid_transition()
                if request.media_type is not None or request.file_size_bytes is not None:
                    raise CandidateRecordingSessionInputError(
                        "Invalid recording session request"
                    )
                recovery = report_source_recovered(
                    db,
                    attempt.id,
                    InterruptionSource(request.source.value),
                )
                if recovery.outcome is InterruptionOutcome.BUDGET_EXHAUSTED:
                    # The service owns this terminal transition. Persist it while
                    # refusing the late recovery update to the candidate.
                    db.commit()
                    raise _invalid_transition()
            elif source_open:
                db.rollback()
                raise _invalid_transition()
            else:
                transition_source(
                    db,
                    attempt.id,
                    request.source,
                    request.status,
                    media_type=request.media_type,
                    file_size_bytes=request.file_size_bytes,
                )
        else:
            if request.status is RecordingStatus.STARTING:
                existing = next(
                    (
                        row
                        for row in get_session(db, attempt.id, request.session_id).sources
                        if row.source == request.source.value
                    ),
                    None,
                )
                if existing is not None and existing.status is RecordingStatus.FAILED:
                    retry_failed_source(db, attempt.id, request.source)
                else:
                    transition_source(
                        db,
                        attempt.id,
                        request.source,
                        request.status,
                        media_type=request.media_type,
                        file_size_bytes=request.file_size_bytes,
                    )
            else:
                transition_source(
                    db,
                    attempt.id,
                    request.source,
                    request.status,
                    media_type=request.media_type,
                    file_size_bytes=request.file_size_bytes,
                )

        state = get_session(db, attempt.id, request.session_id)
        response = CandidateRecordingSessionResponse(
            session_id=request.session_id,
            sources=tuple(_source_result(row) for row in state.sources),
            recovery=_recovery_result(db, attempt.id),
        )
        db.commit()
        return response

    except CandidateRecordingSessionInputError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid recording session request",
        ) from None
    except ValidationError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid recording session request",
        ) from None
    except HTTPException:
        raise
    except SessionClaimedError:
        # Issue #144: another browser owns this attempt. The refusal is the same
        # uniform one used for every other ineligible case, so the response does
        # not reveal that a session exists and is held elsewhere. The
        # ConcurrentSessionBlocked event the service appended is committed first,
        # because the audit trail of a blocked takeover must survive the refusal;
        # this follows the same pattern the budget-exhausted recovery path above
        # already uses.
        db.commit()
        raise _unavailable() from None
    except SessionIdRejectedError:
        # The request carried no usable ``session_id``. The contract types it as
        # a UUID, so a real request is refused by the parser before reaching this
        # handler; this exists so a direct service call fails closed. Nothing was
        # written, so the attempt is still unowned and still claimable by a
        # corrected request. The detail is fixed and carries no input, so the
        # presented value cannot be echoed back through the error body.
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A session id is required to establish a recording session",
        ) from None
    except (
        AttemptNotEligibleForSessionError,
        AttemptNotEligibleError,
        SourceNotInitializedError,
        InvalidRecordingTransitionError,
    ):
        db.rollback()
        raise _invalid_transition() from None
    except RecordingInterruptionError:
        db.rollback()
        raise _invalid_transition() from None
    except InvalidRecordingMetadataError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid recording metadata",
        ) from None
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Recording session could not be updated",
        ) from None
    except Exception:
        db.rollback()
        raise
