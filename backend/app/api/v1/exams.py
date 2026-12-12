"""Exam configuration, lifecycle, and candidate-invitation endpoints.

This module exposes exam creation, exam configuration updates, exam publication,
and candidate registration to HR. Every handler is deliberately thin: it
authenticates, delegates every rule to the Issue #62/#79 schemas and the
Issue #63/#65/#76/#80 services, and translates domain failures into fixed
responses. They do not re-validate the duration range, the availability window,
the name rules, the name allocation sequence, the FR-01 edit lock, any FR-08
publication rule, or any candidate-identity or question-selection rule, because
those already live in exactly one place.

The update handler in particular never queries ``AssessmentAttempt`` itself: the
historical first-entry lock is owned by ``app.services.exam_update``, and
duplicating that query here would create a second definition of the rule that
could drift from the service.

The publication handler likewise owns no lifecycle rule. It never inspects
``Exam.status``, never reads a question or option, and never writes the status
column. ``app.services.exam_publication.publish_exam`` decides eligibility,
runs the Issue #75 validation, and performs the ``Created -> Published``
transition; this route only maps its outcomes to HTTP.

The candidate-registration handler owns no identity, selection, or token rule. It
never queries ``Candidate`` or ``ExamQuestion``, never writes an ORM field, and
never generates or hashes a token. ``app.services.candidate_registration``
decides candidate reuse, phone canonicalization, question-selection validity, and
token allocation. This route supplies the exam's persisted ``available_until`` as
the invitation expiry, commits once, and maps outcomes to HTTP. It returns the raw
invitation token exactly once and composes no URL, because no approved candidate
route or link base exists.

Authorization
-------------
``get_authenticated_hr`` is the dependency, and it admits all three persisted HR
roles: ``HR``, ``HRAdmin``, and ``HRManagement``. This follows the Issue #37
interpretation of the approved PRD role table: the PRD's single generic "HR
Admin" role stands for the assessment permissions of every persisted HR role, so
creating an exam is not restricted to one of them.

``get_hr_management_actor`` is deliberately not used. It is scoped to account
management, where only ``HRAdmin`` and ``HRManagement`` may act, and it would
wrongly exclude the ordinary ``HR`` role from creating an exam.

Technical Support cannot reach these handlers at all: ``get_authenticated_hr``
only ever resolves an HR session to an ``AuthenticatedHR``, so a Technical
Support token fails at authentication with the dependency's own 401 rather than
being filtered here. That matches the approved PRD role table (page 3), which
grants exam creation and editing to HR Admin and gives Technical Support
technical logs only, with no exam authority.

Creator identity
----------------
``created_by_hr_user_id`` is read only from ``actor.hr_user.id``, which is
resolved from persisted server-side session state. ``ExamCreateRequest`` forbids
extra fields, so a client that supplies a creator id is rejected with a 422
instead of being trusted or silently ignored.

Transaction ownership
---------------------
The Issue #63 service flushes and returns the ORM object; it never commits. The
route owns the commit, so a successful creation is exactly one committed unit of
work. Every failure path rolls back explicitly:

* ``ExamNameConflictError`` inherits from ``ValueError``, not
  ``SQLAlchemyError``, and the service does not roll back for it, so the 409
  handler must roll back itself.
* ``IntegrityError`` and any other ``SQLAlchemyError`` are rolled back here too.
  A second rollback after the service already rolled back is a harmless no-op,
  and it guarantees the session is not left holding a partially flushed exam.
* Any other exception is rolled back and then re-raised unchanged. It is never
  translated into a response, so an unexpected defect is not disguised as a
  client error and its details are not echoed to the caller.

Error responses are fixed strings. No exception text, SQL, constraint name,
internal path, or stack trace reaches the client, and a database constraint
failure is reported as a server error rather than being disguised as a 422.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.database.connection import get_db
from app.models.exam import Exam
from app.schemas.candidate import CandidateInvitationRequest, CandidateInvitationResponse
from app.schemas.exam_listing import ExamListingResponse
from app.services.exam_candidate_listing import (
    ExamCandidateSummary,
    list_exam_candidates,
)
from app.services.exam_listing import list_hr_exams
from app.schemas.exam import ExamCreateRequest, ExamResponse, ExamUpdateRequest
from app.services.candidate_registration import (
    CandidateIdentityConflictError,
    ExamNotFoundError,
    InvalidQuestionSelectionError,
    register_candidate_for_exam,
)
from app.services.exam_cancellation import (
    ExamCancellationNotFoundError,
    ExamCancellationRecordingFinalizationError,
    cancel_exam,
)
from app.services.exam_creation import ExamTemplateNotFoundError, create_exam
from app.services.exam_name import ExamNameConflictError
from app.services.exam_publication import (
    ExamPublishIneligibleStateError,
    ExamPublishNotFoundError,
    ExamPublishValidationFailedError,
    publish_exam,
)
from app.services.exam_update import (
    ExamUpdateDurationError,
    ExamUpdateLockedError,
    ExamUpdateNotFoundError,
    ExamUpdateWindowError,
    update_exam,
)
from app.services.user_session import AuthenticatedHR
from app.services.invitation_token import InvitationTokenUnavailableError

router = APIRouter(prefix="/api/v1", tags=["exams"])


def _conflict() -> HTTPException:
    """Return a fresh 409 for each unresolvable name conflict.

    A shared exception instance would retain request state across requests, so
    every failure builds its own.
    """

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Conflict",
    )


def _creation_failed() -> HTTPException:
    """Return a fresh 500 for a persistence failure.

    The detail is fixed and generic: a client learns that the exam was not
    created, and nothing about the database, the constraint, or the query.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Exam could not be created",
    )


