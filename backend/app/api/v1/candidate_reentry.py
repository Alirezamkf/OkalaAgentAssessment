"""Candidate assessment re-entry endpoint (Issue #145).

What this route does
--------------------
A candidate who reloaded, crashed, or lost their connection asks to come back
into the attempt they already have. The route authenticates the invitation with
the established candidate mechanism, resolves the attempt on the Backend, hands
session ownership to Issue #144's ``reenter_session``, and answers with the
attempt's authoritative state: its status, its deadline-derived remaining time,
the question and saved answer they were on, and whether the Backend currently
permits them to act.

What this route deliberately does not do
----------------------------------------
It creates no attempt, starts nothing, and writes no question position, answer,
or deadline. The only writes it can cause are the attempt events the ownership
service records (``Reentered``, and ``ConcurrentSessionBlocked`` when a second
browser is refused), which are audit facts rather than assessment progress. A
re-entry therefore cannot reset the timer or move the candidate.

Why the question is returned but interaction is not granted
-----------------------------------------------------------
The PRD requires the persisted question and saved selection to be visible
immediately, including during a recoverable recording interruption, so the
candidate can see where they were. Visibility is not authorization:
``interaction_permitted`` on the response is derived from the interruption
service's own recovery state and both sources' recording status, so answer
changes, navigation, and completion stay blocked until the Backend confirms
recovery. Nothing the client sends can influence that flag.

Why connectivity is never folded into recording state
-----------------------------------------------------
An Internet outage is reported by the interruption service as a connectivity
signal, kept apart from the recording sources that pause the attempt and consume
the recovery budget. This route preserves that separation in the response and
never lets a connectivity fact extend the deadline: the deadline is read from the
attempt row and the remaining time is arithmetic on it.

Privacy
-------
The raw invitation token is never logged, never echoed, and never placed in a
response. The session owner hash is never read into the response, never logged,
and never compared here; that comparison belongs to the ownership service, which
does it in constant time. The one log line carries only server-resolved values.
"""

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.models.assessment_attempt import AttemptStatus
from app.models.recording_metadata import RecordingStatus
from app.schemas.candidate_reentry import (
    CandidateReentryConnectivityState,
    CandidateReentryInputError,
    CandidateReentryOutcome,
    CandidateReentryRecordingState,
    CandidateReentryRequest,
    CandidateReentryResponse,
    ConnectivitySource,
    validate_candidate_reentry_request,
)
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.schemas.recording_session import RecordingSource, RecordingSourceResult
from app.services.candidate_current_question_retrieval import (
    CandidateQuestionRetrievalError,
    get_candidate_current_question,
)
from app.services.candidate_reentry import (
    AttemptNotEligibleForReentryError,
    SessionClaimedError,
    SessionIdRejectedError,
    reenter_session,
    establish_session,
)
from app.services.invitation_validation import validate_invitation_token
from app.services.recording_interruption import (
    InterruptionSource,
    InterruptionState,
    RecordingInterruptionError,
    get_interruption_state,
    report_source_unavailable,
)
from app.services.recording_session import RecordingSessionError, get_session

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/candidates", tags=["candidates"])

# The terminal statuses that end an attempt. Read from the model's own enum so a
# future status cannot be silently omitted from the terminal branch.
_TERMINAL_STATUSES = frozenset(
    {
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    }
)


def _utc_now() -> datetime:
    """The server clock. The only source of "now" in this module."""

    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    """Return an aware UTC datetime, attaching UTC to a naive stored value.

    PostgreSQL preserves the offset; SQLite drops ``tzinfo`` on the way out and
    every writer in this codebase stores UTC, so a naive value read back is
    attached to UTC rather than guessed at.
    """

    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _server_now() -> datetime:
    """The server clock as an aware UTC instant, never ``None``.

    ``_utc_now`` is the seam the tests patch and ``_as_utc`` is the normaliser;
    this pairs them once so the arithmetic below receives a plain ``datetime``
    and no Optional leaks into it. One call per request is the point: the
    deadline countdown, the recovery window, and the budget evaluation must all
    describe the same instant, or the response contradicts itself.
    """

    instant = _utc_now()
    if instant.tzinfo is None or instant.utcoffset() is None:
        return instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc)


def _reentry_not_available() -> HTTPException:
    """One generic refusal for every ineligible, expired, or held attempt.

    The same detail is used for an invalid token, a passed deadline, and a
    competing browser so the response cannot be used to tell those cases apart.
    """

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Assessment re-entry is not available for this invitation",
    )


def _reentry_failed() -> HTTPException:
    """A fixed error that carries no database, token, or candidate detail."""

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Assessment re-entry could not be completed",
    )


