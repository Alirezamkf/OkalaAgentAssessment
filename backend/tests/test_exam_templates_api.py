"""API tests for the ExamTemplate lifecycle endpoints.

These tests drive the real FastAPI application through ``TestClient`` over an
in-memory SQLite database, following the established API test pattern in this
suite: the schema is created from explicit DDL that mirrors the ORM constraints,
foreign keys are enforced, the ``get_db`` dependency is overridden with a real
session, and authentication goes through the real ``issue_session`` helper so the
bearer tokens are the ones the dependency actually validates.

Coverage map
------------
* listing: empty collection, real records with counted questions, pagination
* creation: valid input, invalid input, creator taken from the session, creator
  spoofing refused
* read: existing template, 404 for a missing one
* update: metadata change, ``updated_at`` refresh, no-op empty payload, immutable
  field refused, 404 for a missing one
* deletion: physical delete with its question bank, 409 while an Exam references
  the template, 404 for a missing one
* authorization: HR, HRAdmin, and HRManagement allowed; Technical Support and
  Candidate refused; no credentials refused
* Issue #338: existing Candidate Snapshots are unchanged by a template update, and
  an existing snapshot does not lock the template

Nothing about persistence, authorization, the transaction, or the error mapping is
simulated except where a test deliberately injects a failure to prove a rollback
path.
"""

import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.api.v1 import exam_templates as exam_templates_module  # noqa: E402
from app.core.password import hash_password  # noqa: E402
from app.database.connection import get_db  # noqa: E402
from app.domain.hr_roles import HRRole  # noqa: E402
from app.main import app  # noqa: E402
from app.models.exam import Exam, ExamStatus  # noqa: E402
from app.models.exam_invitation import ExamInvitation  # noqa: E402
from app.models.exam_question import ExamQuestion  # noqa: E402
from app.models.exam_question_option import ExamQuestionOption  # noqa: E402
from app.models.exam_template import ExamTemplate  # noqa: E402
from app.models.exam_template_question import ExamTemplateQuestion  # noqa: E402
from app.models.exam_template_question_option import (  # noqa: E402
    ExamTemplateQuestionOption,
)
from app.models.hr_user import HRUser  # noqa: E402
from app.schemas.exam_template import ExamTemplateUpdate  # noqa: E402
from app.services.exam_template_creation import (  # noqa: E402
    ExamTemplateValidationError,
    create_exam_template,
)
from app.services.exam_template_deletion import (  # noqa: E402
    ExamTemplateInUseError,
    delete_exam_template,
)
from app.services.exam_template_listing import (  # noqa: E402
    get_exam_template,
    list_exam_templates,
)
from app.services.exam_template_question_creation import (  # noqa: E402
    ExamTemplateAuthorizationError,
    ExamTemplateNotFoundError,
)
from app.services.exam_template_update import (  # noqa: E402
    ExamTemplateImmutableFieldError,
    update_exam_template,
)
from app.services.user_session import AuthenticatedHR, issue_session  # noqa: E402

PASSWORD = "a-very-strong-password"
COLLECTION_URL = "/api/v1/exam-templates"
ITEM_URL = "/api/v1/exam-templates/{template_id}"

