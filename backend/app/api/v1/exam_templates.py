"""ExamTemplate lifecycle endpoints: list, create, read, update, delete.

This module exposes management of the reusable ``ExamTemplate`` record itself.
Question authoring inside a template lives in
``app.api.v1.exam_template_questions`` and is not duplicated here.

Every handler is deliberately thin: it authenticates, passes the path ids and the
authenticated actor to the corresponding service, and translates domain failures
into fixed responses. It re-validates nothing.

Why the routes own no rule
--------------------------
The field rules, the template lookup, the question count, the reference check that
blocks a delete, the authorization check, and the persistence itself all live in
``app.services.exam_template_listing``, ``app.services.exam_template_creation``,
``app.services.exam_template_update``, and
``app.services.exam_template_deletion``. Duplicating any of them here would create
a second definition that could drift from the service, so the handlers never
count questions, never compare fields, and never write an ORM field.

PRD position
------------
The approved PRD does not describe a reusable template as a product concept.
Templates are the architectural layer from Issues #12/#13, confirmed as the
reusable question source by Issue #338. The PRD therefore supplies no
template-level field rules, and these routes invent none.

Authorization
-------------
``get_authenticated_hr`` is the dependency, and it admits all three persisted HR
roles: ``HR``, ``HRAdmin``, and ``HRManagement``. This follows the Issue #37
interpretation of the approved PRD role table (page 3): the PRD's single generic
"HR Admin" role stands for the assessment permissions of every persisted HR role,
so managing a template is not restricted to one of them.

``get_hr_management_actor`` is deliberately not used. It is scoped to account
management, where only ``HRAdmin`` and ``HRManagement`` may act, and it would
wrongly exclude the ordinary ``HR`` role from managing templates.

Technical Support cannot reach these handlers at all: ``get_authenticated_hr``
only ever resolves an HR session to an ``AuthenticatedHR``, so a Technical
Support token fails at authentication with the dependency's own 401 rather than
being filtered here. A Candidate identity has no staff session at all and fails
the same way. That matches the PRD role table, which gives Technical Support
technical logs only and no exam content authority.

The services still run ``require_template_management_access`` before their first
database read. That keeps authorization in one place and means an identity that
somehow reached a service without a usable persisted role is refused there rather
than trusted here.

Ownership
---------
No route restricts an operation to the template's creator. The PRD states no such
rule and none is enforced anywhere in ``app/`` for template content, so
``created_by_hr_user_id`` is recorded and preserved but is not an access rule.

Candidate Snapshot architecture (Issue #338)
--------------------------------------------
These endpoints manage ``ExamTemplate``, ``ExamTemplateQuestion``, and
``ExamTemplateQuestionOption`` records only. None of them creates, reads, or
modifies a Candidate Snapshot: snapshots are invitation-owned
``ExamQuestion``/``ExamQuestionOption`` rows written during candidate registration,
and they hold their own copies of the selected content with no foreign key back to
a template. Creating, editing, or deleting a template therefore cannot alter an
existing snapshot, and an existing snapshot does not lock the template. No Exam
Snapshot layer is introduced.

Transaction ownership
---------------------
The services flush and return; they never commit. Each write route owns the
commit, so a successful change is exactly one committed unit of work. Every
failure path rolls back explicitly:

* ``ExamTemplateAuthorizationError``, ``ExamTemplateNotFoundError``,
  ``ExamTemplateInUseError``, and the validation errors are raised before or
  during the write, and the services roll back for the database failures they
  handle themselves. The routes roll back anyway: a second rollback is a harmless
  no-op, and it guarantees the session is never left holding a partially applied
  change.
* ``SQLAlchemyError`` covers ``IntegrityError`` and a failed commit, so a
  partially persisted change cannot survive.
* Any other exception is rolled back and then re-raised unchanged. It is never
  translated into a response, so an unexpected defect is not disguised as a client
  error and its details are not echoed to the caller.

Error responses are fixed strings. No exception text, SQL, constraint name,
internal path, or stack trace reaches the client, and a database constraint
failure is reported as a server error rather than being disguised as a 422.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.database.connection import get_db
from app.schemas.exam_template import (
    ExamTemplateCreate,
    ExamTemplateListResponse,
    ExamTemplateResponse,
    ExamTemplateUpdate,
)
from app.services.exam_template_creation import (
    ExamTemplateValidationError,
    create_exam_template,
)
from app.services.exam_template_deletion import (
    ExamTemplateDeletionError,
    ExamTemplateInUseError,
    delete_exam_template,
)
from app.services.exam_template_listing import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    get_exam_template,
    list_exam_templates,
)
from app.services.exam_template_question_creation import (
    ExamTemplateAuthorizationError,
    ExamTemplateNotFoundError,
)
from app.services.exam_template_update import (
    ExamTemplateImmutableFieldError,
    ExamTemplateUpdateValidationError,
    update_exam_template,
)
from app.services.user_session import AuthenticatedHR

router = APIRouter(prefix="/api/v1", tags=["exam-templates"])


def _forbidden() -> HTTPException:
    """Return a fresh 403 for a caller that may not manage templates.

    A shared exception instance would retain request state across requests, so
    every failure builds its own. The detail is fixed and says nothing about which
    role was held or which permission was missing.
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


