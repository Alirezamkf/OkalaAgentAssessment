"""ExamTemplate question listing, creation, update, and deletion endpoints.

This module exposes creation (Issue #71), partial update (Issue #72), and
deletion (Issue #74) of a question inside one reusable ``ExamTemplate`` to
authenticated HR. Every handler is deliberately thin: it authenticates, passes
the path ids and the authenticated actor to the corresponding service, and
translates domain failures into fixed responses. They re-validate nothing.

Why the routes own no rule
--------------------------
The FR-02 content rules, the template lookup, the scoped question lookup, the
duplicate-position checks, the option replacement, the authorization check, and
the persistence itself all live in
``app.services.exam_template_question_creation.create_template_question``,
``app.services.exam_template_question_update.update_template_question``, and
``app.services.exam_template_question_deletion.delete_template_question``.
Duplicating any of them here would create a second definition that could drift
from the service, so the handlers never count options, never compare positions,
never resolve the question's template, and never write an ORM field.

PRD position
------------
FR-02 (page 6) governs the content: mandatory question text, a positive integer
score, 2 to 6 text options, exactly one correct option, and an optional PNG/JPEG
image. The request schema and the service both enforce those rules, and this
route adds none of its own.

FR-03 (page 6) keeps the answer key with HR: it is visible only to HR Admin and
never to a candidate. This endpoint is therefore HR-only and returns the
correctness flags to the authenticated HR caller. No candidate-facing route or
schema is touched, so the answer key cannot leak through this change.

The PRD describes no reusable template, and it does not restrict question
authoring to the template's creator. Templates are an architectural layer from
Issues #12/#13, and ``created_by_hr_user_id`` is recorded but never enforced as
an ownership rule anywhere in ``app/``. This route therefore invents no
creator-only restriction, matching Issue #68's deliberate decision.

Authorization
-------------
``get_authenticated_hr`` is the dependency, and it admits all three persisted HR
roles: ``HR``, ``HRAdmin``, and ``HRManagement``. This follows the Issue #37
interpretation of the approved PRD role table (page 3): the PRD's single generic
"HR Admin" role stands for the assessment permissions of every persisted HR
role, so authoring a question is not restricted to one of them.

``get_hr_management_actor`` is deliberately not used. It is scoped to account
management, where only ``HRAdmin`` and ``HRManagement`` may act, and it would
wrongly exclude the ordinary ``HR`` role from authoring questions.

Technical Support cannot reach this handler at all: ``get_authenticated_hr``
only ever resolves an HR session to an ``AuthenticatedHR``, so a Technical
Support token fails at authentication with the dependency's own 401 rather than
being filtered here. That matches the PRD role table, which gives Technical
Support technical logs only and no exam content authority.

The service still runs ``require_template_management_access`` before its first
database read. That keeps authorization in one place and means an identity that
somehow reached the service without a usable persisted role is refused there
rather than trusted here.

Identity
--------
The actor is resolved from persisted server-side session state. No request field
can supply an actor id or a role: ``ExamTemplateQuestionCreate`` forbids extra
fields, so a payload that tries is rejected with a 422 instead of being trusted
or silently ignored.

Transaction ownership
---------------------
The Issue #68 service flushes and returns the ORM object; it never commits. The
route owns the commit, so a successful creation is exactly one committed unit of
work. Every failure path rolls back explicitly:

* ``ExamTemplateAuthorizationError``, ``ExamTemplateNotFoundError``, and the
  validation/position errors are raised before or during the write, and the
  service rolls back for the database failures it handles itself. The route
  rolls back anyway: a second rollback is a harmless no-op, and it guarantees the
  session is never left holding a partially flushed question.
* ``SQLAlchemyError`` covers ``IntegrityError`` and a failed commit, so a
  partially persisted question cannot survive.
* Any other exception is rolled back and then re-raised unchanged. It is never
  translated into a response, so an unexpected defect is not disguised as a
  client error and its details are not echoed to the caller.

Error responses are fixed strings. No exception text, SQL, constraint name,
internal path, or stack trace reaches the client, and a database constraint
failure is reported as a server error rather than being disguised as a 422.
"""

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.database.connection import get_db
from app.schemas.exam_template_question import (
    ExamTemplateQuestionCreate,
    ExamTemplateQuestionResponse,
)
from app.schemas.exam_template_question_update import ExamTemplateQuestionUpdate
from app.services.exam_template_question_creation import (
    ExamTemplateAuthorizationError,
    ExamTemplateNotFoundError,
    ExamTemplateQuestionPositionConflictError,
    ExamTemplateQuestionValidationError,
    create_template_question,
)
from app.services.exam_template_question_deletion import delete_template_question
from app.services.exam_template_question_listing import list_template_questions
from app.services.exam_template_question_update import (
    ExamTemplateQuestionNotFoundError,
    ExamTemplateQuestionOptionPositionConflictError,
    update_template_question,
)
from app.services.user_session import AuthenticatedHR

