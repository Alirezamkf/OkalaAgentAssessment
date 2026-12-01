"""Exam configuration endpoints (Issue #64).

This module exposes exam creation to HR. The handler is deliberately thin: it
authenticates, delegates every rule to the Issue #62 schema and the Issue #63
service, and translates domain failures into fixed responses. It does not
re-validate the duration range, the availability window, the name rules, or the
name allocation sequence, because those already live in exactly one place.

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

Technical Support cannot reach this handler at all: ``get_authenticated_hr``
only ever resolves an HR session to an ``AuthenticatedHR``, so a Technical
Support token fails at authentication with the dependency's own 401 rather than
being filtered here.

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
from app.schemas.exam import ExamCreateRequest, ExamResponse
from app.services.exam_creation import create_exam
from app.services.exam_name import ExamNameConflictError
from app.services.hr_session import AuthenticatedHR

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