def _invalid_template() -> HTTPException:
    """Return a fresh 422 for a template that violates a field rule.

    The service raises this for rules it checks itself, such as a name that is
    blank after trimming, which the request schema cannot detect on its own. The
    detail names no submitted value, so no client input is reflected back.
    """

    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="Exam template is invalid",
    )


def _template_in_use() -> HTTPException:
    """Return a fresh 409 for a template that an Exam still references.

    A conflict rather than a client error: the request is well formed and the
    template exists, but the current state of the data forbids the delete. The
    detail is fixed and does not say which exam or how many, so nothing about
    other records is disclosed.
    """

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Exam template is still in use",
    )


def _creation_failed() -> HTTPException:
    """Return a fresh 500 for a persistence failure.

    The detail is fixed and generic: a client learns that the template was not
    created, and nothing about the database, the constraint, or the query.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Exam template could not be created",
    )


def _listing_failed() -> HTTPException:
    """Return a fixed, generic response for a database read failure."""

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Exam templates could not be listed",
    )


def _read_failed() -> HTTPException:
    """Return a fixed, generic response for a single-template read failure."""

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Exam template could not be read",
    )


def _update_failed() -> HTTPException:
    """Return a fresh 500 for a persistence failure during an update.

    Fixed and generic, like the creation failure: nothing about the database, the
    statement, or the driver reaches the client.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Exam template could not be updated",
    )


