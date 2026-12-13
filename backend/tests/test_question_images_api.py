"""API tests for question-image upload and authorized retrieval.

Every case drives the real FastAPI application through ``TestClient``, so the
routes, the authorization dependencies, the Issue #196 storage service, and the
candidate authorization service are all the production ones. Only two things are
substituted: the database (a private in-memory SQLite engine built from the real
ORM metadata) and the storage directory (a pytest temporary directory, so no test
writes to ``/var/lib/okala``).

Coverage map
------------
* upload: valid PNG, valid JPEG, opaque reference, no path or filename leak,
  invalid content, unsupported format, truncated file, oversized file, empty
  file, storage failure, filename/MIME not trusted
* upload authorization: HR, HRAdmin, HRManagement allowed; Technical Support,
  Candidate, and no credentials refused
* HR retrieval: round-trip bytes and content type, 404 for a missing reference,
  path traversal refused, authorization enforced
* candidate retrieval: own served image served; another candidate's reference,
  a template question's reference, an unserved question, a ``Not Started``
  attempt, an expired invitation, a cancelled exam, and a bad token all refused
  identically; submitted attempt still served
* Issue #338: a template edit after the snapshot was taken does not change what
  the candidate retrieves, and the snapshot's own reference still resolves
* read-only: a candidate retrieval mutates no attempt, invitation, or snapshot row

Nothing about the storage format, the size limit, the authorization rule, or the
error mapping is simulated except where a test deliberately injects a failure to
prove a rollback or a 503 path.
"""

import io
import os

# Must precede every ``app.*`` import: ``app.core.config`` raises at import time
# when DATABASE_URL is unset. The value is deliberately unreachable (loopback,
# discard port) so a stray connection attempt is refused immediately rather than
# reaching anything real. It is a plain assignment, not ``setdefault``, so an
# inherited value cannot win.
os.environ["DATABASE_URL"] = (
    "postgresql+psycopg://issue196:issue196@127.0.0.1:1/issue196_test_unused"
)

from datetime import datetime, timedelta, timezone  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402
from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.dialects.sqlite import INTEGER  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy.sql.sqltypes import BigInteger  # noqa: E402

from app.api.dependencies.question_images import (  # noqa: E402
    get_question_image_service,
)
from app.core.config import load_question_image_limits  # noqa: E402
from app.core.password import hash_password  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.connection import get_db  # noqa: E402
from app.domain.hr_roles import HRRole  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    AssessmentAttempt,
    AttemptEvent,
    AttemptStatus,
    Candidate,
    Exam,
    ExamInvitation,
    ExamQuestion,
    ExamQuestionOption,
    ExamStatus,
    ExamTemplate,
    ExamTemplateQuestion,
    ExamTemplateQuestionOption,
    User,
    InvitationStatus,
)
from app.models.attempt_question_order import AttemptQuestionOrder  # noqa: E402
from app.services import invitation_validation as validation_service  # noqa: E402
from app.services.attempt_question_ordering import ensure_question_order  # noqa: E402
from app.services.invitation_token import (  # noqa: E402
    generate_invitation_token,
    hash_invitation_token,
)
from app.services.candidate_reentry import hash_session_id  # noqa: E402
from app.services.user_session import issue_session  # noqa: E402
from app.storage.filesystem_question_image_storage import (  # noqa: E402
    FileSystemQuestionImageStorage,
)
from app.storage.question_image_service import (  # noqa: E402
    QuestionImageLimits,
    QuestionImageService,
)

UPLOAD_URL = "/api/v1/question-images"
HR_IMAGE_URL = "/api/v1/question-images/{reference}"
CANDIDATE_IMAGE_URL = "/api/v1/candidates/question-images/{reference}"
TEST_SESSION_ID = "00000000-0000-0000-0000-000000000001"

PASSWORD = "a-very-strong-password"
NOW = datetime(2026, 12, 13, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)

# Pinned so a wording change is a deliberate edit to this suite.
CANDIDATE_UNAVAILABLE = "Question image is not available"
HR_NOT_FOUND = "Question image not found"

# The project's configured defaults, read through the same loader the service
# uses, so a test never hard-codes a limit the product might change.
MAX_BYTES, MAX_PIXELS = load_question_image_limits()