router = APIRouter(prefix="/api/v1", tags=["exam-templates"])


def _forbidden() -> HTTPException:
    """Return a fresh 403 for a caller that may not author template content.

    A shared exception instance would retain request state across requests, so
    every failure builds its own. The detail is fixed and says nothing about
    which role was held or which permission was missing.
    """

    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Forbidden",
    )


def _template_not_found() -> HTTPException:
    """Return a fresh 404 for an unknown template id.

    The detail does not echo the requested id, so the response says only that no
    such template exists.
    """

    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Exam template not found",
    )


def _invalid_question() -> HTTPException:
    """Return a fresh 422 for a question that violates an FR-02 content rule.

    The service raises this for rules it checks itself, such as a non-boolean
    correctness flag or a duplicate option position, which the request schema
    does not detect. The detail names no submitted value, so no client input is
    reflected back.
    """

    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="Exam template question is invalid",
    )


def _position_conflict() -> HTTPException:
    """Return a fresh 409 for a question position already used in the template.

    The detail is fixed and does not say which question holds the position, so
    nothing about other template content is disclosed.
    """

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Conflict",
    )


def _creation_failed() -> HTTPException:
    """Return a fresh 500 for a persistence failure.

    The detail is fixed and generic: a client learns that the question was not
    created, and nothing about the database, the constraint, or the query.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Exam template question could not be created",
    )


def _listing_failed() -> HTTPException:
    """Return a fixed, generic response for a database read failure."""

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Exam template questions could not be listed",
    )


def _question_not_found() -> HTTPException:
    """Return a fresh 404 for a question that is not in the named template.

    The service's lookup is scoped by ``(question id, template id)``, so a
    question that exists in a different template reports this same error. The
    route keeps that contract rather than distinguishing the two cases: saying
    "this question exists, but not in your template" would disclose another
    template's content. The detail does not echo either id.
    """

    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Exam template question not found",
    )


def _invalid_update() -> HTTPException:
    """Return a fresh 422 for an update that violates an FR-02 content rule.

    The service raises this for rules it checks itself, such as a non-boolean
    correctness flag, a duplicate option position, or an invalid replacement
    collection, which the request schema does not detect on its own. The detail
    names no submitted value, so no client input is reflected back.
    """

    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="Exam template question is invalid",
    )


def _option_position_conflict() -> HTTPException:
    """Return a fresh 409 for a replacement collection that reuses a position.

    Distinct from the question-position conflict in meaning, but the same status
    and the same fixed detail: both say only that the request conflicts with
    existing state, and neither says what that state is.
    """

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Conflict",
    )


def _update_failed() -> HTTPException:
    """Return a fresh 500 for a persistence failure during an update.

    Fixed and generic, like the creation failure: nothing about the database,
    the statement, or the driver reaches the client.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Exam template question could not be updated",
    )


