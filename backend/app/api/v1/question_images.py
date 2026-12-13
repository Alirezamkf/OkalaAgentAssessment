"""Question-image upload and authorized retrieval endpoints (Issue #196 follow-up).

Two routes, two audiences, one storage service.

``POST /api/v1/question-images``
    HR authoring. Authenticated HR (``HR``/``HRAdmin``/``HRManagement``) uploads a
    PNG or JPEG and receives the opaque ``image_reference`` to attach to a
    template question via the existing
    ``ExamTemplateQuestionCreate.image_reference`` field.

``POST /api/v1/candidates/question-images/{image_reference}``
    Candidate retrieval. The invitation bearer token in the body is the only
    credential, and the image is served only when the reference belongs to a
    snapshot question this candidate's attempt has been served.

Why the retrieval route is a POST
---------------------------------
The candidate's credential is a bearer token, and a token does not belong in a
URL: it lands in browser history, proxy logs, and ``Referer`` headers. Every
token-bearing candidate route in this API (``/invitations/validate``,
``/identity-verification``, ``/consent``, ``/current-question``) already presents
the token in a JSON body, so this route follows that one established contract
instead of inventing a second way to present the same credential. The reference
stays in the path because it is not a credential and is worthless without the
token.

How the response is served
--------------------------
Both routes return bytes with the stored content type and immutably cacheable
headers. The content type comes from the storage service, which derived it by
decoding the image, so it is the actual format rather than a header the uploader
asserted. ``nosniff`` stops a client from reinterpreting the body, and the
sandboxing CSP stops it from loading anything even if it did.

The HR upload route does not commit anything and touches no database: the image
is a stored object, and the row that will reference it is written later by the
existing question routes. That keeps this change out of the question CRUD
contracts entirely.

Identity
--------
Neither route trusts a client-supplied role, actor id, candidate id, invitation
id, or storage location. The HR identity comes from the server-side session
behind ``get_authenticated_hr``; the candidate identity comes only from the token
resolved to an invitation. There is no field in either request body for a client
to steer the actor with, and both bodies forbid extra fields.
"""

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile, status
from sqlalchemy.orm import Session

from app.api.dependencies.question_images import (
    get_question_image_author,
    get_question_image_service,
)
from app.database.connection import get_db
from app.schemas.question_image import (
    CandidateQuestionImageRequest,
    QuestionImageUploadResponse,
)
from app.services.candidate_question_image_authorization import (
    CandidateQuestionImageAuthorizationError,
    authorize_candidate_question_image,
)
from app.services.candidate_reentry import require_active_session, SessionClaimedError
from app.services.user_session import AuthenticatedHR
from app.storage.question_image_interface import (
    QuestionImageReadError,
    QuestionImageWriteError,
)
from app.storage.question_image_service import (
    InvalidQuestionImageError,
    QuestionImageService,
)

router = APIRouter(prefix="/api/v1", tags=["question-images"])

UPLOAD_PATH = "/question-images"
HR_RETRIEVAL_PATH = "/question-images/{image_reference}"
CANDIDATE_RETRIEVAL_PATH = "/candidates/question-images/{image_reference}"

# Shared response headers for bytes that are private and must not be sniffed.
_IMAGE_HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
}

# One refusal for every candidate case. The detail never varies with the reason,
# so a caller cannot distinguish a reference that does not exist from one that
# belongs to another candidate, from one that belongs to an attempt that is not
# running.
_CANDIDATE_IMAGE_UNAVAILABLE = "Question image is not available"


def _image_unavailable() -> HTTPException:
    """Return a fresh 404 for an image the caller may not read.

    The same status and detail are used for a missing reference and for one the
    caller is not authorized to see. ``404`` rather than ``403`` is deliberate:
    a ``403`` would confirm that the reference exists, which is exactly what a
    candidate guessing references is trying to learn.
    """

    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=_CANDIDATE_IMAGE_UNAVAILABLE,
    )