# ---------------------------------------------------------------------------
# SQLite harness
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _create_schema(engine):
    """Create the real ORM schema on SQLite, as the neighbouring suites do.

    Three PostgreSQL-only constructs are neutralised for the duration of
    ``create_all`` and restored immediately in ``finally``, so the metadata is
    left exactly as the models declare it:

    * the JSONB server default on ``attempt_events.event_metadata``;
    * the partial unique indexes that enforce one correct option per question, on
      both ``exam_question_options`` and ``exam_template_question_options``. Both
      are declared with ``postgresql_where``, so on SQLite they would become a
      plain unique index on the question id and forbid a question from holding
      more than one option at all. That is a SQLite-only artifact, not the
      production rule, and it has to be dropped for a multi-option seed to work.
    """

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    metadata_column = AttemptEvent.__table__.c.event_metadata
    original_default = metadata_column.server_default
    partial_indexes = []
    for table in (ExamQuestionOption.__table__, ExamTemplateQuestionOption.__table__):
        for index in list(table.indexes):
            if index.name == "uq_exam_question_options_one_correct" or index.name == (
                "uq_exam_template_question_options_one_correct"
            ):
                partial_indexes.append((table, index))

    metadata_column.server_default = None
    for table, index in partial_indexes:
        table.indexes.discard(index)
    try:
        Base.metadata.create_all(engine)
    finally:
        metadata_column.server_default = original_default
        for table, index in partial_indexes:
            table.indexes.add(index)


@pytest.fixture
def isolated_database():
    """A private in-memory SQLite database, and proof it is the only one in play.

    The global engine is compared by identity only. It is never connected to,
    queried, reconfigured, or disposed. Isolation is enforced by the ``client``
    fixture overriding ``get_db``, so no request in this module can reach it.
    """

    from app.database import connection

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    assert engine.url.get_backend_name() == "sqlite"
    assert engine.url.database in (None, "", ":memory:")
    assert engine is not connection.engine

    _create_schema(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def db(isolated_database):
    with Session(isolated_database, expire_on_commit=False) as session:
        yield session


@pytest.fixture
def storage_directory(tmp_path):
    """A private directory standing in for the deployment's image volume."""

    directory = Path(tmp_path) / "question-images"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@pytest.fixture
def image_service(storage_directory):
    """The real service over a temporary directory, with the project's limits."""

    return QuestionImageService(
        FileSystemQuestionImageStorage(storage_directory),
        limits=QuestionImageLimits(max_bytes=MAX_BYTES, max_pixels=MAX_PIXELS),
    )


@pytest.fixture
def client(db, isolated_database, image_service, monkeypatch):
    """A test client whose every request runs on the in-memory database.

    The override is the whole isolation mechanism, so it is verified rather than
    assumed: the registered ``get_db`` override must yield this suite's session,
    that session must be bound to the SQLite engine, and the application's own
    session factory must still be bound to the global engine.
    """

    from app.database import connection

    monkeypatch.setattr(app, "dependency_overrides", {})
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_question_image_service] = lambda: image_service

    override = app.dependency_overrides[get_db]
    yielded = override()
    assert yielded is db
    assert yielded.get_bind() is isolated_database
    assert yielded.get_bind().url.get_backend_name() == "sqlite"
    assert yielded.get_bind() is not connection.engine
    assert connection.SessionLocal.kw["bind"] is connection.engine

    # Deterministic server clock for the invitation lifecycle rules.
    monkeypatch.setattr(validation_service, "_utc_now", lambda: NOW)
    yield TestClient(app)
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Image helpers
# ---------------------------------------------------------------------------