DDL = [
    "CREATE TABLE users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
    "display_name VARCHAR(255), profile_image_reference VARCHAR(500), "
    "is_system_account BOOLEAN NOT NULL DEFAULT 0, "
    "role VARCHAR(32) CHECK (role IS NULL OR role IN "
    "('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))",
    "CREATE TABLE user_sessions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "token_digest VARCHAR(64) NOT NULL UNIQUE, user_id INTEGER NOT NULL, "
    "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, revoked_at DATETIME)",
    "CREATE TABLE exam_templates ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "name VARCHAR(200) NOT NULL, "
    "description TEXT, "
    "created_by_hr_user_id INTEGER NOT NULL, "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id), "
    "CHECK(length(name) >= 1))",
    "CREATE TABLE exam_template_questions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "exam_template_id INTEGER NOT NULL, "
    "question_text TEXT NOT NULL, "
    "position INTEGER NOT NULL, "
    "score INTEGER NOT NULL, "
    "image_reference VARCHAR(500), "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "FOREIGN KEY(exam_template_id) REFERENCES exam_templates(id) ON DELETE CASCADE, "
    "CHECK(position >= 1), "
    "CHECK(score > 0), "
    "UNIQUE(exam_template_id, position))",
    "CREATE TABLE exam_template_question_options ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "exam_template_question_id INTEGER NOT NULL, "
    "option_text TEXT NOT NULL, "
    "position INTEGER NOT NULL, "
    "is_correct BOOLEAN NOT NULL DEFAULT 0, "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "FOREIGN KEY(exam_template_question_id) REFERENCES "
    "exam_template_questions(id) ON DELETE CASCADE, "
    "CHECK(position >= 1), "
    "UNIQUE(exam_template_question_id, position))",
    "CREATE TABLE exams ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "name VARCHAR(200) NOT NULL UNIQUE, "
    "exam_template_id INTEGER, "
    "status VARCHAR(16) NOT NULL DEFAULT 'Created', "
    "duration_minutes INTEGER NOT NULL DEFAULT 25, "
    "available_from DATETIME NOT NULL, "
    "available_until DATETIME NOT NULL, "
    "created_by_hr_user_id INTEGER NOT NULL, "
    "FOREIGN KEY(exam_template_id) REFERENCES exam_templates(id), "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id), "
    "CHECK(duration_minutes >= 20 AND duration_minutes <= 25), "
    "CHECK(available_until > available_from))",
    "CREATE TABLE candidates ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, email VARCHAR(320), phone VARCHAR(50))",
    "CREATE TABLE exam_invitations ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, candidate_id INTEGER NOT NULL, "
    "exam_id INTEGER NOT NULL, token_hash VARCHAR(64) NOT NULL UNIQUE, "
    "status VARCHAR(16) NOT NULL DEFAULT 'Pending', created_at DATETIME NOT NULL, "
    "expires_at DATETIME NOT NULL, "
    "failed_identity_attempts INTEGER NOT NULL DEFAULT 0, "
    "identity_locked_until DATETIME, identity_verified_at DATETIME, "
    "FOREIGN KEY(candidate_id) REFERENCES candidates(id), "
    "FOREIGN KEY(exam_id) REFERENCES exams(id))",
    "CREATE TABLE exam_questions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "exam_invitation_id INTEGER NOT NULL, "
    "text TEXT NOT NULL, "
    "score INTEGER NOT NULL, "
    "image_reference VARCHAR(500), "
    "FOREIGN KEY(exam_invitation_id) REFERENCES exam_invitations(id) "
    "ON DELETE CASCADE, "
    "CHECK(score > 0), "
    "UNIQUE(exam_invitation_id, id))",
    "CREATE TABLE exam_question_options ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "exam_question_id INTEGER NOT NULL, "
    "exam_invitation_id INTEGER NOT NULL, "
    "text TEXT NOT NULL, "
    "is_correct BOOLEAN NOT NULL DEFAULT 0, "
    "position INTEGER NOT NULL, "
    "FOREIGN KEY(exam_invitation_id, exam_question_id) REFERENCES "
    "exam_questions(exam_invitation_id, id) ON DELETE CASCADE, "
    "CHECK(position >= 1), "
    "UNIQUE(exam_question_id, position))",
]


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    with engine.begin() as connection:
        for statement in DDL:
            connection.exec_driver_sql(statement)

    # ``expire_on_commit=False`` and ``autoflush=False`` mirror ``SessionLocal``
    # in production, so the route's commit does not expire the instance the
    # response is built from and a read does not flush behind the service's back.
    session = Session(engine, expire_on_commit=False, autoflush=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def client(db):
    overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = lambda: db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(overrides)


# --- Helpers ---------------------------------------------------------------


def make_user(db: Session, username: str, role: str) -> HRUser:
    user = HRUser(
        username=username,
        password_hash=hash_password(PASSWORD),
        first_name="Sara",
        last_name="Ahmadi",
        position="Recruiter",
        role=role,
    )
    db.add(user)
    db.commit()
    return user


def auth_header(db: Session, user: HRUser) -> dict[str, str]:
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def hr_actor(db: Session, role: HRRole = HRRole.HR) -> tuple[HRUser, dict[str, str]]:
    user = make_user(db, f"actor-{role.value}", role.value)
    return user, auth_header(db, user)


def make_template(
    db: Session,
    creator_id: int,
    *,
    name: str = "Template",
    description: str | None = None,
) -> ExamTemplate:
    template = ExamTemplate(
        name=name, description=description, created_by_hr_user_id=creator_id
    )
    db.add(template)
    db.commit()
    return template


def add_question(
    db: Session,
    template_id: int,
    *,
    position: int,
    question_text: str = "What is a closure?",
    score: int = 5,
) -> ExamTemplateQuestion:
    question = ExamTemplateQuestion(
        exam_template_id=template_id,
        question_text=question_text,
        position=position,
        score=score,
    )
    question.options = [
        ExamTemplateQuestionOption(
            option_text="A function with captured scope", position=1, is_correct=True
        ),
        ExamTemplateQuestionOption(
            option_text="A loop construct", position=2, is_correct=False
        ),
    ]
    db.add(question)
    db.commit()
    return question


def make_exam(
    db: Session,
    *,
    creator_id: int,
    template_id: int | None,
    name: str = "Backend Exam",
) -> Exam:
    start = datetime.now(timezone.utc)
    exam = Exam(
        name=name,
        exam_template_id=template_id,
        duration_minutes=25,
        available_from=start,
        available_until=start + timedelta(days=7),
        created_by_hr_user_id=creator_id,
        status=ExamStatus.CREATED,
    )
    db.add(exam)
    db.commit()
    return exam


def make_snapshot(
    db: Session,
    *,
    exam_id: int,
    text_value: str = "Snapshot question text",
    score: int = 5,
) -> tuple[ExamInvitation, ExamQuestion]:
    """Create an invitation with its own Candidate Snapshot, as Issue #338 defines.

    The snapshot copies the content rather than referencing the template, so it
    has no foreign key back to ``exam_templates`` or ``exam_template_questions``.
    """

    candidate_id = db.execute(
        text(
            "INSERT INTO candidates (first_name, last_name, email, phone) "
            "VALUES ('Reza', 'Karimi', 'reza@example.com', '09120000000')"
        )
    ).lastrowid
    invitation = ExamInvitation(
        candidate_id=candidate_id,
        exam_id=exam_id,
        token_hash="0" * 64,
        created_at=datetime.now(timezone.utc),
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    db.add(invitation)
    db.flush()

    question = ExamQuestion(
        exam_invitation_id=invitation.id,
        text=text_value,
        score=score,
    )
    question.options = [
        ExamQuestionOption(
            text="Snapshot correct option", is_correct=True, position=1
        ),
        ExamQuestionOption(
            text="Snapshot wrong option", is_correct=False, position=2
        ),
    ]
    db.add(question)
    db.commit()
    return invitation, question


def snapshot_state(db: Session, question_id: int) -> tuple[str, int, list[tuple]]:
    """Return the persisted snapshot content, for before/after comparison."""

    question = db.get(ExamQuestion, question_id)
    db.refresh(question)
    options = db.scalars(
        select(ExamQuestionOption)
        .where(ExamQuestionOption.exam_question_id == question_id)
        .order_by(ExamQuestionOption.position)
    ).all()
    return (
        question.text,
        question.score,
        [(option.text, option.is_correct, option.position) for option in options],
    )


# --- Listing ---------------------------------------------------------------


def test_list_returns_an_empty_collection(client, db) -> None:
    _, headers = hr_actor(db)

    response = client.get(COLLECTION_URL, headers=headers)

    assert response.status_code == 200
    assert response.json() == {"items": [], "total": 0, "page": 1, "page_size": 50}


def test_list_returns_records_with_actual_question_counts(client, db) -> None:
    user, headers = hr_actor(db)
    empty = make_template(db, user.id, name="Empty template")
    populated = make_template(db, user.id, name="Populated template")
    add_question(db, populated.id, position=1)
    add_question(db, populated.id, position=2)

    response = client.get(COLLECTION_URL, headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    counts = {item["name"]: item["question_count"] for item in body["items"]}
    assert counts == {"Empty template": 0, "Populated template": 2}

    # The listing is ordered by ascending id, so paging is deterministic.
    assert [item["id"] for item in body["items"]] == [empty.id, populated.id]


def test_list_exposes_the_documented_fields(client, db) -> None:
    user, headers = hr_actor(db)
    template = make_template(
        db, user.id, name="Backend", description="Backend assessment"
    )

    response = client.get(COLLECTION_URL, headers=headers)

    item = response.json()["items"][0]
    assert set(item) == {
        "id",
        "name",
        "description",
        "created_by_hr_user_id",
        "created_at",
        "updated_at",
        "question_count",
    }
    assert item["id"] == template.id
    assert item["name"] == "Backend"
    assert item["description"] == "Backend assessment"
    assert item["created_by_hr_user_id"] == user.id


def test_list_paginates_and_reports_the_full_total(client, db) -> None:
    user, headers = hr_actor(db)
    for index in range(5):
        make_template(db, user.id, name=f"Template {index}")

    first = client.get(
        COLLECTION_URL, headers=headers, params={"page": 1, "page_size": 2}
    )
    last = client.get(
        COLLECTION_URL, headers=headers, params={"page": 3, "page_size": 2}
    )

    assert first.status_code == 200
    assert first.json()["total"] == 5
    assert first.json()["page"] == 1
    assert first.json()["page_size"] == 2
    assert len(first.json()["items"]) == 2

    # The final page holds the remaining single row, and ``total`` still counts
    # every template rather than the page.
    assert last.status_code == 200
    assert last.json()["total"] == 5
    assert len(last.json()["items"]) == 1


@pytest.mark.parametrize(
    "params",
    [
        {"page": 0},
        {"page": -1},
        {"page_size": 0},
        {"page_size": 101},
    ],
)
def test_list_rejects_out_of_range_pagination(client, db, params) -> None:
    _, headers = hr_actor(db)

    response = client.get(COLLECTION_URL, headers=headers, params=params)

    assert response.status_code == 422


# --- Creation --------------------------------------------------------------


def test_create_persists_a_template_and_returns_it(client, db) -> None:
    user, headers = hr_actor(db)

    response = client.post(
        COLLECTION_URL,
        headers=headers,
        json={"name": "Backend assessment", "description": "For senior roles"},
    )

    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "Backend assessment"
    assert body["description"] == "For senior roles"
    assert body["question_count"] == 0
    assert body["created_at"] is not None
    assert body["updated_at"] is not None

    persisted = db.get(ExamTemplate, body["id"])
    assert persisted is not None
    assert persisted.name == "Backend assessment"


def test_create_records_the_authenticated_user_as_creator(client, db) -> None:
    creator, headers = hr_actor(db, HRRole.HR_ADMIN)

    response = client.post(
        COLLECTION_URL, headers=headers, json={"name": "Owned template"}
    )

    assert response.status_code == 201
    assert response.json()["created_by_hr_user_id"] == creator.id
    assert db.get(ExamTemplate, response.json()["id"]).created_by_hr_user_id == (
        creator.id
    )


def test_create_refuses_a_creator_supplied_in_the_body(client, db) -> None:
    """The creator comes from the session, so a body field is rejected outright.

    ``ExamTemplateCreate`` forbids extra fields, so this is a 422 rather than a
    silent ignore. Either way the spoofed id must never be persisted.
    """

    victim = make_user(db, "victim", HRRole.HR.value)
    attacker, headers = hr_actor(db, HRRole.HR)

    response = client.post(
        COLLECTION_URL,
        headers=headers,
        json={"name": "Spoofed", "created_by_hr_user_id": victim.id},
    )

    assert response.status_code == 422
    assert db.scalars(select(ExamTemplate)).all() == []


def test_create_trims_the_name_and_clears_a_blank_description(client, db) -> None:
    _, headers = hr_actor(db)

    response = client.post(
        COLLECTION_URL,
        headers=headers,
        json={"name": "  Padded name  ", "description": "   "},
    )

    assert response.status_code == 201
    assert response.json()["name"] == "Padded name"
    # A blank description is stored as null, so "no description" has one
    # representation rather than two.
    assert response.json()["description"] is None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 201},
        {"description": "No name supplied"},
        {"name": "Valid", "unexpected": "field"},
    ],
)
def test_create_rejects_invalid_input(client, db, payload) -> None:
    _, headers = hr_actor(db)

    response = client.post(COLLECTION_URL, headers=headers, json=payload)

    assert response.status_code == 422
    assert db.scalars(select(ExamTemplate)).all() == []