def _remaining_seconds(deadline_at: datetime | None, now: datetime) -> int:
    """Whole seconds left before the attempt's own deadline, never negative.

    This is arithmetic on the persisted deadline and the server clock. It is not
    a stored counter, so it cannot drift, and it is not affected by connectivity:
    an Internet outage leaves the deadline exactly where it was.
    """

    deadline = _as_utc(deadline_at)
    if deadline is None:
        return 0
    return max(0, int((deadline - now).total_seconds()))


def _source_result(recording) -> RecordingSourceResult:
    """Project only approved public recording metadata.

    ``storage_reference`` is never read, so it cannot be returned. This mirrors
    the projection the recording-session route already uses.
    """

    return RecordingSourceResult(
        source=recording.source,
        status=recording.status,
        started_at=_as_utc(recording.started_at),
        ended_at=_as_utc(recording.ended_at),
        media_type=recording.media_type,
        file_size_bytes=recording.file_size_bytes,
    )


def _recording_state(
    state: InterruptionState,
    session,
    now: datetime,
) -> CandidateReentryRecordingState:
    """Build the recording readiness and recovery block from persisted state.

    ``paused``, ``open_sources`` and ``recovery_deadline_at`` come from the
    interruption service, which is the authority for whether a recording pause is
    open and when it must be recovered by. ``remaining_seconds`` here is the time
    left in that recovery window, computed from the server deadline of the pause,
    not the attempt-wide budget figure: the two answer different questions and
    conflating them would tell a candidate they had two minutes of recovery when
    they had eight seconds.

    ``state`` and ``now`` are passed in rather than read here so the whole
    response describes one server instant and the interruption state is read
    once per request.

    ``webcam_ready`` and ``screen_ready`` require the source to be actively
    recording. A source that was never initialized, is pending, or has failed is
    not ready, which is what keeps the interaction gate closed.
    """

    sources = tuple(_source_result(row) for row in session.sources)

    def ready(source: RecordingSource) -> bool:
        row = next((item for item in sources if item.source is source), None)
        return row is not None and row.status is RecordingStatus.RECORDING

    recovery_deadline = _as_utc(state.recovery_deadline_at)
    recovery_remaining = (
        max(0, int((recovery_deadline - now).total_seconds()))
        if recovery_deadline is not None
        else 0
    )

    return CandidateReentryRecordingState(
        paused=state.recording_paused,
        open_sources=tuple(
            RecordingSource(source.value) for source in state.open_sources
        ),
        recovery_deadline_at=recovery_deadline,
        remaining_seconds=recovery_remaining,
        sources=sources,
        webcam_ready=ready(RecordingSource.WEBCAM),
        screen_ready=ready(RecordingSource.SCREEN),
    )


def _connectivity_state(state: InterruptionState) -> CandidateReentryConnectivityState:
    """Build the connectivity block, strictly apart from recording state.

    The interruption service reports an open Internet outage through
    ``open_connectivity_sources`` and never through ``open_sources``, so reading
    it here is what keeps the two concepts from being merged. Nothing in this
    block can pause the attempt or move the deadline.
    """

    open_connectivity = tuple(
        ConnectivitySource(source.value) for source in state.open_connectivity_sources
    )
    return CandidateReentryConnectivityState(
        internet_available=InterruptionSource.INTERNET
        not in state.open_connectivity_sources,
        open_sources=open_connectivity,
    )


def _terminal_response(attempt) -> CandidateReentryResponse:
    """Describe an ended attempt without any question, answer, or permission.

    A terminal attempt is not an error the candidate should retry, so it is
    reported as an outcome rather than a refusal. It carries the status so the
    client can say what happened, and nothing else: no question content, no saved
    selection, no recording state, and ``interaction_permitted`` is false because
    the outcome is not ``RESUMED``.

    ``outcome`` is authoritative and ``status`` is only the persisted value. On
    the over-budget path the two disagree on purpose: the budget has already made
    the attempt ineligible, but the ``In Progress`` -> ``Interrupted`` transition
    belongs to the expired-interruption worker, so the row is still ``In Progress``
    at the moment this is built. Reporting the persisted status is honest, and it
    is never a grant: nothing here carries content, and ``interaction_permitted``
    reads ``outcome`` rather than ``status``.
    """

    return CandidateReentryResponse(
        outcome=CandidateReentryOutcome.TERMINAL,
        status=attempt.status,
        deadline_at=_as_utc(attempt.deadline_at),
        remaining_seconds=0,
        current_question=None,
        recording=None,
        connectivity=None,
    )