def png_bytes(width=8, height=8, color=(10, 120, 200)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def jpeg_bytes(width=8, height=8, color=(200, 60, 40)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="JPEG")
    return buffer.getvalue()


def gif_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("P", (4, 4)).save(buffer, format="GIF")
    return buffer.getvalue()


def upload(client, content: bytes, *, headers=None, filename="question.png",
           content_type="image/png"):
    return client.post(
        UPLOAD_URL,
        files={"file": (filename, content, content_type)},
        headers=headers or {},
    )


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


def make_hr(db, role: str = HRRole.HR.value, username: str | None = None) -> User:
    user = User(
        username=username or f"hr-{role}-{generate_invitation_token()[:10]}",
        password_hash=hash_password(PASSWORD),
        first_name="Sara",
        last_name="Ahmadi",
        position="Recruiter",
        role=role,
    )
    db.add(user)
    db.commit()
    return user


def auth_header(db, user: User) -> dict[str, str]:
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def make_template_question(db, creator_id: int, *, image_reference=None):
    """A template question with its options, the reusable source content."""

    suffix = generate_invitation_token()[:10]
    template = ExamTemplate(
        name=f"Template {suffix}", description=None, created_by_hr_user_id=creator_id
    )
    db.add(template)
    db.flush()
    question = ExamTemplateQuestion(
        exam_template_id=template.id,
        question_text="Which diagram shows a bounded buffer?",
        position=1,
        score=5,
        image_reference=image_reference,
    )
    db.add(question)
    db.flush()
    for position, text, correct in (
        (1, "Diagram A", True),
        (2, "Diagram B", False),
    ):
        db.add(
            ExamTemplateQuestionOption(
                exam_template_question_id=question.id,
                option_text=text,
                position=position,
                is_correct=correct,
            )
        )
    db.commit()
    return template, question


class Seeded:
    """One candidate's exam, invitation, attempt, snapshot, and token."""

    def __init__(self, exam, candidate, invitation, attempt, questions, token):
        self.exam = exam
        self.candidate = candidate
        self.invitation = invitation
        self.attempt = attempt
        self.questions = questions
        self.token = token


def seed_candidate(
    db,
    *,
    image_references,
    attempt_status=AttemptStatus.IN_PROGRESS,
    exam_status=ExamStatus.PUBLISHED,
    invitation_status=InvitationStatus.PENDING,
    expires_at="default",
    started_at="default",
    deadline_at="default",
    order=True,
    creator_id=None,
):
    """A published exam, an invitation, an attempt, and its snapshot questions.

    ``image_references`` is one entry per snapshot question, so a test can attach
    a reference to the question it cares about and leave the others without one.
    The attempt is activated the way Issue #120/#126 activate it: ``started_at``,
    ``deadline_at``, and the position written together. ``ensure_question_order``
    is the real Issue #123 service, so the order under test is the one production
    builds.
    """

    suffix = generate_invitation_token()[:10]
    creator = db.get(User, creator_id) if creator_id else make_hr(db)

    exam = Exam(
        name=f"Image Exam {suffix}",
        status=exam_status,
        duration_minutes=25,
        available_from=NOW - DAY,
        available_until=NOW + DAY,
        created_by_hr_user_id=creator.id,
    )
    db.add(exam)
    db.flush()

    candidate = Candidate(
        first_name="Reza",
        last_name="Karimi",
        email=f"{suffix}@example.com",
        phone="+989121234567",
    )
    db.add(candidate)
    db.flush()

    raw_token = generate_invitation_token()
    invitation = ExamInvitation(
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=hash_invitation_token(raw_token),
        status=invitation_status,
        created_at=NOW - 2 * DAY,
        expires_at=NOW + DAY if expires_at == "default" else expires_at,
        identity_verified_at=NOW - DAY,
    )
    db.add(invitation)
    db.flush()

    questions = []
    for index, reference in enumerate(image_references):
        question = ExamQuestion(
            exam_invitation_id=invitation.id,
            text=f"Snapshot question {index + 1}",
            score=10,
            image_reference=reference,
        )
        db.add(question)
        db.flush()
        for position in (1, 2):
            db.add(
                ExamQuestionOption(
                    exam_invitation_id=invitation.id,
                    exam_question_id=question.id,
                    text=f"Option {position} of question {index + 1}",
                    position=position,
                    is_correct=position == 1,
                )
            )
        questions.append(question)
    db.flush()

    attempt = AssessmentAttempt(
        exam_id=exam.id,
        candidate_id=candidate.id,
        exam_invitation_id=invitation.id,
        status=attempt_status,
        started_at=(
            NOW - timedelta(minutes=5) if started_at == "default" else started_at
        ),
        deadline_at=NOW + DAY if deadline_at == "default" else deadline_at,
        current_question_position=1,
        active_session_id_hash=hash_session_id(TEST_SESSION_ID),
        session_generation=1,
    )
    db.add(attempt)
    db.flush()

    if order:
        ensure_question_order(db, attempt.id)
    db.commit()

    return Seeded(exam, candidate, invitation, attempt, questions, raw_token)


def candidate_image(client, token, reference):
    return client.post(
        CANDIDATE_IMAGE_URL.format(reference=reference),
        json={"token": token, "session_id": TEST_SESSION_ID, "session_generation": 1},
    )


def store_reference(image_service, content: bytes) -> str:
    """Store bytes through the real service and return the opaque reference."""

    return image_service.store(io.BytesIO(content)).identifier


# ---------------------------------------------------------------------------
# Upload: happy paths
# ---------------------------------------------------------------------------


def test_hr_can_upload_a_png(client, db, storage_directory) -> None:
    user = make_hr(db)

    response = upload(client, png_bytes(), headers=auth_header(db, user))

    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"image_reference", "image_url"}
    reference = body["image_reference"]
    assert body["image_url"] == f"/api/v1/question-images/{reference}"

    # The bytes really landed, under the service-generated identifier and the
    # extension derived from the decoded format (never from the filename).
    stored = (storage_directory / f"{reference}.png").read_bytes()
    assert stored == png_bytes()