def _exam_not_found() -> HTTPException:
    """Return a fresh 404 for an unknown exam id.

    The detail does not echo the requested id, so the response says only that no
    such exam exists.
    """

    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Exam not found",
    )


def _exam_template_not_found() -> HTTPException:
    """Return a fixed 404 when an exam's source template is unavailable."""

    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Exam template not found",
    )


def _exam_locked() -> HTTPException:
    """Return a fresh 409 for an exam whose configuration is locked by FR-01.

    The detail is fixed and does not say how many attempts exist, which attempt
    started, or when. A client learns only that the configuration can no longer
    be changed.
    """

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Exam configuration is locked",
    )


def _invalid_update() -> HTTPException:
    """Return a fresh 422 for a semantic validation failure.

    The service raises this for a merged availability window that would be
    inverted by a single supplied end, which the request schema cannot detect on
    its own. The detail names the rule, not the submitted values, so no client
    input is reflected back.
    """

    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="Exam configuration is invalid",
    )


def _update_failed() -> HTTPException:
    """Return a fresh 500 for a persistence failure during an update.

    Fixed and generic, like the creation failure: nothing about the database,
    the statement, or the driver reaches the client.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Exam could not be updated",
    )


def _publish_not_found() -> HTTPException:
    """Return a fresh 404 for an unknown exam id on the publication route.

    Built separately from ``_exam_not_found`` so the two routes can diverge in
    wording without one silently changing the other. The detail does not echo the
    requested id.
    """

    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Exam not found",
    )


def _publish_ineligible() -> HTTPException:
    """Return a fresh 409 for an exam that is not in ``Created``.

    The detail is fixed and does not report the exam's current status. That is a
    deliberate choice, not an oversight: the status is not secret, but echoing it
    would let the response body differ per state and invite a client to branch on
    a value the PRD does not define a publication behaviour for. A client learns
    only that this exam cannot be published in its current state.
    """

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Exam is not eligible for publication",
    )


def _publish_validation_failed(
    error: ExamPublishValidationFailedError,
) -> HTTPException:
    """Return a fresh 422 carrying the structured FR-08 violation list.

    FR-08 (page 7) requires the errors to be shown to HR, and HR needs the whole
    list to fix the exam in one pass, so the violations are returned rather than
    collapsed into a single message. Each entry carries the stable violation code
    and the offending question id (``None`` for exam-level violations).

    What is deliberately absent: question text, option text, scores, and answer
    keys. The codes and ids are enough to point HR at the exact question, and
    NFR-08 keeps content out of responses and logs. The service's own exception
    message is not echoed either, so the body cannot leak internal wording.
    """

    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail={
            "message": "Exam failed publication validation",
            "violations": [
                {
                    "code": violation.code.value,
                    "question_id": violation.question_id,
                    "detail": violation.detail,
                }
                for violation in error.validation.violations
            ],
        },
    )


def _publish_failed() -> HTTPException:
    """Return a fresh 500 for a persistence failure during publication.

    Fixed and generic: nothing about the database, the statement, the driver, or
    the stack reaches the client.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Exam could not be published",
    )