def _deletion_failed() -> HTTPException:
    """Return a fresh 500 for a persistence failure during a deletion.

    Fixed and generic, like the other persistence failures: the client learns only
    that the template was not deleted, and nothing about the database, the
    statement, the constraint, or the driver.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Exam template could not be deleted",
    )


@router.get(
    "/exam-templates",
    response_model=ExamTemplateListResponse,
    status_code=status.HTTP_200_OK,
)
def list_exam_templates_route(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> ExamTemplateListResponse:
    """Return one page of templates with their actual question counts.

    The envelope carries ``items``, ``total``, ``page``, and ``page_size``, the
    same shape ``GET /api/v1/accounts`` uses, so a client pages both the same way.
    ``total`` counts every template, not just the page.

    The route delegates authorization, ordering, counting, and response
    construction to the listing service. It performs no writes and leaves
    transaction ownership with the caller.

    ``question_count`` is counted from ``exam_template_questions`` rows. It is not
    a stored counter and it is not derived from Candidate Snapshots, which belong
    to invitations rather than to the template.
    """

    try:
        items, total = list_exam_templates(
            db, actor, page=page, page_size=page_size
        )
    except ExamTemplateAuthorizationError:
        raise _forbidden() from None
    except SQLAlchemyError:
        raise _listing_failed() from None

    return ExamTemplateListResponse(
        items=items, total=total, page=page, page_size=page_size
    )


@router.post(
    "/exam-templates",
    response_model=ExamTemplateResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_exam_template_route(
    request: ExamTemplateCreate,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> ExamTemplateResponse:
    """Create one template owned by the authenticated HR actor.

    The creator comes from the authenticated session, never from the body:
    ``ExamTemplateCreate`` has no ``created_by_hr_user_id`` field, and extra fields
    are rejected with a 422. A client therefore cannot create a template on
    someone else's behalf, and there is no way to spoof the creator.

    The response is the persisted template with its question count, which is zero
    for a new template because this route creates no question.
    """

    try:
        template = create_exam_template(db, actor, request=request)
        # The service flushed but did not commit; the route owns the commit.
        db.commit()
    except ExamTemplateAuthorizationError:
        # Raised before any write, so there is nothing to discard.
        db.rollback()
        raise _forbidden() from None
    except ExamTemplateValidationError:
        # The service validates before mutating anything, so nothing was written.
        db.rollback()
        raise _invalid_template() from None
    except SQLAlchemyError:
        # The service already rolled back for its own database failures. A failed
        # commit lands here instead, so this rollback discards any partially
        # persisted template.
        db.rollback()
        raise _creation_failed() from None
    except Exception:
        # Anything else is a defect this route does not understand, so it is not
        # translated into an HTTP response: the exception propagates unchanged and
        # the server's own error handling decides what the client sees. The
        # rollback still runs first, so an unexpected failure cannot leave a
        # partially persisted template or a session holding a failed unit of work.
        db.rollback()
        raise

    return template


@router.get(
    "/exam-templates/{template_id}",
    response_model=ExamTemplateResponse,
    status_code=status.HTTP_200_OK,
)
def get_exam_template_route(
    template_id: int,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> ExamTemplateResponse:
    """Return one template's details, including its actual question count.

    The route delegates authorization, existence, counting, and response
    construction to the listing service. It performs no writes and leaves
    transaction ownership with the caller.

    A template that does not exist is reported as a 404. The detail does not echo
    the requested id.
    """

    try:
        return get_exam_template(db, actor, template_id=template_id)
    except ExamTemplateAuthorizationError:
        raise _forbidden() from None
    except ExamTemplateNotFoundError:
        raise _template_not_found() from None
    except SQLAlchemyError:
        raise _read_failed() from None


@router.patch(
    "/exam-templates/{template_id}",
    response_model=ExamTemplateResponse,
    status_code=status.HTTP_200_OK,
)
def update_exam_template_route(
    template_id: int,
    request: ExamTemplateUpdate,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> ExamTemplateResponse:
    """Apply a partial update to one template's name and description.

    ``PATCH`` is the method for a partial update: every field in
    ``ExamTemplateUpdate`` is optional and an omitted field keeps its persisted
    value. ``PUT`` would imply a full replacement, which this contract is not.

    Only ``name`` and ``description`` are updatable. The creator, the primary key,
    and the timestamps are absent from the contract, and the service refuses them
    independently, so ownership cannot be rewritten through this route.

    ``updated_at`` is refreshed by the column's ``onupdate`` on any real write. An
    empty payload is a no-op and leaves it untouched, so a request that changed
    nothing does not look like a modification.

    Editing a template cannot reach an existing Candidate Snapshot: snapshots are
    invitation-owned copies with no foreign key back to the template, and this
    route adds no propagation query or write. An existing snapshot does not lock
    the template either, per Issue #338.

    Transaction ownership follows the other template routes: the service flushes
    and rolls back on database failure, and this route commits once, after a
    successful return.
    """

    try:
        template = update_exam_template(
            db, actor, template_id=template_id, request=request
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
    except (ExamTemplateImmutableFieldError, ExamTemplateUpdateValidationError):
        # Both are raised before the database is touched, so nothing was written.
        db.rollback()
        raise _invalid_template() from None
    except SQLAlchemyError:
        # The service already rolled back for its own database failures. A failed
        # commit lands here instead, so this rollback discards any partially
        # applied update.
        db.rollback()
        raise _update_failed() from None
    except Exception:
        # Anything else is a defect this route does not understand, so it is not
        # translated into an HTTP response: the exception propagates unchanged and
        # the server's own error handling decides what the client sees. The
        # rollback still runs first, so an unexpected failure cannot leave a
        # partially applied update or a session holding a failed unit of work.
        db.rollback()
        raise

    return template


@router.delete(
    "/exam-templates/{template_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_exam_template_route(
    template_id: int,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> Response:
    """Delete one template and its question bank, if no Exam references it.

    ``204 No Content`` is the success response because there is nothing left to
    return: the template and its questions are gone, and echoing the deleted
    content back would hand the caller a copy of data it just removed. The body is
    empty, so no response model is declared.

    Deletion is physical, not archival. No archive column exists and none is added:
    the approved PRD defines no template archival policy, and a template with no
    exams can simply be deleted.

    A template that an Exam still references is refused with 409 rather than
    deleted. ``exams.exam_template_id`` is a real foreign key, so the database
    would reject the delete anyway; the service checks first so the caller gets a
    clear conflict instead of a 500. The dependency is also a product one: an
    exam's publication validation and its candidate registration both require the
    source template to exist, so deleting it would make a ``Created`` exam
    unpublishable and unable to gain further invitations. The caller must remove or
    reassign the dependent exams first.

    Deleting a template cannot reach candidate evidence. A Candidate Snapshot is an
    invitation-owned ``ExamQuestion``/``ExamQuestionOption`` copy with no foreign
    key back to the template, so every existing snapshot, attempt, answer, and
    score is untouched by this route.

    Transaction ownership follows the other template routes: the service flushes
    and rolls back on database failure, and this route commits once, after a
    successful return.
    """

    try:
        delete_exam_template(db, actor, template_id=template_id)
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
    except ExamTemplateInUseError:
        # Raised before any delete, so nothing was removed.
        db.rollback()
        raise _template_in_use() from None
    except ExamTemplateDeletionError:
        # Any other domain failure from the deletion service. Nothing was removed,
        # so the rollback only releases the reads.
        db.rollback()
        raise _deletion_failed() from None
    except SQLAlchemyError:
        # The service already rolled back for its own database failures. A failed
        # commit lands here instead, so this rollback discards any partially
        # applied delete, including a half-removed question bank.
        db.rollback()
        raise _deletion_failed() from None
    except Exception:
        # Anything else is a defect this route does not understand, so it is not
        # translated into an HTTP response: the exception propagates unchanged and
        # the server's own error handling decides what the client sees. The
        # rollback still runs first, so an unexpected failure cannot leave a
        # partially applied delete or a session holding a failed unit of work.
        db.rollback()
        raise

    return Response(status_code=status.HTTP_204_NO_CONTENT)