def test_hr_can_upload_a_jpeg(client, db, storage_directory) -> None:
    user = make_hr(db)

    response = upload(
        client,
        jpeg_bytes(),
        headers=auth_header(db, user),
        filename="question.jpg",
        content_type="image/jpeg",
    )

    assert response.status_code == 201
    reference = response.json()["image_reference"]
    assert (storage_directory / f"{reference}.jpg").exists()


def test_uploaded_reference_is_opaque_and_leaks_no_path(client, db) -> None:
    user = make_hr(db)

    response = upload(
        client,
        png_bytes(),
        headers=auth_header(db, user),
        filename="../../../etc/passwd.png",
    )

    assert response.status_code == 201
    body = response.json()
    reference = body["image_reference"]
    # No separator, no traversal, no dot, and nothing from the supplied filename.
    assert "/" not in reference and "\\" not in reference and ".." not in reference
    assert "passwd" not in reference
    assert "passwd" not in body["image_url"]
    assert "tmp" not in body["image_url"]
    # A URL-safe token, not a path.
    assert reference.replace("-", "").replace("_", "").isalnum()


def test_two_uploads_of_identical_bytes_get_distinct_references(client, db) -> None:
    user = make_hr(db)
    headers = auth_header(db, user)
    content = png_bytes()

    first = upload(client, content, headers=headers).json()["image_reference"]
    second = upload(client, content, headers=headers).json()["image_reference"]

    assert first != second


# ---------------------------------------------------------------------------
# Upload: validation
# ---------------------------------------------------------------------------


def test_non_image_content_is_refused(client, db) -> None:
    user = make_hr(db)

    response = upload(
        client, b"this is not an image at all", headers=auth_header(db, user)
    )

    assert response.status_code == 422
    assert "invalid or unsupported" in response.json()["detail"]


def test_unsupported_format_is_refused(client, db) -> None:
    user = make_hr(db)

    response = upload(
        client,
        gif_bytes(),
        headers=auth_header(db, user),
        filename="question.png",
        content_type="image/png",
    )

    assert response.status_code == 422
    assert "Only PNG and JPEG" in response.json()["detail"]


def test_a_png_renamed_to_jpg_is_still_accepted_as_png(client, db, storage_directory) -> None:
    """Content decides the format, not the extension or the declared MIME type."""

    user = make_hr(db)

    response = upload(
        client,
        png_bytes(),
        headers=auth_header(db, user),
        filename="question.jpg",
        content_type="image/jpeg",
    )

    assert response.status_code == 201
    reference = response.json()["image_reference"]
    # Stored with the PNG extension, because the decoded format was PNG.
    assert (storage_directory / f"{reference}.png").exists()
    assert not (storage_directory / f"{reference}.jpg").exists()