def _deletion_failed() -> HTTPException:
    """Return a fresh 500 for a persistence failure during a deletion.

    Fixed and generic, like the creation and update failures: the client learns
    only that the question was not deleted, and nothing about the database, the
    statement, the constraint, or the driver.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Exam template question could not be deleted",
    )


@router.get(
    "/exam-templates/{exam_template_id}/questions",
    response_model=list[ExamTemplateQuestionResponse],
    status_code=status.HTTP_200_OK,
)
def list_exam_template_questions_route(
    exam_template_id: int,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> list[ExamTemplateQuestionResponse]:
    """Return the HR question and answer-key view for one template.

    The route delegates authorization, template existence, question scoping,
    ordering, and response construction to the listing service. It performs no
    writes and leaves transaction ownership with the caller.
    """

    try:
        return list_template_questions(db, actor, exam_template_id=exam_template_id)
    except ExamTemplateAuthorizationError:
        raise _forbidden() from None
    except ExamTemplateNotFoundError:
        raise _template_not_found() from None
    except SQLAlchemyError:
        raise _listing_failed() from None


@router.post(
    "/exam-templates/{exam_template_id}/questions",
    response_model=ExamTemplateQuestionResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_exam_template_question_route(
    exam_template_id: int,
    request: ExamTemplateQuestionCreate,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> ExamTemplateQuestionResponse:
    """Create one question and its options inside the template in the path.

    The template association comes from the path, never from the body:
    ``ExamTemplateQuestionCreate`` has no ``exam_template_id`` field, and extra
    fields are rejected. A question can therefore only be created under the
    template the caller named in the URL, and there is no global question-bank
    endpoint.

    The response is the persisted question with its options, including the
    correctness flags. That is safe only because this route is HR-only; the
    candidate-facing schemas are separate and unchanged.
    """

    try:
        question = create_template_question(
            db,
            actor,
            exam_template_id=exam_template_id,
            request=request,
        )
        # The service flushed but did not commit; the route owns the commit.
        db.commit()
    except ExamTemplateAuthorizationError:
        # Raised before any read, so there is nothing to discard.
        db.rollback()
        raise _forbidden() from None
    except ExamTemplateNotFoundError:
        # Also raised before any write.
        db.rollback()
        raise _template_not_found() from None
    except ExamTemplateQuestionValidationError:
        # The service validates before mutating anything, so nothing was written.
        db.rollback()
        raise _invalid_question() from None
    except ExamTemplateQuestionPositionConflictError:
        # Raised by the pre-check, or translated from the unique constraint when
        # a concurrent insert slipped past it. The service already rolled back in
        # the constraint case; a second rollback is a harmless no-op.
        db.rollback()
        raise _position_conflict() from None
    except SQLAlchemyError:
        # The service already rolled back for its own database failures. A failed
        # commit lands here instead, so this rollback discards any partially
        # persisted question or options.
        db.rollback()
        raise _creation_failed() from None
    except Exception:
        # Anything else is a defect this route does not understand, so it is not
        # translated into an HTTP response: the exception propagates unchanged
        # and the server's own error handling decides what the client sees. The
        # rollback still runs first, so an unexpected failure cannot leave a
        # partially persisted question or a session holding a failed unit of
        # work.
        db.rollback()
        raise

    return ExamTemplateQuestionResponse.model_validate(question)


@router.patch(
    "/exam-templates/{exam_template_id}/questions/{question_id}",
    response_model=ExamTemplateQuestionResponse,
    status_code=status.HTTP_200_OK,
)
def update_exam_template_question_route(
    exam_template_id: int,
    question_id: int,
    request: ExamTemplateQuestionUpdate,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> ExamTemplateQuestionResponse:
    """Apply a partial update to one question inside the template in the path.

    ``PATCH`` is the method for a partial update: every field in
    ``ExamTemplateQuestionUpdate`` is optional and an omitted field keeps its
    persisted value. ``PUT`` would imply a full replacement, which this contract
    is not.

    The route owns no business rule. The template lookup, the scoped question
    lookup, the FR-02 content rules, the option replacement, the position
    conflicts, and the authorization check are all decided by
    ``app.services.exam_template_question_update.update_template_question``. The
    handler never reads ``ExamTemplateQuestion``, never compares positions, and
    never writes an ORM field.

    Both path ids are passed through unchanged, so the service's scoped lookup
    stays authoritative: a question that belongs to another template is simply
    not found, and is reported as a 404 rather than being updated or disclosed.

    FR-01 is not applied here. The PRD's historical edit lock (page 6, section
    7.1) locks the questions, the answer key, the duration, and the window of an
    actual exam once its first attempt enters ``In Progress``. A reusable
    template has no attempts and the PRD describes no lock on template content,
    so applying that rule here would invent a restriction. The exam-level lock
    remains in ``app.services.exam_update``.

    Editing a template question cannot reach an existing exam: an exam holds
    independent ``ExamQuestion``/``ExamQuestionOption`` copies with no foreign key
    back to the template, and this route adds no propagation query or write.

    Transaction ownership follows Issue #71: the service flushes and rolls back
    on database failure, and this route commits once, after a successful return.
    """

    try:
        question = update_template_question(
            db,
            actor,
            exam_template_id=exam_template_id,
            question_id=question_id,
            request=request,
        )
        # The service flushed but did not commit; the route owns the commit.
        db.commit()
    except ExamTemplateAuthorizationError:
        # Raised before any read, so there is nothing to discard.
        db.rollback()
        raise _forbidden() from None
    except ExamTemplateNotFoundError:
        # Raised before any write.
        db.rollback()
        raise _template_not_found() from None
    except ExamTemplateQuestionNotFoundError:
        # Covers both a missing question and one owned by another template; the
        # service scopes the lookup and reports them identically on purpose.
        db.rollback()
        raise _question_not_found() from None
    except ExamTemplateQuestionValidationError:
        # The service validates before mutating anything, so nothing was written.
        db.rollback()
        raise _invalid_update() from None
    except ExamTemplateQuestionPositionConflictError:
        # Raised by the pre-check, or translated from the unique constraint when
        # a concurrent change slipped past it. The service already rolled back in
        # the constraint case; a second rollback is a harmless no-op.
        db.rollback()
        raise _position_conflict() from None
    except ExamTemplateQuestionOptionPositionConflictError:
        # A replacement collection reused an option position. Also raised from
        # the constraint when a concurrent change slipped past the pre-check.
        db.rollback()
        raise _option_position_conflict() from None
    except SQLAlchemyError:
        # The service already rolled back for its own database failures. A failed
        # commit lands here instead, so this rollback discards any partially
        # applied update, including a half-replaced option collection.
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

    return ExamTemplateQuestionResponse.model_validate(question)


@router.delete(
    "/exam-templates/{exam_template_id}/questions/{question_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_exam_template_question_route(
    exam_template_id: int,
    question_id: int,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> Response:
    """Delete one question and its options from the template in the path.

    ``204 No Content`` is the success response because there is nothing left to
    return: the question and its options are gone, and echoing the deleted
    content back would hand the caller a copy of data it just removed. The body
    is empty, so no response model is declared.

    The route owns no rule. The template lookup, the scoped question lookup, the
    authorization check, and the option cascade all belong to
    ``app.services.exam_template_question_deletion.delete_template_question``.
    The handler never resolves the question's template, never loads an option,
    and never writes an ORM field, so there is exactly one definition of what a
    deletion means.

    Both path ids are passed through unchanged, so the service's scoped lookup
    stays authoritative: a question that belongs to another template is simply
    not found and is reported as a 404, identical to a question that does not
    exist at all. The route does not distinguish the two, because doing so would
    disclose that another template holds that id.

    No lock is applied. FR-01 (page 6, section 7.1) locks the questions, the
    answer key, the duration, and the window of an *actual exam* once its first
    attempt enters ``In Progress``. A reusable template has no attempts and the
    PRD states no lock on template content, so this route performs no attempt
    lookup and returns no lock-related 409. Applying that rule here would invent
    a restriction the PRD does not state; the exam-level lock remains in
    ``app.services.exam_update``.

    Deleting template content cannot reach an existing exam: an exam holds
    independent ``ExamQuestion``/``ExamQuestionOption`` copies with no foreign key
    back to the template, and this route adds no propagation query or write.

    Transaction ownership follows Issues #71 and #72: the service flushes and
    rolls back on database failure, and this route commits once, after a
    successful return.
    """

    try:
        delete_template_question(
            db,
            actor,
            exam_template_id=exam_template_id,
            question_id=question_id,
        )
        # The service flushed but did not commit; the route owns the commit.
        db.commit()
    except ExamTemplateAuthorizationError:
        # Raised before any read, so there is nothing to discard.
        db.rollback()
        raise _forbidden() from None
    except ExamTemplateNotFoundError:
        # Raised before any write.
        db.rollback()
        raise _template_not_found() from None
    except ExamTemplateQuestionNotFoundError:
        # Covers both a missing question and one owned by another template; the
        # service scopes the lookup and reports them identically on purpose.
        db.rollback()
        raise _question_not_found() from None
    except SQLAlchemyError:
        # The service already rolled back for its own database failures. A failed
        # commit lands here instead, so this rollback discards any partially
        # applied delete, including a half-removed option collection.
        db.rollback()
        raise _deletion_failed() from None
    except Exception:
        # Anything else is a defect this route does not understand, so it is not
        # translated into an HTTP response: the exception propagates unchanged
        # and the server's own error handling decides what the client sees. The
        # rollback still runs first, so an unexpected failure cannot leave a
        # partially applied delete or a session holding a failed unit of work.
        db.rollback()
        raise

    return Response(status_code=status.HTTP_204_NO_CONTENT)