def _cancellation_not_found() -> HTTPException:
    """Return a fresh 404 for an unknown exam id on the cancellation route.

    Built separately from the other not-found builders so the cancellation route
    can diverge in wording without silently changing another route. The detail
    does not echo the requested id, so the response says only that no such exam
    exists.
    """

    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Exam not found",
    )


def _cancellation_recording_failed() -> HTTPException:
    """Return a fresh 500 for a recording source that could not be closed.

    The service's own message names the attempt id and the recording source
    status. That is operational data, but it is still internal detail, so the
    response carries a fixed string instead: a client learns that the exam was
    not cancelled and nothing about which attempt or source caused it.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Exam could not be cancelled",
    )


def _cancellation_failed() -> HTTPException:
    """Return a fresh 500 for a persistence failure during cancellation.

    Fixed and generic, like the other persistence failures: nothing about the
    database, the statement, the driver, or the stack reaches the client.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Exam could not be cancelled",
    )


def _registration_exam_not_found() -> HTTPException:
    """Return a fresh 404 for an unknown exam id on the invitation route.

    Built separately from the other not-found builders so the invitation route can
    diverge in wording without silently changing another route. The detail does
    not echo the requested id.
    """

    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Exam not found",
    )


def _registration_identity_conflict() -> HTTPException:
    """Return a fresh 409 for an ambiguous or conflicting candidate identity.

    Issue #80 requires a conflict rather than an automatic merge when the supplied
    email and phone resolve to different candidates, or when a contact identifier
    matches a candidate with a different name. The detail is fixed: it does not
    say which identifier matched, which candidate was found, or how many records
    were involved, so the response cannot be used to probe the candidate table.
    """

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Candidate identity conflict",
    )


def _registration_invalid() -> HTTPException:
    """Return a fresh 422 for an invalid question selection or exam mismatch.

    Covers the service's ``InvalidQuestionSelectionError`` (empty, duplicate,
    nonexistent, or cross-exam question ids, and an invalid question snapshot) and
    a body ``exam_id`` that disagrees with the path. The detail names the rule and
    never echoes the submitted ids, so no client input is reflected back.
    """

    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="Candidate registration request is invalid",
    )


def _registration_exam_mismatch() -> HTTPException:
    """Return a fresh 422 when the body exam id disagrees with the path.

    The path is authoritative, so a mismatched body is rejected rather than
    ignored: silently registering the candidate against either exam would be a
    wrong-exam invitation, which is the one outcome this route must never produce.
    """

    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="Exam id in the request body does not match the path",
    )


def _registration_token_unavailable() -> HTTPException:
    """Return a fresh 503 when no unique invitation token could be allocated.

    Token allocation is an internal capability, not a client error, so this is a
    service-unavailable response rather than a 4xx. The detail is fixed and
    carries no token, digest, or database text.
    """

    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Invitation could not be created",
    )