def test_truncated_image_is_refused(client, db) -> None:
    user = make_hr(db)
    content = png_bytes()
    truncated = content[: len(content) // 2]

    response = upload(client, truncated, headers=auth_header(db, user))

    assert response.status_code == 422


def test_empty_upload_is_refused(client, db) -> None:
    user = make_hr(db)

    response = upload(client, b"", headers=auth_header(db, user))

    assert response.status_code == 422
    assert "must not be empty" in response.json()["detail"]


def test_oversized_upload_is_refused(client, db) -> None:
    """A file over the configured byte limit is refused before decoding."""

    user = make_hr(db)
    oversized = b"\x89PNG\r\n\x1a\n" + b"\x00" * (MAX_BYTES + 1)

    response = upload(client, oversized, headers=auth_header(db, user))

    assert response.status_code == 422
    assert "exceeds the size limit" in response.json()["detail"]


def test_upload_at_the_configured_limit_is_accepted(client, db) -> None:
    """The boundary is inclusive: exactly ``max_bytes`` is not oversized.

    The service reads at most ``max_bytes + 1`` and rejects only when the total
    is greater than the limit, so a file of exactly the limit must pass the size
    check. It still has to be a real image, so a valid PNG is padded with a
    trailing comment-free tail: PNG readers ignore trailing bytes after IEND.
    """

    user = make_hr(db)
    content = png_bytes()
    padded = content + b"\x00" * (MAX_BYTES - len(content))
    assert len(padded) == MAX_BYTES

    response = upload(client, padded, headers=auth_header(db, user))

    assert response.status_code == 201


def test_storage_failure_returns_503(client, db, monkeypatch, image_service) -> None:
    """A provider failure is a 503 with a fixed message, never the provider text."""

    from app.storage.question_image_interface import QuestionImageWriteError

    user = make_hr(db)

    def failing_store(identifier, content, content_type):
        raise QuestionImageWriteError("disk on fire at /var/lib/okala/question-images")

    monkeypatch.setattr(image_service._storage, "store_image", failing_store)

    response = upload(client, png_bytes(), headers=auth_header(db, user))

    assert response.status_code == 503
    body = response.json()
    assert body["detail"] == "Question image storage is unavailable"
    # The provider's own message, including its path, never reaches the client.
    assert "disk on fire" not in str(body)
    assert "var/lib" not in str(body)


# ---------------------------------------------------------------------------
# Upload: authorization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT]
)
def test_every_hr_role_may_upload(client, db, role) -> None:
    user = make_hr(db, role.value)

    response = upload(client, png_bytes(), headers=auth_header(db, user))

    assert response.status_code == 201


def test_technical_support_may_not_upload(client, db) -> None:
    user = make_hr(db, "TechnicalSupport")

    response = upload(client, png_bytes(), headers=auth_header(db, user))

    # ``get_authenticated_hr`` refuses a non-HR identity at authentication, so a
    # Technical Support session never reaches the handler.
    assert response.status_code == 401


def test_candidate_identity_cannot_authenticate_against_the_staff_api(
    client, db
) -> None:
    """A candidate has no staff session, and role is not a grantable column.

    The ``users`` role CHECK constraint permits only the three HR roles plus
    ``TechnicalSupport``, so a staff row cannot carry a candidate role at all.
    The check below pins that fact: the attempt to create one is refused, which
    is the schema-level reason a "candidate with an HR role" cannot exist to be
    promoted by a request. Authentication is separately proven to be the gate for
    the roles that do exist.
    """

    with pytest.raises(Exception):
        make_hr(db, "candidate")

    with pytest.raises(Exception):
        make_hr(db, "HRManagement ")  # trailing space is not the literal role

    # And an absent credential still cannot upload.
    assert upload(client, png_bytes()).status_code == 401


def test_upload_requires_credentials(client, db) -> None:
    response = upload(client, png_bytes())

    assert response.status_code == 401