@router.post(
    UPLOAD_PATH,
    response_model=QuestionImageUploadResponse,
    status_code=status.HTTP_201_CREATED,
)
def upload_question_image(
    file: UploadFile = File(...),
    _actor: AuthenticatedHR = Depends(get_question_image_author),
    image_service: QuestionImageService = Depends(get_question_image_service),
) -> QuestionImageUploadResponse:
    """Validate and store a question image, returning only its opaque reference.

    The filename, the declared content type, and the declared size are all
    ignored. ``QuestionImageService.store`` reads the stream through a bounded
    reader, decodes it with Pillow, accepts only PNG and JPEG, enforces the
    configured byte and pixel limits, and generates the identifier itself with
    ``secrets.token_urlsafe``. A client cannot influence the storage key, the
    directory, or the extension: the extension is chosen from the decoded format.

    Status mapping:

    * ``422`` for invalid, corrupt, unsupported, truncated, or oversized content.
      The detail is the service's own fixed message, which names the rule and
      never echoes bytes, a filename, or Pillow internals.
    * ``503`` when storage itself fails. The service has already attempted its
      best-effort cleanup, so a failed write leaves no half-stored object for the
      caller to reference.
    * ``403`` from the dependency when the caller is not an authoring HR identity.
    * ``401`` from the dependency when there is no valid HR session at all. A
      Technical Support session and an absent session both fail there, and a
      candidate has no staff session to present.

    Nothing is committed and no row is written: the reference is inert until the
    existing question create/update routes store it on a question.
    """

    try:
        stored = image_service.store(file.file)
    except InvalidQuestionImageError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(error),
        ) from None
    except QuestionImageWriteError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Question image storage is unavailable",
        ) from None
    finally:
        # The upload stream is owned by this request; close it whatever happened.
        file.file.close()

    return QuestionImageUploadResponse(
        image_reference=stored.identifier,
        image_url=f"/api/v1{HR_RETRIEVAL_PATH.format(image_reference=stored.identifier)}",
    )


@router.get(HR_RETRIEVAL_PATH)
def get_question_image(
    image_reference: str,
    _actor: AuthenticatedHR = Depends(get_question_image_author),
    image_service: QuestionImageService = Depends(get_question_image_service),
) -> Response:
    """Return a stored question image to an authorized HR identity.

    Authentication in the path, not a question lookup. This route deliberately
    does not read the database: an image is stored before the question that will
    reference it exists (HR uploads, then attaches), so requiring the row to be
    present would make the just-uploaded image unviewable. What protects the
    bytes is that the caller must hold a valid HR session and that the identifier
    is an unguessable 32-byte secret. Templates are not creator-scoped anywhere
    in this application, so no template-ownership rule is invented here either.

    ``404`` covers both a malformed and an absent identifier. The service refuses
    a path-like or traversal identifier before touching storage, and a missing
    object is reported the same way, so the response cannot be used to probe
    which references exist.
    """

    try:
        stored = image_service.retrieve(image_reference)
    except (QuestionImageReadError, ValueError):
        # ``ValueError`` is the service's own opaque-identifier guard: a
        # reference containing a separator or ``..`` never reaches the
        # filesystem. Reported identically to a missing object on purpose.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Question image not found",
        ) from None

    return Response(
        content=stored.content,
        media_type=stored.content_type,
        headers=_IMAGE_HEADERS,
    )


@router.post(CANDIDATE_RETRIEVAL_PATH)
def get_candidate_question_image(
    image_reference: str,
    request: CandidateQuestionImageRequest,
    db: Session = Depends(get_db),
    image_service: QuestionImageService = Depends(get_question_image_service),
) -> Response:
    """Return a snapshot image to the candidate the invitation belongs to.

    Authorization is not decided here. ``authorize_candidate_question_image``
    resolves the token to its invitation, requires an attempt that has validly
    started (or already ran and ended), binds the reference to a snapshot
    question in that attempt's own persisted order, and refuses everything else
    with one indistinguishable error. This handler only maps the two outcomes.

    The refusal is ``404`` with a fixed detail for every reason: an invalid or
    expired token, a cancelled or not-yet-active exam, a ``Not Started`` attempt,
    a reference belonging to another candidate, a reference belonging to a
    question this attempt has not been served, and an identifier with no stored
    object are all reported identically. That is what stops the endpoint from
    confirming another candidate's content to someone guessing references.

    Read-only. The service takes no lock and writes nothing, so this route does
    not commit; the rollback on failure only discards the read transaction.
    """

    try:
        grant = authorize_candidate_question_image(db, request.token, image_reference)
        require_active_session(db, grant.attempt_id, request.session_id, request.session_generation)
        stored = image_service.retrieve(grant.image_reference)
    except (CandidateQuestionImageAuthorizationError, SessionClaimedError):
        db.rollback()
        raise _image_unavailable() from None
    except (QuestionImageReadError, ValueError):
        # Authorized, but the object is gone. Reported exactly like a refusal so
        # the two are indistinguishable; the caller cannot learn that a
        # reference was valid.
        db.rollback()
        raise _image_unavailable() from None

    return Response(
        content=stored.content,
        media_type=stored.content_type,
        headers=_IMAGE_HEADERS,
    )