def _registration_failed() -> HTTPException:
    """Return a fresh 500 for a persistence failure during registration.

    Fixed and generic: nothing about the database, the statement, the driver, or
    the stack reaches the client.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Candidate could not be registered",
    )


@router.post(
    "/exams",
    response_model=ExamResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_exam_route(
    request: ExamCreateRequest,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> ExamResponse:
    """Create one exam in ``Created`` status for the authenticated HR actor.

    The response carries the persisted row, including the backend-assigned
    ``id`` and the final name, which may have been allocated a ``(2)`` or
    ``(3)`` suffix to keep the name globally unique.
    """

    try:
        exam = create_exam(
            db,
            request=request,
            # The creator is the authenticated actor, never a payload field.
            created_by_hr_user_id=actor.hr_user.id,
        )
        # The service flushed but did not commit; the route owns the commit.
        db.commit()
    except ExamTemplateNotFoundError:
        db.rollback()
        raise _exam_template_not_found() from None
    except ExamNameConflictError:
        # Not a SQLAlchemyError, and the service does not roll back for it, so
        # the session still holds the failed unit of work at this point.
        db.rollback()
        raise _conflict() from None
    except SQLAlchemyError:
        # IntegrityError is a SQLAlchemyError. A failed commit lands here too,
        # so the rollback discards any partially persisted exam.
        db.rollback()
        raise _creation_failed() from None
    except Exception:
        # Anything else is a defect this route does not understand, so it is not
        # translated into an HTTP response: the exception propagates unchanged
        # and the server's own error handling decides what the client sees. The
        # rollback still runs first, so an unexpected failure cannot leave a
        # partially persisted exam or a session holding a failed unit of work.
        db.rollback()
        raise

    return ExamResponse.model_validate(exam)


@router.get(
    "/exams/{exam_id}/candidates",
    response_model=list[ExamCandidateSummary],
    status_code=status.HTTP_200_OK,
)
def list_exam_candidates_route(
    exam_id: int,
    _actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> list[ExamCandidateSummary]:
    """List the permitted candidate summary fields for one exam's invitees.

    The HR dependency authenticates all permitted HR roles and rejects
    Candidate and Technical Support identities before the handler runs. The
    Issue #216 service owns exam scoping, ordering, and the response allowlist;
    this route performs no ORM reads or writes of its own.
    """

    # ``_actor`` is intentionally resolved by the HR dependency; the listing
    # service follows the existing reporting boundary and leaves authorization
    # to its caller.
    try:
        return list_exam_candidates(db, exam_id=exam_id)
    except SQLAlchemyError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Exam candidates could not be listed",
        ) from None


@router.get(
    "/exams",
    response_model=list[ExamListingResponse],
    status_code=status.HTTP_200_OK,
)
def list_hr_exams_route(
    _actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> list[ExamListingResponse]:
    """Return the safe exam listing to any authenticated HR role.

    Authentication rejects Candidate and Technical Support identities before
    this handler runs. The Issue #208 service owns retrieval and ordering; the
    response schema applies the API field allowlist. This GET route performs no
    transaction or persistence operations.
    """

    try:
        return list_hr_exams(db)
    except SQLAlchemyError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Exams could not be listed",
        ) from None


@router.patch(
    "/exams/{exam_id}",
    response_model=ExamResponse,
    status_code=status.HTTP_200_OK,
)
def update_exam_route(
    exam_id: int,
    request: ExamUpdateRequest,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> ExamResponse:
    """Apply a partial configuration update to one exam.

    ``PATCH`` is the method for a partial update: every field in
    ``ExamUpdateRequest`` is optional and an omitted field keeps its persisted
    value. ``PUT`` would imply a full replacement, which this contract is not.

    The route owns no business rule. The FR-01 historical first-entry lock, the
    duration range, and the merged availability window are all decided by
    ``app.services.exam_update.update_exam``, which is called with the
    authenticated actor's session and the path id. The handler never reads
    ``AssessmentAttempt`` and never writes an ORM field directly.

    ``actor`` is required for authentication and authorization only. The PRD
    does not make an update conditional on who created the exam, so the actor's
    identity is not passed to the service and cannot influence the outcome.

    Transaction ownership follows Issue #64: the service flushes and rolls back
    on database failure, and this route commits once, after a successful return.
    """

    try:
        exam = update_exam(db, exam_id=exam_id, request=request)
        # The service flushed but did not commit; the route owns the commit.
        db.commit()
    except ExamUpdateNotFoundError:
        # Raised before any write, so there is nothing to discard. The rollback
        # still runs to release the row lock taken by the retrieval query.
        db.rollback()
        raise _exam_not_found() from None
    except ExamUpdateLockedError:
        # Also raised before any write; the rollback releases the row lock.
        db.rollback()
        raise _exam_locked() from None
    except (ExamUpdateDurationError, ExamUpdateWindowError):
        # Semantic validation failures. The service validates before mutating
        # the ORM object, so nothing was written, but the row lock is released.
        db.rollback()
        raise _invalid_update() from None
    except SQLAlchemyError:
        # The service already rolled back for its own database failures. A failed
        # commit lands here instead, so this rollback discards any partially
        # applied update. A second rollback is a harmless no-op.
        db.rollback()
        raise _update_failed() from None
    except Exception:
        # Anything else is a defect this route does not understand, so it is not
        # translated into an HTTP response: the exception propagates unchanged
        # and the server's own error handling decides what the client sees. The
        # rollback still runs first, so an unexpected failure cannot leave a
        # partially applied update or a session holding a failed unit of work.
        db.rollback()
        raise

    return ExamResponse.model_validate(exam)


@router.post(
    "/exams/{exam_id}/publication",
    response_model=ExamResponse,
    status_code=status.HTTP_200_OK,
)
def publish_exam_route(
    exam_id: int,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> ExamResponse:
    """Publish one exam and return its updated representation.

    ``POST`` is the method for this action because publication is not a
    representation replacement (``PUT``) and not a partial field edit
    (``PATCH``): it is a lifecycle transition on a sub-resource of the exam. The
    path names that sub-resource explicitly so the operation cannot be confused
    with a configuration update on ``/exams/{exam_id}``.

    The route owns no business rule. Eligibility, the FR-08 validation, and the
    ``Created -> Published`` transition are all decided by
    ``app.services.exam_publication.publish_exam``. The handler never reads
    ``Exam.status``, never reads a question or option, and never writes an ORM
    field. It does not create invitations, registrations, or attempts, and it
    sends no notification: those are separate steps the PRD assigns elsewhere
    (section 5.1 steps 5 and 6).

    ``actor`` is required for authentication and authorization only. The PRD does
    not make publication conditional on who created the exam, so the actor's
    identity is not passed to the service and cannot influence the outcome.

    Transaction ownership follows the established convention: the service flushes
    and rolls back on database failure, and this route commits once, after a
    successful return. Every failure path rolls back explicitly, so a failed
    publication never leaves the exam in a changed state.

    A repeat publication of an already-``Published`` exam is rejected with 409.
    That is the service's conservative reading of a case the approved PRD does
    not settle, not an explicit PRD requirement; see the module note in
    ``app.services.exam_publication``.
    """

    try:
        exam = publish_exam(db, exam_id=exam_id)
        # The service flushed but did not commit; the route owns the commit.
        db.commit()
    except ExamPublishNotFoundError:
        # Raised before any write, so there is nothing to discard. The rollback
        # still runs to release the row lock taken by the retrieval query.
        db.rollback()
        raise _publish_not_found() from None
    except ExamPublishIneligibleStateError:
        # Also raised before any write; the rollback releases the row lock.
        db.rollback()
        raise _publish_ineligible() from None
    except ExamPublishValidationFailedError as error:
        # The service validates before mutating the ORM object, so nothing was
        # written. The rollback releases the row lock and guarantees the exam
        # stays in Created, which is FR-08's failure contract.
        db.rollback()
        raise _publish_validation_failed(error) from None
    except SQLAlchemyError:
        # The service already rolled back for its own database failures. A failed
        # commit lands here instead, so this rollback discards any partially
        # applied status change. A second rollback is a harmless no-op.
        db.rollback()
        raise _publish_failed() from None
    except Exception:
        # Anything else is a defect this route does not understand, so it is not
        # translated into an HTTP response: the exception propagates unchanged
        # and the server's own error handling decides what the client sees. The
        # rollback still runs first, so an unexpected failure cannot leave a
        # partially applied publication or a session holding a failed unit of
        # work.
        db.rollback()
        raise

    return ExamResponse.model_validate(exam)


@router.post(
    "/exams/{exam_id}/invitations",
    response_model=CandidateInvitationResponse,
    status_code=status.HTTP_201_CREATED,
)
def register_candidate_route(
    exam_id: int,
    request: CandidateInvitationRequest,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> CandidateInvitationResponse:
    """Register one candidate for one exam and return their invitation token.

    ``POST`` is the method because this creates a new invitation resource on every
    call. The path names the parent exam explicitly, so the operation cannot be
    confused with a configuration update on ``/exams/{exam_id}`` or with the
    publication transition on ``/exams/{exam_id}/publication``.

    The route owns no business rule. Candidate matching and safe reuse, phone
    normalization, question-selection validation, snapshot validation, token
    generation, and the atomic savepoint are all decided by
    ``app.services.candidate_registration.register_candidate_for_exam``. The
    handler never queries ``Candidate``, ``ExamQuestion``, or ``ExamInvitation``
    itself, and it never writes an ORM field.

    Path versus body exam id
    ------------------------
    The path id is authoritative. ``CandidateInvitationRequest`` still carries an
    ``exam_id`` field from the Issue #79 contract, so a body value that disagrees
    with the path is rejected with 422 before the service runs. The field is not
    silently overridden: registering the candidate against a different exam than
    the caller named would create an invitation for the wrong exam.

    Invitation expiry
    -----------------
    ``expires_at`` is the target exam's persisted ``available_until``, read from
    the exam the service already loaded. The approved product decision for this
    field is that an invitation expires when its exam's link window closes; no
    separate expiry policy is calculated here. ``invitation_validation`` continues
    to enforce both the stored invitation expiry and the exam window.

    Invitation token
    ----------------
    The raw token is returned exactly once, in this response, so HR can copy it
    and distribute the invitation manually (PRD section 5.1 step 6, DD-13). The
    Backend composes no URL: the approved PRD and the Frontend contract define no
    candidate route or link base. Only the token digest is persisted, and the
    token is never logged, audited, or echoed in an error (NFR-08). For that
    reason this handler deliberately does not log the response body.

    Authorization
    -------------
    ``get_authenticated_hr`` admits all three persisted HR roles, because the
    approved PRD role table gives every HR role the same assessment-area
    permissions. ``get_hr_management_actor`` is not used: it is scoped to account
    management and would wrongly exclude ordinary ``HR``. Technical Support cannot
    reach this handler, because that identity authenticates through the separate
    Technical Support boundary and never resolves to an ``AuthenticatedHR``.

    No exam-status gate is applied. The PRD workflow (section 5.1 steps 5-7) has HR
    register candidates while the exam is still ``Created`` and publish afterwards,
    so requiring ``Published`` here would contradict the documented flow.

    Transaction ownership
    ---------------------
    The service flushes and never commits. This route commits exactly once after a
    successful return, so one registration is one committed unit of work. Every
    failure path rolls back explicitly, including a failed commit, so a rejected
    registration leaves no candidate, invitation, or question snapshot.
    """

    # The path is authoritative; a disagreeing body id is refused, never ignored.
    if request.exam_id != exam_id:
        raise _registration_exam_mismatch()

    # The approved decision: an invitation expires when its exam's window closes.
    # The exam is loaded once here so the route can supply that persisted value;
    # the service re-checks existence and still raises its own not-found error.
    # This is one extra primary-key lookup, which is the cost of keeping the
    # Issue #80 service's explicit-expiry contract unchanged.
    try:
        exam = db.get(Exam, exam_id)
    except SQLAlchemyError:
        db.rollback()
        raise _registration_failed() from None
    if exam is None:
        db.rollback()
        raise _registration_exam_not_found()

    try:
        response = register_candidate_for_exam(
            db,
            request,
            expires_at=exam.available_until,
        )
        # The service flushed but did not commit; the route owns the commit.
        db.commit()
    except ExamNotFoundError:
        # Raised before any write, so there is nothing to discard.
        db.rollback()
        raise _registration_exam_not_found() from None
    except CandidateIdentityConflictError:
        # Raised after the read-only checks but before the write savepoint, so no
        # candidate or invitation row was created.
        db.rollback()
        raise _registration_identity_conflict() from None
    except InvalidQuestionSelectionError:
        # Also raised during the read-only checks; nothing was written.
        db.rollback()
        raise _registration_invalid() from None
    except InvitationTokenUnavailableError:
        # The service's own savepoint already discarded the partial invitation.
        db.rollback()
        raise _registration_token_unavailable() from None
    except SQLAlchemyError:
        # The service already rolled back for its own database failures. A failed
        # commit lands here instead, so this rollback discards any partially
        # persisted candidate, invitation, or selection. A second rollback is a
        # harmless no-op.
        db.rollback()
        raise _registration_failed() from None
    except Exception:
        # Anything else is a defect this route does not understand, so it is not
        # translated into an HTTP response: the exception propagates unchanged and
        # the server's own error handling decides what the client sees. The
        # rollback still runs first, so an unexpected failure cannot leave a
        # partial registration or a session holding a failed unit of work.
        db.rollback()
        raise

    return response


@router.post(
    "/exams/{exam_id}/cancellation",
    response_model=ExamResponse,
    status_code=status.HTTP_200_OK,
)
def cancel_exam_route(
    exam_id: int,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> ExamResponse:
    """Cancel one exam and return its updated representation.

    ``POST`` is the method because cancellation is a lifecycle transition on a
    sub-resource of the exam, not a representation replacement (``PUT``) and not
    a field edit (``PATCH``). The path names that sub-resource explicitly, so the
    operation cannot be confused with a configuration update on
    ``/exams/{exam_id}`` or with the publication transition on
    ``/exams/{exam_id}/publication``.

    The route owns no business rule. Which exam states are cancellable, which
    attempt states move, the exam-first lock order, the ascending-id attempt
    walk, the recording finalization, and the idempotent return are all decided
    by ``app.services.exam_cancellation.cancel_exam``. The handler never reads
    ``Exam.status``, never queries ``AssessmentAttempt``, never writes an ORM
    field, and never inspects a recording. It also creates no attempt event: the
    approved PRD event list defines none for cancellation, and the service
    records none.

    No request body
    ---------------
    The handler declares no body parameter, so FastAPI reads no payload from the
    request. A client cannot supply an attempt id, an attempt status, a target
    exam status, or a cancellation timestamp: the path id is the only input, and
    every other value is decided server-side. A body sent anyway is ignored
    rather than trusted, which is the same contract the publication route has.

    ``actor`` is required for authentication and authorization only. The PRD does
    not make cancellation conditional on who created the exam, so the actor's
    identity is not passed to the service and cannot influence the outcome.

    Authorization
    -------------
    ``get_authenticated_hr`` admits all three persisted HR roles: ``HR``,
    ``HRAdmin``, and ``HRManagement``. ``get_hr_management_actor`` is deliberately
    not used: it is scoped to account management and would wrongly exclude the
    ordinary ``HR`` role from cancelling an exam. Technical Support cannot reach
    this handler, because that identity authenticates through the separate
    Technical Support boundary and never resolves to an ``AuthenticatedHR``.

    Idempotency
    -----------
    A repeat cancellation of an already-``Cancelled`` exam is a success, not a
    conflict: the service returns the exam unchanged and this route answers 200
    with status ``Cancelled``. That follows the service's contract and keeps a
    retried request safe.

    Transaction ownership
    ---------------------
    The service flushes and never commits. This route commits exactly once after
    a successful return, so one cancellation is one committed unit of work, and
    the exam status, the attempt statuses, and the closed recording sources are
    committed together or not at all.

    Every failure path rolls back explicitly, including a failed commit. The
    service isolates its own writes in a savepoint, so a recording-finalization
    failure has already discarded the partial cancellation; the rollback here
    then releases the exam row lock and guarantees the exam is left in its
    pre-cancellation state. A second rollback is a harmless no-op.
    """

    try:
        exam = cancel_exam(db, exam_id=exam_id)
        # The service flushed but did not commit; the route owns the commit.
        db.commit()
    except ExamCancellationNotFoundError:
        # Raised before any write, so there is nothing to discard. The rollback
        # still runs to release the row lock taken by the retrieval query.
        db.rollback()
        raise _cancellation_not_found() from None
    except ExamCancellationRecordingFinalizationError:
        # Raised from inside the service's savepoint, which it already rolled
        # back, so no partial cancellation survives. This rollback releases the
        # exam row lock and leaves the session usable.
        db.rollback()
        raise _cancellation_recording_failed() from None
    except SQLAlchemyError:
        # The service already rolled back for its own database failures. A failed
        # commit lands here instead, so this rollback discards any partially
        # applied status change. A second rollback is a harmless no-op.
        db.rollback()
        raise _cancellation_failed() from None
    except Exception:
        # Anything else is a defect this route does not understand, so it is not
        # translated into an HTTP response: the exception propagates unchanged
        # and the server's own error handling decides what the client sees. The
        # rollback still runs first, so an unexpected failure cannot leave a
        # partially applied cancellation or a session holding a failed unit of
        # work.
        db.rollback()
        raise

    return ExamResponse.model_validate(exam)