def test_upload_ignores_a_client_supplied_role(client, db) -> None:
    """A role in the request cannot promote a Technical Support session."""

    user = make_hr(db, "TechnicalSupport")
    headers = auth_header(db, user)
    headers["X-Role"] = "HRManagement"

    response = client.post(
        UPLOAD_URL,
        files={"file": ("q.png", png_bytes(), "image/png")},
        data={"role": "HRManagement", "actor_id": "1"},
        headers=headers,
    )

    assert response.status_code == 401


# ---------------------------------------------------------------------------
# HR retrieval
# ---------------------------------------------------------------------------


def test_hr_retrieval_returns_the_exact_bytes_and_content_type(client, db) -> None:
    user = make_hr(db)
    headers = auth_header(db, user)
    content = png_bytes(color=(1, 2, 3))
    reference = upload(client, content, headers=headers).json()["image_reference"]

    response = client.get(HR_IMAGE_URL.format(reference=reference), headers=headers)

    assert response.status_code == 200
    assert response.content == content
    assert response.headers["content-type"] == "image/png"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, no-store"


def test_hr_retrieval_of_a_jpeg_reports_jpeg(client, db) -> None:
    user = make_hr(db)
    headers = auth_header(db, user)
    content = jpeg_bytes()
    reference = upload(
        client, content, headers=headers, filename="q.jpg", content_type="image/jpeg"
    ).json()["image_reference"]

    response = client.get(HR_IMAGE_URL.format(reference=reference), headers=headers)

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"


def test_hr_retrieval_of_a_missing_reference_is_404(client, db) -> None:
    user = make_hr(db)

    response = client.get(
        HR_IMAGE_URL.format(reference="a" * 43), headers=auth_header(db, user)
    )

    assert response.status_code == 404
    assert response.json()["detail"] == HR_NOT_FOUND


@pytest.mark.parametrize(
    "reference",
    ["..", "../../etc/passwd", "a/../../b", "a\\b", "%2e%2e%2fpasswd"],
)
def test_hr_retrieval_refuses_path_traversal(client, db, reference) -> None:
    """A path-like reference never reaches the filesystem."""

    user = make_hr(db)

    response = client.get(
        HR_IMAGE_URL.format(reference=reference), headers=auth_header(db, user)
    )

    assert response.status_code == 404


def test_hr_retrieval_requires_credentials(client, db, image_service) -> None:
    reference = store_reference(image_service, png_bytes())

    response = client.get(HR_IMAGE_URL.format(reference=reference))

    assert response.status_code == 401


def test_technical_support_may_not_retrieve(client, db, image_service) -> None:
    user = make_hr(db, "TechnicalSupport")
    reference = store_reference(image_service, png_bytes())

    response = client.get(
        HR_IMAGE_URL.format(reference=reference), headers=auth_header(db, user)
    )

    assert response.status_code == 401


# ---------------------------------------------------------------------------
# Candidate retrieval: the authorized path
# ---------------------------------------------------------------------------


def test_candidate_retrieves_their_own_served_image(client, db, image_service) -> None:
    content = png_bytes(color=(7, 8, 9))
    reference = store_reference(image_service, content)
    seeded = seed_candidate(db, image_references=[reference, None])

    response = candidate_image(client, seeded.token, reference)

    assert response.status_code == 200
    assert response.content == content
    assert response.headers["content-type"] == "image/png"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_candidate_retrieves_a_jpeg_snapshot_image(client, db, image_service) -> None:
    content = jpeg_bytes()
    reference = store_reference(image_service, content)
    seeded = seed_candidate(db, image_references=[reference])

    response = candidate_image(client, seeded.token, reference)

    assert response.status_code == 200
    assert response.content == content
    assert response.headers["content-type"] == "image/jpeg"


def test_a_submitted_attempt_still_serves_its_snapshot_images(
    client, db, image_service
) -> None:
    """The result and review stay readable after submission, images included."""

    content = png_bytes()
    reference = store_reference(image_service, content)
    seeded = seed_candidate(
        db, image_references=[reference], attempt_status=AttemptStatus.SUBMITTED
    )

    response = candidate_image(client, seeded.token, reference)

    assert response.status_code == 200
    assert response.content == content


# ---------------------------------------------------------------------------
# Candidate retrieval: refusals
# ---------------------------------------------------------------------------