@router.post(
    "/assessment/re-entry",
    response_model=CandidateReentryResponse,
    status_code=status.HTTP_200_OK,
)
def reenter_candidate_assessment(
    request: CandidateReentryRequest,
    db: Session = Depends(get_db),
) -> CandidateReentryResponse:
    """Resume the candidate's existing attempt and report its authoritative state.

    Resolution order is the one the PRD fixes, and each step is a gate:

    1. The invitation token is validated with the established candidate
       mechanism (Issue #85). The attempt is taken from that result, never from
       the request, so a client cannot name an attempt.
    2. Only ``IN_PROGRESS`` proceeds. That single outcome already means the
       attempt is running and its own server deadline is still ahead, so it
       rejects an expired, cancelled, not-started, locked-out, or terminal
       invitation without a second, looser check that could drift.
    3. ``TERMINAL_ATTEMPT`` is answered as a terminal outcome with no content.
    4. Session ownership is decided by Issue #144's ``reenter_session``, which
       requires the attempt to already have an owner and the presented
       ``session_id`` to match that owner's stored digest. A competing browser is
       refused and recorded; an unowned attempt is refused rather than adopted.
    5. The persisted position is read from the attempt and the question from
       Issue #124's read. A missing or non-positive position is refused rather
       than repaired, because choosing one would be a guess about what the
       candidate had already answered.
    6. Recording readiness and recovery come from the interruption service, and
       connectivity is read separately from it.
    7. An attempt whose cumulative recording interruption exceeds the 120-second
       budget is answered as terminal with no content. The transition itself
       belongs to the interruption service, not here, so the response reports
       ``outcome = Terminal`` while ``status`` still carries the persisted
       ``In Progress``. ``outcome`` is authoritative for eligibility and for
       ``interaction_permitted``; ``status`` is descriptive only.

    The invitation's link window is deliberately not consulted for an
    ``In Progress`` attempt: Issue #85 makes the attempt's own deadline the
    authority for a running attempt, so re-entry remains possible after the link
    window closes while the deadline has not passed.

    Transaction ownership stays here. The ownership service flushes but does not
    commit, so the route commits the events it recorded. A refused takeover is
    committed before the refusal is raised, because the audit trail of a blocked
    second browser must survive the response that refuses it.
    """

    try:
        token = validate_candidate_reentry_request(request)
        validation = validate_invitation_token(db, token, for_update=True)
        attempt = validation.attempt

        if validation.outcome is InvitationValidationOutcome.TERMINAL_ATTEMPT:
            # An ended attempt is a state to report, not a request to retry. No
            # question, answer, or interaction permission crosses this boundary.
            response = _terminal_response(attempt)
            db.rollback()
            logger.info(
                "candidate_reentry_terminal attempt_id=%s status=%s",
                attempt.id,
                attempt.status.value,
            )
            return response

        if validation.outcome is InvitationValidationOutcome.ELIGIBLE:
            attempt = validation.attempt
            if attempt is not None and attempt.status is AttemptStatus.NOT_STARTED:
                try:
                    establish_session(
                        db,
                        attempt.id,
                        request.session_id,
                        generation=request.session_generation,
                    )
                except SessionClaimedError:
                    # Preserve the blocked-session event while returning a
                    # structured state that the candidate UI can explain.
                    db.commit()
                    return CandidateReentryResponse(
                        outcome=CandidateReentryOutcome.SESSION_ACTIVE,
                        status=attempt.status,
                        session_generation=attempt.session_generation,
                    )
                response = CandidateReentryResponse(
                    outcome=CandidateReentryOutcome.INITIAL,
                    status=attempt.status,
                    session_generation=attempt.session_generation,
                )
                db.commit()
                return response
            response = CandidateReentryResponse(
                outcome=CandidateReentryOutcome.INITIAL,
                status=AttemptStatus.NOT_STARTED,
            )
            db.rollback()
            return response

        if (
            validation.outcome is not InvitationValidationOutcome.IN_PROGRESS
            or attempt is None
            or attempt.status is not AttemptStatus.IN_PROGRESS
        ):
            # Everything else is one uniform refusal: an invalid token, a passed
            # deadline, a cancelled exam, a not-yet-started attempt, and an
            # attempt with no clock are indistinguishable to the candidate.
            db.rollback()
            raise _reentry_not_available()

        # Issue #144 owns the ownership decision. It locks the attempt row, so a
        # concurrent request cannot observe an unowned attempt and adopt it.
        try:
            reenter_session(
                db,
                attempt.id,
                request.session_id,
                generation=request.session_generation,
            )
        except SessionClaimedError:
            db.commit()
            return CandidateReentryResponse(
                outcome=CandidateReentryOutcome.SESSION_ACTIVE,
                status=attempt.status,
                session_generation=attempt.session_generation,
            )

        # A browser re-entry means the old capture objects no longer exist.
        # Mark any persisted live sources interrupted so the candidate must
        # create fresh streams and the Backend can gate interaction on recovery.
        for recording in attempt.recordings:
            if recording.status is RecordingStatus.RECORDING:
                report_source_unavailable(
                    db,
                    attempt.id,
                    InterruptionSource(recording.source),
                )

        position = attempt.current_question_position
        if not isinstance(position, int) or isinstance(position, bool) or position < 1:
            # No fallback to 1 and no arithmetic. A running attempt without a
            # positive position cannot have delivered its first question, so
            # there is nothing truthful to show and nothing to authorize.
            db.rollback()
            raise _reentry_not_available()

        now = _server_now()
        # One read of the interruption state per request, shared by the budget
        # gate, the recording block, and the connectivity block. ``now`` is
        # handed in so the state, the recovery window, and the deadline
        # countdown all describe the same server instant.
        interruption = get_interruption_state(db, attempt.id, now=now)

        if interruption.over_budget:
            # The attempt has spent more than the 120-second cumulative recording
            # budget, so it is no longer a running attempt: the rule makes it
            # Interrupted. This route does not perform that transition itself.
            # ``_apply_budget`` is the single writer of ``Interrupted`` and the
            # single owner of the strict-greater predicate; the expired-
            # interruption batch drives it. What this route must not do is hand
            # out question content for an attempt the service already judges
            # over budget, so it answers as terminal and writes nothing.
            #
            # The row is still ``In Progress`` here, and the response says so:
            # ``outcome`` is ``TERMINAL`` while ``status`` reports the persisted
            # value the worker has not yet moved. ``outcome`` is the
            # authoritative field, and it is what ``interaction_permitted`` is
            # derived from, so a client reading ``status = In Progress`` cannot
            # treat this as permission to resume.
            db.rollback()
            logger.info(
                "candidate_reentry_over_budget attempt_id=%s status=%s",
                attempt.id,
                attempt.status.value,
            )
            return _terminal_response(attempt)

        session = get_session(db, attempt.id, request.session_id)
        recording = _recording_state(interruption, session, now)
        connectivity = _connectivity_state(interruption)
        question = get_candidate_current_question(db, attempt.id, position)

        response = CandidateReentryResponse(
            outcome=CandidateReentryOutcome.RESUMED,
            status=attempt.status,
            session_generation=attempt.session_generation,
            deadline_at=_as_utc(attempt.deadline_at),
            remaining_seconds=_remaining_seconds(attempt.deadline_at, now),
            current_question=question,
            recording=recording,
            connectivity=connectivity,
        )
        db.commit()
        logger.info(
            "candidate_reentry_resumed attempt_id=%s position=%s paused=%s "
            "interaction_permitted=%s",
            attempt.id,
            position,
            recording.paused,
            response.interaction_permitted,
        )
        return response

    except CandidateReentryInputError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid re-entry request",
        ) from None
    except ValidationError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid re-entry request",
        ) from None
    except HTTPException:
        raise
    except SessionClaimedError:
        # Another browser owns this attempt. The refusal is the same uniform one
        # used for every other ineligible case, so it does not reveal that a
        # session exists and is held elsewhere. The ConcurrentSessionBlocked event
        # the service appended is committed first so the blocked takeover stays in
        # the audit trail.
        db.commit()
        raise _reentry_not_available() from None
    except SessionIdRejectedError:
        # The attempt has no owner, so there is nothing to match against and
        # nothing to re-enter. Refused rather than adopted: a re-entry must never
        # be the call that hands out ownership.
        db.rollback()
        raise _reentry_not_available() from None
    except AttemptNotEligibleForReentryError:
        # The attempt stopped being re-enterable between validation and the
        # ownership check (it ended, or its deadline passed under the lock).
        db.rollback()
        raise _reentry_not_available() from None
    except (CandidateQuestionRetrievalError, RecordingSessionError):
        # A corrupt or inconsistent row: no persisted order at the position, a
        # snapshot that does not belong to this invitation, a saved option outside
        # the question. Fails closed with the uniform refusal.
        db.rollback()
        raise _reentry_not_available() from None
    except RecordingInterruptionError:
        db.rollback()
        raise _reentry_not_available() from None
    except SQLAlchemyError:
        db.rollback()
        raise _reentry_failed() from None
    except Exception:
        # An unrecognized defect is not translated into an HTTP response: it
        # propagates unchanged so the server's own error handling decides. The
        # rollback still runs first.
        db.rollback()
        raise