def test_create_requires_authentication(client, db) -> None:
    response = client.post(COLLECTION_URL, json={"name": "Anonymous"})

    assert response.status_code == 401
    assert db.scalars(select(ExamTemplate)).all() == []


def test_create_service_rejects_a_blank_name_without_the_schema(db) -> None:
    """The service refuses a blank name independently of the request schema.

    The database check constraint only requires ``length(name) >= 1``, which a
    single space satisfies, so the service is what makes "not blank" true.
    """

    actor_user, _ = hr_actor(db)
    actor = _actor_for(db, actor_user)

    request = type("Payload", (), {"name": "   ", "description": None})()

    with pytest.raises(ExamTemplateValidationError):
        create_exam_template(db, actor, request=request)


# --- Read ------------------------------------------------------------------


def test_get_returns_an_existing_template_with_its_question_count(client, db) -> None:
    user, headers = hr_actor(db)
    template = make_template(db, user.id, name="Detail", description="Detail view")
    add_question(db, template.id, position=1)
    add_question(db, template.id, position=2)
    add_question(db, template.id, position=3)

    response = client.get(ITEM_URL.format(template_id=template.id), headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == template.id
    assert body["name"] == "Detail"
    assert body["description"] == "Detail view"
    assert body["question_count"] == 3


def test_get_returns_404_for_a_missing_template(client, db) -> None:
    _, headers = hr_actor(db)

    response = client.get(ITEM_URL.format(template_id=9999), headers=headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam template not found"


# --- Update ----------------------------------------------------------------


def test_update_changes_name_and_description(client, db) -> None:
    user, headers = hr_actor(db)
    template = make_template(db, user.id, name="Old name", description="Old text")

    response = client.patch(
        ITEM_URL.format(template_id=template.id),
        headers=headers,
        json={"name": "New name", "description": "New text"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "New name"
    assert body["description"] == "New text"

    db.refresh(template)
    assert template.name == "New name"
    assert template.description == "New text"


def test_update_leaves_omitted_fields_untouched(client, db) -> None:
    user, headers = hr_actor(db)
    template = make_template(db, user.id, name="Keep name", description="Keep text")

    response = client.patch(
        ITEM_URL.format(template_id=template.id),
        headers=headers,
        json={"description": "Only this changes"},
    )

    assert response.status_code == 200
    assert response.json()["name"] == "Keep name"
    assert response.json()["description"] == "Only this changes"


def test_update_can_clear_the_description(client, db) -> None:
    user, headers = hr_actor(db)
    template = make_template(db, user.id, name="Name", description="Remove me")

    response = client.patch(
        ITEM_URL.format(template_id=template.id),
        headers=headers,
        json={"description": None},
    )

    assert response.status_code == 200
    assert response.json()["description"] is None


def test_update_refreshes_updated_at_and_preserves_created_at(client, db) -> None:
    user, headers = hr_actor(db)
    template = make_template(db, user.id, name="Timestamped")

    # Pin both timestamps into the past so a refresh is observable rather than
    # depending on two writes landing in different clock ticks.
    past = datetime(2020, 1, 1, tzinfo=timezone.utc)
    template.created_at = past
    template.updated_at = past
    db.commit()

    response = client.patch(
        ITEM_URL.format(template_id=template.id),
        headers=headers,
        json={"name": "Timestamped and renamed"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["updated_at"] > "2020-01-01"
    # ``created_at`` is immutable: an update must not rewrite it.
    assert body["created_at"].startswith("2020-01-01")


def test_update_preserves_the_original_creator(client, db) -> None:
    creator, creator_headers = hr_actor(db, HRRole.HR)
    template = make_template(db, creator.id, name="Owned")

    # A different, equally authorized HR user edits the template. The PRD states
    # no creator-only rule, so the edit is allowed and ownership is unchanged.
    _, other_headers = hr_actor(db, HRRole.HR_MANAGEMENT)

    response = client.patch(
        ITEM_URL.format(template_id=template.id),
        headers=other_headers,
        json={"name": "Edited by someone else"},
    )

    assert response.status_code == 200
    assert response.json()["created_by_hr_user_id"] == creator.id
    db.refresh(template)
    assert template.created_by_hr_user_id == creator.id


@pytest.mark.parametrize(
    "payload",
    [
        {"created_by_hr_user_id": 1},
        {"id": 42},
        {"created_at": "2020-01-01T00:00:00Z"},
        {"updated_at": "2020-01-01T00:00:00Z"},
        {"name": None},
        {"name": "   "},
        {"name": "x" * 201},
        {"unexpected": "field"},
    ],
)
def test_update_refuses_unauthorized_fields(client, db, payload) -> None:
    user, headers = hr_actor(db)
    template = make_template(db, user.id, name="Immutable")

    response = client.patch(
        ITEM_URL.format(template_id=template.id), headers=headers, json=payload
    )

    assert response.status_code == 422
    db.refresh(template)
    assert template.name == "Immutable"
    assert template.created_by_hr_user_id == user.id


def test_update_with_an_empty_payload_is_a_noop(client, db) -> None:
    user, headers = hr_actor(db)
    template = make_template(db, user.id, name="Unchanged")

    past = datetime(2020, 1, 1, tzinfo=timezone.utc)
    template.updated_at = past
    db.commit()

    response = client.patch(
        ITEM_URL.format(template_id=template.id), headers=headers, json={}
    )

    assert response.status_code == 200
    assert response.json()["name"] == "Unchanged"
    # Nothing was written, so ``updated_at`` must not look like a modification.
    assert response.json()["updated_at"].startswith("2020-01-01")


def test_update_returns_404_for_a_missing_template(client, db) -> None:
    _, headers = hr_actor(db)

    response = client.patch(
        ITEM_URL.format(template_id=9999), headers=headers, json={"name": "Ghost"}
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam template not found"


def test_update_service_refuses_system_managed_fields(db) -> None:
    """The service refuses a payload naming a system-managed field.

    The request schema already rejects these names, so this guards the service
    against a caller that builds the payload object directly. ``model_construct``
    is given an explicit ``_fields_set`` because it otherwise records only the
    fields the model declares, which would hide the forged name.
    """

    user, _ = hr_actor(db)
    template = make_template(db, user.id, name="Guarded")
    actor = _actor_for(db, user)

    forged = ExamTemplateUpdate.model_construct(
        _fields_set={"created_by_hr_user_id", "name"},
        created_by_hr_user_id=999,
        name="Hijacked",
    )

    with pytest.raises(ExamTemplateImmutableFieldError):
        update_exam_template(db, actor, template_id=template.id, request=forged)

    db.rollback()
    db.refresh(template)
    assert template.name == "Guarded"
    assert template.created_by_hr_user_id == user.id


# --- Deletion --------------------------------------------------------------


def test_delete_removes_the_template_and_its_question_bank(client, db) -> None:
    user, headers = hr_actor(db)
    template = make_template(db, user.id, name="Disposable")
    question = add_question(db, template.id, position=1)
    question_id = question.id

    response = client.delete(
        ITEM_URL.format(template_id=template.id), headers=headers
    )

    assert response.status_code == 204
    assert response.content == b""
    assert db.get(ExamTemplate, template.id) is None
    # The question bank is removed with the template, so no option row is left
    # pointing at a question that no longer exists.
    assert db.get(ExamTemplateQuestion, question_id) is None
    assert (
        db.scalars(
            select(ExamTemplateQuestionOption).where(
                ExamTemplateQuestionOption.exam_template_question_id == question_id
            )
        ).all()
        == []
    )


def test_delete_is_refused_while_an_exam_references_the_template(client, db) -> None:
    user, headers = hr_actor(db)
    template = make_template(db, user.id, name="In use")
    exam = make_exam(db, creator_id=user.id, template_id=template.id)

    response = client.delete(
        ITEM_URL.format(template_id=template.id), headers=headers
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "Exam template is still in use"
    # The template and the exam are both untouched.
    assert db.get(ExamTemplate, template.id) is not None
    assert db.get(Exam, exam.id).exam_template_id == template.id


def test_delete_returns_404_for_a_missing_template(client, db) -> None:
    _, headers = hr_actor(db)

    response = client.delete(ITEM_URL.format(template_id=9999), headers=headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam template not found"


def test_delete_service_refuses_a_referenced_template(db) -> None:
    user, _ = hr_actor(db)
    template = make_template(db, user.id, name="Referenced")
    make_exam(db, creator_id=user.id, template_id=template.id)
    actor = _actor_for(db, user)

    with pytest.raises(ExamTemplateInUseError):
        delete_exam_template(db, actor, template_id=template.id)

    db.rollback()
    assert db.get(ExamTemplate, template.id) is not None


def test_deleting_one_template_leaves_another_templates_snapshots_intact(
    client, db
) -> None:
    """Deleting a template cannot reach candidate evidence (Issue #338).

    The template under deletion has no exam, so the delete is allowed. Another
    template's exam, invitation, and snapshot must be entirely unaffected: the
    snapshot holds its own copy and has no foreign key back to a template.
    """

    user, headers = hr_actor(db)

    protected = make_template(db, user.id, name="Protected")
    protected_question = add_question(db, protected.id, position=1)
    exam = make_exam(db, creator_id=user.id, template_id=protected.id)
    _, snapshot_question = make_snapshot(db, exam_id=exam.id)
    before = snapshot_state(db, snapshot_question.id)

    disposable = make_template(db, user.id, name="Disposable")
    add_question(db, disposable.id, position=1)

    response = client.delete(
        ITEM_URL.format(template_id=disposable.id), headers=headers
    )

    assert response.status_code == 204
    assert snapshot_state(db, snapshot_question.id) == before
    # The protected template and its question bank are also untouched.
    assert db.get(ExamTemplate, protected.id) is not None
    assert db.get(ExamTemplateQuestion, protected_question.id) is not None


# --- Authorization ---------------------------------------------------------


@pytest.mark.parametrize(
    "role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT]
)
def test_every_hr_role_may_manage_templates(client, db, role) -> None:
    user, headers = hr_actor(db, role)

    created = client.post(
        COLLECTION_URL, headers=headers, json={"name": f"Template by {role.value}"}
    )
    assert created.status_code == 201

    template_id = created.json()["id"]
    assert client.get(COLLECTION_URL, headers=headers).status_code == 200
    assert (
        client.get(ITEM_URL.format(template_id=template_id), headers=headers).status_code
        == 200
    )
    assert (
        client.patch(
            ITEM_URL.format(template_id=template_id),
            headers=headers,
            json={"name": f"Renamed by {role.value}"},
        ).status_code
        == 200
    )
    assert (
        client.delete(
            ITEM_URL.format(template_id=template_id), headers=headers
        ).status_code
        == 204
    )


@pytest.mark.parametrize("role", ["TechnicalSupport", "candidate"])
def test_non_hr_roles_are_refused(client, db, role) -> None:
    """Technical Support and Candidate cannot reach any template route.

    ``get_authenticated_hr`` only ever resolves an HR session to an
    ``AuthenticatedHR``, so both identities fail at authentication with the
    dependency's own generic 401 rather than being filtered per route.
    """

    user = make_user(db, f"user-{role}", role)
    headers = auth_header(db, user)
    template = make_template(db, user.id, name="Existing")

    assert client.get(COLLECTION_URL, headers=headers).status_code == 401
    assert (
        client.post(COLLECTION_URL, headers=headers, json={"name": "Denied"}).status_code
        == 401
    )
    assert (
        client.get(ITEM_URL.format(template_id=template.id), headers=headers).status_code
        == 401
    )
    assert (
        client.patch(
            ITEM_URL.format(template_id=template.id),
            headers=headers,
            json={"name": "Denied"},
        ).status_code
        == 401
    )
    assert (
        client.delete(
            ITEM_URL.format(template_id=template.id), headers=headers
        ).status_code
        == 401
    )

    # Nothing was created, renamed, or removed.
    assert db.get(ExamTemplate, template.id).name == "Existing"
    assert len(db.scalars(select(ExamTemplate)).all()) == 1


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer not-a-real-token"},
        {"Authorization": "Basic abc"},
        {"Authorization": "Bearer "},
    ],
)
def test_missing_or_malformed_credentials_are_refused(client, db, headers) -> None:
    assert client.get(COLLECTION_URL, headers=headers).status_code == 401


def test_role_is_never_read_from_the_request(client, db) -> None:
    """A role supplied by the client cannot promote a refused identity."""

    user = make_user(db, "tech.user", "TechnicalSupport")
    headers = auth_header(db, user)
    headers["X-Role"] = "HRManagement"

    response = client.get(
        COLLECTION_URL, headers=headers, params={"role": "HRManagement"}
    )

    assert response.status_code == 401


# --- Candidate Snapshot architecture (Issue #338) --------------------------


def test_template_update_does_not_change_an_existing_snapshot(client, db) -> None:
    """Editing a template must never alter a snapshot already created.

    The snapshot holds its own copy of the question text, score, options, and
    answer key, so changing the template's metadata and its question bank leaves
    it byte-for-byte identical.
    """

    user, headers = hr_actor(db)
    template = make_template(db, user.id, name="Source", description="Original")
    question = add_question(db, template.id, position=1, question_text="Original text")
    exam = make_exam(db, creator_id=user.id, template_id=template.id)
    _, snapshot_question = make_snapshot(db, exam_id=exam.id)
    before = snapshot_state(db, snapshot_question.id)

    response = client.patch(
        ITEM_URL.format(template_id=template.id),
        headers=headers,
        json={"name": "Renamed source", "description": "Changed"},
    )

    assert response.status_code == 200
    assert snapshot_state(db, snapshot_question.id) == before

    # Editing the template's question bank is equally isolated from the snapshot.
    edited = client.patch(
        f"/api/v1/exam-templates/{template.id}/questions/{question.id}",
        headers=headers,
        json={"question_text": "Rewritten template text", "score": 9},
    )
    assert edited.status_code == 200
    assert snapshot_state(db, snapshot_question.id) == before


def test_an_existing_snapshot_does_not_lock_the_source_template(client, db) -> None:
    """Issue #338 requires snapshots to be immutable, not templates to be frozen.

    A template with an existing invitation snapshot must remain editable, so HR
    can prepare future invitations from it.
    """

    user, headers = hr_actor(db)
    template = make_template(db, user.id, name="Still editable")
    add_question(db, template.id, position=1)
    exam = make_exam(db, creator_id=user.id, template_id=template.id)
    make_snapshot(db, exam_id=exam.id)

    response = client.patch(
        ITEM_URL.format(template_id=template.id),
        headers=headers,
        json={"name": "Edited after snapshot"},
    )

    assert response.status_code == 200
    assert response.json()["name"] == "Edited after snapshot"


def test_template_creation_creates_no_snapshot_rows(client, db) -> None:
    """Template management touches only template entities, never snapshots."""

    user, headers = hr_actor(db)
    template = make_template(db, user.id, name="With exam")
    exam = make_exam(db, creator_id=user.id, template_id=template.id)
    make_snapshot(db, exam_id=exam.id)
    snapshot_count = len(db.scalars(select(ExamQuestion)).all())

    created = client.post(
        COLLECTION_URL, headers=headers, json={"name": "Brand new template"}
    )
    assert created.status_code == 201

    assert len(db.scalars(select(ExamQuestion)).all()) == snapshot_count
    assert created.json()["question_count"] == 0


def test_template_question_count_ignores_snapshot_rows(client, db) -> None:
    """``question_count`` counts template questions, not invitation snapshots."""

    user, headers = hr_actor(db)
    template = make_template(db, user.id, name="Counted")
    add_question(db, template.id, position=1)
    exam = make_exam(db, creator_id=user.id, template_id=template.id)
    make_snapshot(db, exam_id=exam.id)

    response = client.get(ITEM_URL.format(template_id=template.id), headers=headers)

    assert response.status_code == 200
    assert response.json()["question_count"] == 1


# --- Existing question endpoints still work --------------------------------


def test_question_management_endpoints_still_work(client, db) -> None:
    """The template routes must not disturb the existing question routes."""

    user, headers = hr_actor(db)
    template = make_template(db, user.id, name="Authoring")

    created = client.post(
        f"/api/v1/exam-templates/{template.id}/questions",
        headers=headers,
        json={
            "question_text": "What is dependency injection?",
            "score": 5,
            "position": 1,
            "options": [
                {"option_text": "Inverting control of dependencies", "position": 1,
                 "is_correct": True},
                {"option_text": "A build tool", "position": 2, "is_correct": False},
            ],
        },
    )
    assert created.status_code == 201
    question_id = created.json()["id"]

    listed = client.get(
        f"/api/v1/exam-templates/{template.id}/questions", headers=headers
    )
    assert listed.status_code == 200
    assert len(listed.json()) == 1

    # The new template listing reflects the question that was just authored.
    detail = client.get(ITEM_URL.format(template_id=template.id), headers=headers)
    assert detail.json()["question_count"] == 1

    deleted = client.delete(
        f"/api/v1/exam-templates/{template.id}/questions/{question_id}",
        headers=headers,
    )
    assert deleted.status_code == 204


# --- Service-level authorization -------------------------------------------


def test_service_refuses_an_unusable_role(db) -> None:
    """Authorization fails closed when the role cannot be resolved to an HRRole."""

    user, _ = hr_actor(db)
    actor = AuthenticatedHR(
        hr_user=user,
        role="HRManagement",
        session=None,
    )

    with pytest.raises(ExamTemplateAuthorizationError):
        list_exam_templates(db, actor)
    with pytest.raises(ExamTemplateAuthorizationError):
        get_exam_template(db, actor, template_id=1)


def test_service_reports_a_missing_template(db) -> None:
    user, _ = hr_actor(db)
    actor = _actor_for(db, user)

    with pytest.raises(ExamTemplateNotFoundError):
        get_exam_template(db, actor, template_id=9999)
    with pytest.raises(ExamTemplateNotFoundError):
        delete_exam_template(db, actor, template_id=9999)


def test_service_rolls_back_on_a_database_failure(db, monkeypatch) -> None:
    """A failed flush is rolled back and the original error re-raised unchanged."""

    user, _ = hr_actor(db)
    actor = _actor_for(db, user)
    request = type("Payload", (), {"name": "Will fail", "description": None})()

    def explode(*_args, **_kwargs):
        raise SQLAlchemyError("simulated failure")

    monkeypatch.setattr(Session, "flush", explode)

    with pytest.raises(SQLAlchemyError):
        create_exam_template(db, actor, request=request)

    monkeypatch.undo()
    assert db.scalars(select(ExamTemplate)).all() == []


# --- Helpers used by service-level tests -----------------------------------


def _actor_for(db: Session, user: HRUser) -> AuthenticatedHR:
    """Build the authenticated identity the session dependency would resolve."""

    issued = issue_session(db, user.id)
    db.commit()
    return AuthenticatedHR(
        hr_user=user,
        role=HRRole(user.role),
        session=issued.session,
    )