def test_another_candidates_reference_is_refused(client, db, image_service) -> None:
    """The central isolation case: guessing a reference gets you nothing."""

    content = png_bytes()
    reference = store_reference(image_service, content)
    owner = seed_candidate(db, image_references=[reference])
    intruder = seed_candidate(db, image_references=[None])

    # The owner can read it.
    assert candidate_image(client, owner.token, reference).status_code == 200

    # The intruder, holding a valid token for a different invitation, cannot.
    response = candidate_image(client, intruder.token, reference)

    assert response.status_code == 404
    assert response.json()["detail"] == CANDIDATE_UNAVAILABLE
    # The refusal is identical to the one for a reference that does not exist,
    # so it cannot be used to confirm that the image exists at all.
    assert response.json() == candidate_image(
        client, intruder.token, "b" * 43
    ).json()


def test_a_template_question_reference_is_not_retrievable_by_a_candidate(
    client, db, image_service
) -> None:
    """Template content is the source, never the candidate's copy (Issue #338)."""

    content = png_bytes()
    reference = store_reference(image_service, content)
    hr = make_hr(db)
    make_template_question(db, hr.id, image_reference=reference)
    seeded = seed_candidate(db, image_references=[None], creator_id=hr.id)

    response = candidate_image(client, seeded.token, reference)

    assert response.status_code == 404
    assert response.json()["detail"] == CANDIDATE_UNAVAILABLE


def test_a_question_outside_the_attempt_order_is_refused(
    client, db, image_service
) -> None:
    """A snapshot question the attempt was never served is not reachable.

    The order is what the attempt has been given. An image for a question beyond
    it is content the candidate has not reached, so it is refused even though the
    reference belongs to this invitation's own snapshot.
    """

    served = store_reference(image_service, png_bytes(color=(1, 1, 1)))
    unserved = store_reference(image_service, png_bytes(color=(2, 2, 2)))
    seeded = seed_candidate(db, image_references=[served, unserved])

    # Drop the second question from the persisted order, leaving the snapshot row
    # intact. This is the state a partially delivered attempt is in.
    db.query(AttemptQuestionOrder).filter(
        AttemptQuestionOrder.attempt_id == seeded.attempt.id,
        AttemptQuestionOrder.exam_question_id == seeded.questions[1].id,
    ).delete()
    db.commit()

    assert candidate_image(client, seeded.token, served).status_code == 200
    refused = candidate_image(client, seeded.token, unserved)
    assert refused.status_code == 404
    assert refused.json()["detail"] == CANDIDATE_UNAVAILABLE


def test_a_not_started_attempt_is_refused(client, db, image_service) -> None:
    """FR-13: no image before the attempt has validly entered In Progress."""

    content = png_bytes()
    reference = store_reference(image_service, content)
    seeded = seed_candidate(
        db,
        image_references=[reference],
        attempt_status=AttemptStatus.NOT_STARTED,
        started_at=None,
        deadline_at=None,
    )

    response = candidate_image(client, seeded.token, reference)

    assert response.status_code == 404
    assert response.json()["detail"] == CANDIDATE_UNAVAILABLE


def test_an_expired_invitation_is_refused(client, db, image_service) -> None:
    content = png_bytes()
    reference = store_reference(image_service, content)
    seeded = seed_candidate(
        db,
        image_references=[reference],
        attempt_status=AttemptStatus.NOT_STARTED,
        started_at=None,
        deadline_at=None,
        expires_at=NOW - timedelta(hours=1),
    )

    response = candidate_image(client, seeded.token, reference)

    assert response.status_code == 404


def test_a_cancelled_exam_is_refused(client, db, image_service) -> None:
    content = png_bytes()
    reference = store_reference(image_service, content)
    seeded = seed_candidate(
        db,
        image_references=[reference],
        exam_status=ExamStatus.CANCELLED,
        attempt_status=AttemptStatus.NOT_STARTED,
        started_at=None,
        deadline_at=None,
    )

    response = candidate_image(client, seeded.token, reference)

    assert response.status_code == 404


@pytest.mark.parametrize("token", ["", "   ", "not-a-real-token", "a" * 2000])
def test_an_unusable_token_is_refused(client, db, image_service, token) -> None:
    reference = store_reference(image_service, png_bytes())

    response = client.post(
        CANDIDATE_IMAGE_URL.format(reference=reference), json={"token": token, "session_id": TEST_SESSION_ID, "session_generation": 1}
    )

    # A blank token is a malformed request (422); a well-formed but unknown one
    # is an authorization refusal (404).
    assert response.status_code in (404, 422)


def test_a_missing_token_field_is_refused(client, db, image_service) -> None:
    reference = store_reference(image_service, png_bytes())

    response = client.post(
        CANDIDATE_IMAGE_URL.format(reference=reference), json={}
    )

    assert response.status_code == 422


def test_a_client_supplied_candidate_id_is_rejected(client, db, image_service) -> None:
    """The body forbids extra fields, so identity cannot be smuggled in."""

    content = png_bytes()
    reference = store_reference(image_service, content)
    owner = seed_candidate(db, image_references=[reference])
    intruder = seed_candidate(db, image_references=[None])

    response = client.post(
        CANDIDATE_IMAGE_URL.format(reference=reference),
        json={
            "token": intruder.token,
            "candidate_id": owner.candidate.id,
            "invitation_id": owner.invitation.id,
            "attempt_id": owner.attempt.id,
        },
    )

    assert response.status_code == 422


def test_an_authorized_reference_with_no_stored_object_is_refused(
    client, db, image_service
) -> None:
    """A snapshot row naming an absent object is refused like any other miss."""

    seeded = seed_candidate(db, image_references=["c" * 43])

    response = candidate_image(client, seeded.token, "c" * 43)

    assert response.status_code == 404
    assert response.json()["detail"] == CANDIDATE_UNAVAILABLE


# ---------------------------------------------------------------------------
# Issue #338: snapshot independence
# ---------------------------------------------------------------------------


def test_a_template_edit_does_not_change_what_the_candidate_retrieves(
    client, db, image_service
) -> None:
    """The snapshot's reference is independent of later template changes."""

    snapshot_content = png_bytes(color=(4, 5, 6))
    snapshot_reference = store_reference(image_service, snapshot_content)
    replacement_content = png_bytes(color=(9, 9, 9))
    replacement_reference = store_reference(image_service, replacement_content)

    hr = make_hr(db)
    _, template_question = make_template_question(
        db, hr.id, image_reference=snapshot_reference
    )
    seeded = seed_candidate(
        db, image_references=[snapshot_reference], creator_id=hr.id
    )

    before = candidate_image(client, seeded.token, snapshot_reference)
    assert before.status_code == 200
    assert before.content == snapshot_content

    # HR rewrites the template's question and swaps its image. The candidate's
    # snapshot must be untouched, and the old reference must still resolve.
    template_question.image_reference = replacement_reference
    template_question.question_text = "Rewritten after the snapshot was taken"
    db.commit()

    after = candidate_image(client, seeded.token, snapshot_reference)
    assert after.status_code == 200
    assert after.content == snapshot_content

    # The snapshot row still carries its own reference, not the template's.
    db.expire_all()
    snapshot_row = db.get(ExamQuestion, seeded.questions[0].id)
    assert snapshot_row.image_reference == snapshot_reference
    assert snapshot_row.image_reference != replacement_reference


def test_a_candidate_retrieval_mutates_nothing(client, db, image_service) -> None:
    """Retrieval is read-only: attempt, invitation, and snapshot are unchanged."""

    content = png_bytes()
    reference = store_reference(image_service, content)
    seeded = seed_candidate(db, image_references=[reference])

    def state():
        db.expire_all()
        attempt = db.get(AssessmentAttempt, seeded.attempt.id)
        invitation = db.get(ExamInvitation, seeded.invitation.id)
        question = db.get(ExamQuestion, seeded.questions[0].id)
        return (
            attempt.status,
            attempt.current_question_position,
            attempt.started_at,
            attempt.deadline_at,
            attempt.completed_at,
            attempt.official_score,
            invitation.status,
            invitation.expires_at,
            question.text,
            question.image_reference,
            question.score,
        )

    before = state()
    assert candidate_image(client, seeded.token, reference).status_code == 200
    assert state() == before
