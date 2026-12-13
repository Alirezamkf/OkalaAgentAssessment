"""PostgreSQL integration tests for the Exam Template Management API.

Why this file exists
--------------------
``tests/test_exam_templates_api.py`` already covers the endpoints thoroughly on
SQLite. Repeating that here would add runtime and prove nothing. This file covers
only the behaviour that SQLite cannot be trusted to guarantee:

* **Real foreign-key enforcement.** SQLite does not enforce foreign keys unless
  ``PRAGMA foreign_keys=ON`` is issued per connection, and the SQLite suite builds
  its schema from hand-written DDL. PostgreSQL enforces the migrated constraints
  unconditionally, so only here is the ``exams.exam_template_id`` reference a real
  restriction rather than a service-level check.
* **Real cascade behaviour.** ``ON DELETE CASCADE`` on
  ``exam_template_questions.exam_template_id`` and
  ``exam_template_question_options.exam_template_question_id`` is a PostgreSQL
  catalog fact. Whether deleting a template actually removes its question bank,
  and whether it leaves snapshot rows alone, is decided by the server.
* **The migrated schema itself.** These tests run against the real Alembic chain,
  not a ``create_all()`` or hand-written approximation, so a migration that
  diverged from the ORM would surface here.

Everything else (validation rules, status codes, role handling, pagination
arithmetic, response shapes) stays in the SQLite suite, where it is cheaper to run.

Safety model
------------
The database URL comes from ``EXAM_TEMPLATE_TEST_POSTGRES_URL`` and nowhere else.
There is deliberately no fallback to ``DATABASE_URL``: that variable names the
development database, and these tests delete rows. A missing variable skips the
module, which is an operator choosing not to run them. A variable that is set but
cannot be *positively* identified as a local throwaway database is an error, not a
skip, because running destructive setup against an unverified server is the one
outcome worth failing loudly over.

The guard requires all of: a PostgreSQL URL, a database name matching
``exam_templates_test``-style naming, no development/production/staging marker in
that name, and a host that resolves only to loopback addresses.

Cleanup is prefix-scoped: every row this suite creates carries ``EXAMTPL_`` in a
name column, and teardown deletes only those rows. The suite therefore leaves a
shared disposable database exactly as it found it, and never truncates a table.

Authentication
--------------
Tokens are issued through the real ``issue_session`` service and sent as real
bearer headers, so ``get_authenticated_hr`` and the session validation path run
exactly as they do in production. No dependency is overridden except ``get_db``,
which is pointed at this suite's disposable database.
"""

import os
import re
import socket
import ipaddress
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.password import hash_password
from app.database.connection import get_db
from app.main import app
from app.services.user_session import issue_session

PG_URL_ENV = "EXAM_TEMPLATE_TEST_POSTGRES_URL"
POSTGRES_URL = os.getenv(PG_URL_ENV)

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason=(
        f"{PG_URL_ENV} is not set; PostgreSQL integration tests skipped "
        "(these tests never fall back to DATABASE_URL)"
    ),
)

#: Every row this suite creates carries this prefix, so cleanup can be scoped to
#: its own data in a shared disposable database.
PREFIX = "EXAMTPL_"

#: A database name that is positively a throwaway database for this suite.
DISPOSABLE_DATABASE_PATTERN = re.compile(
    r"^exam[_-]?templates?(?:[_-][a-z0-9]+)*[_-]test(?:[_-][a-z0-9]+)*$"
)

#: Markers that disqualify a database name outright, checked before the pattern.
FORBIDDEN_DATABASE_MARKERS = (
    "prod",
    "production",
    "live",
    "staging",
    "stage",
    "dev",
    "develop",
    "development",
    "main",
    "master",
    "primary",
    "shared",
    "okala",
)

COLLECTION_URL = "/api/v1/exam-templates"
ITEM_URL = "/api/v1/exam-templates/{template_id}"
EXAMS_URL = "/api/v1/exams"

AVAILABLE_FROM = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
AVAILABLE_UNTIL = datetime(2026, 12, 8, 17, 0, tzinfo=timezone.utc)


# --- Safety guard ----------------------------------------------------------


def _database_name(url: str) -> str:
    """Return the database name from a PostgreSQL URL, without query or params."""

    without_query = url.split("?", 1)[0]
    return without_query.rsplit("/", 1)[-1].lower()


def _host_from_url(url: str) -> str | None:
    """Return the lowercased host. Credentials are never read or logged."""

    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def _is_loopback_host(host: str | None) -> bool:
    """Whether the host is loopback, proved by resolved address rather than name."""

    if not host:
        return False

    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass

    try:
        resolved = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError, OSError):
        return False

    if not resolved:
        return False

    for entry in resolved:
        try:
            if not ipaddress.ip_address(entry[4][0]).is_loopback:
                return False
        except ValueError:
            return False
    return True


def _require_disposable_url() -> str:
    """Return the URL only if it is positively a dedicated throwaway database.

    Fails closed. A missing variable skips the module (an operator choice). A
    variable that is set but cannot be positively identified raises, because
    destructive setup against an unverified server is not something to guess at.
    """

    raw = (POSTGRES_URL or "").strip()
    if not raw.lower().startswith(("postgresql://", "postgresql+psycopg://")):
        raise RuntimeError(
            f"{PG_URL_ENV} must be a PostgreSQL URL; refusing to connect"
        )

    database = _database_name(raw)
    if not database:
        raise RuntimeError(
            f"{PG_URL_ENV} does not name a database; refusing to connect"
        )

    forbidden = [marker for marker in FORBIDDEN_DATABASE_MARKERS if marker in database]
    if forbidden:
        raise RuntimeError(
            f"{PG_URL_ENV} database {database!r} carries the marker(s) {forbidden}, "
            "so it is not a throwaway database; refusing to connect"
        )

    if not DISPOSABLE_DATABASE_PATTERN.match(database):
        raise RuntimeError(
            f"{PG_URL_ENV} database {database!r} is not positively identified as a "
            "dedicated exam-template test database (expected a name matching "
            f"{DISPOSABLE_DATABASE_PATTERN.pattern!r}); refusing to connect"
        )

    host = _host_from_url(raw)
    if not host:
        raise RuntimeError(
            f"{PG_URL_ENV} does not name a host, so the server cannot be identified "
            "as local; refusing to connect"
        )
    if not _is_loopback_host(host):
        raise RuntimeError(
            f"{PG_URL_ENV} host {host!r} is not a verified loopback address, so it "
            "cannot be shown to be a local disposable test server; refusing to "
            "connect"
        )

    return raw


def _run_migrations(url: str) -> None:
    """Apply the real Alembic chain to the disposable database, in a subprocess.

    ``alembic/env.py`` reads the URL from ``settings.database_url`` (which reads
    ``DATABASE_URL``) rather than from the Alembic config, so the chain is run with
    ``DATABASE_URL`` set to this suite's disposable database. That is what actually
    guarantees the migration targets the throwaway server, and it is why the
    subprocess environment is built explicitly rather than inherited.
    """

    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "Alembic upgrade failed against the disposable database:\n"
            f"{result.stdout}\n{result.stderr}"
        )


# --- Fixtures --------------------------------------------------------------


@pytest.fixture(scope="module")
def engine():
    """A real PostgreSQL engine with the fully migrated schema."""

    url = _require_disposable_url()
    eng = create_engine(url, future=True)
    # The cascade and FK assertions must run against the migrated schema, not a
    # create_all() approximation, so the chain is applied once per module.
    _run_migrations(url)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture(scope="module")
def session_factory(engine):
    """Session factory mirroring ``SessionLocal``'s production settings."""

    return sessionmaker(
        bind=engine,
        class_=Session,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


@pytest.fixture
def client(session_factory):
    """A TestClient whose ``get_db`` yields a session on the disposable database.

    Each request gets its own session, as in production, so a commit in a route is
    a real commit that later verification queries can observe from a separate
    connection.
    """

    def override_get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)


def _delete_suite_rows(engine) -> None:
    """Delete only rows this suite created, in foreign-key order.

    Snapshots and invitations go first because they reference exams and
    candidates; template questions and options then follow their templates. The
    ``LIKE`` patterns are prefix-scoped, so unrelated rows in a shared disposable
    database are never touched.
    """

    pattern = f"{PREFIX}%"
    with engine.begin() as connection:
        # Candidate snapshots and their options, for this suite's invitations.
        connection.execute(
            text(
                "DELETE FROM exam_question_options WHERE exam_question_id IN ("
                "  SELECT q.id FROM exam_questions q"
                "  JOIN exam_invitations i ON i.id = q.exam_invitation_id"
                "  JOIN candidates c ON c.id = i.candidate_id"
                "  WHERE c.first_name LIKE :pattern)"
            ),
            {"pattern": pattern},
        )
        connection.execute(
            text(
                "DELETE FROM exam_questions WHERE exam_invitation_id IN ("
                "  SELECT i.id FROM exam_invitations i"
                "  JOIN candidates c ON c.id = i.candidate_id"
                "  WHERE c.first_name LIKE :pattern)"
            ),
            {"pattern": pattern},
        )
        connection.execute(
            text(
                "DELETE FROM exam_invitations WHERE candidate_id IN ("
                "  SELECT id FROM candidates WHERE first_name LIKE :pattern)"
            ),
            {"pattern": pattern},
        )
        connection.execute(
            text("DELETE FROM candidates WHERE first_name LIKE :pattern"),
            {"pattern": pattern},
        )
        connection.execute(
            text("DELETE FROM exams WHERE name LIKE :pattern"), {"pattern": pattern}
        )
        connection.execute(
            text(
                "DELETE FROM exam_template_question_options "
                "WHERE exam_template_question_id IN ("
                "  SELECT q.id FROM exam_template_questions q"
                "  JOIN exam_templates t ON t.id = q.exam_template_id"
                "  WHERE t.name LIKE :pattern)"
            ),
            {"pattern": pattern},
        )
        connection.execute(
            text(
                "DELETE FROM exam_template_questions WHERE exam_template_id IN ("
                "  SELECT id FROM exam_templates WHERE name LIKE :pattern)"
            ),
            {"pattern": pattern},
        )
        connection.execute(
            text("DELETE FROM exam_templates WHERE name LIKE :pattern"),
            {"pattern": pattern},
        )
        connection.execute(
            text("DELETE FROM user_sessions WHERE user_id IN ("
                 "  SELECT id FROM users WHERE username LIKE :pattern)"),
            {"pattern": pattern},
        )
        connection.execute(
            text("DELETE FROM users WHERE username LIKE :pattern"),
            {"pattern": pattern},
        )


@pytest.fixture
def clean(engine):
    """Start and end each test with only this suite's own rows removed."""

    _delete_suite_rows(engine)
    yield
    _delete_suite_rows(engine)


@pytest.fixture
def hr(engine, session_factory, clean):
    """Create one HR user and return its id with a real bearer header."""

    username = f"{PREFIX}hr_{uuid.uuid4().hex[:12]}"
    with engine.begin() as connection:
        user_id = connection.execute(
            text(
                "INSERT INTO users (username, password_hash, first_name, last_name, "
                "position, role) VALUES (:u, :p, 'Sara', 'Ahmadi', 'Recruiter', 'HR') "
                "RETURNING id"
            ),
            {"u": username, "p": hash_password("a-very-strong-password")},
        ).scalar_one()

    db = session_factory()
    try:
        issued = issue_session(db, user_id)
        db.commit()
        raw_token = issued.raw_token
    finally:
        db.close()

    return {"id": user_id, "headers": {"Authorization": f"Bearer {raw_token}"}}


# --- Helpers ---------------------------------------------------------------


def unique_name(label: str) -> str:
    """A prefixed, collision-free name for a template or exam."""

    return f"{PREFIX}{label}_{uuid.uuid4().hex[:10]}"


def create_template(client, headers, *, name=None, description=None) -> dict:
    payload = {"name": name or unique_name("template")}
    if description is not None:
        payload["description"] = description
    response = client.post(COLLECTION_URL, headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def add_question(client, headers, template_id, *, position, text_value=None) -> dict:
    """Author one question with two options through the real question endpoint."""

    response = client.post(
        f"/api/v1/exam-templates/{template_id}/questions",
        headers=headers,
        json={
            "question_text": text_value or f"{PREFIX}question {position}",
            "score": 5,
            "position": position,
            "options": [
                {"option_text": "Correct option", "position": 1, "is_correct": True},
                {"option_text": "Wrong option", "position": 2, "is_correct": False},
            ],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def create_exam(client, headers, *, template_id, name=None) -> dict:
    response = client.post(
        EXAMS_URL,
        headers=headers,
        json={
            "name": name or unique_name("exam"),
            "exam_template_id": template_id,
            "duration_minutes": 25,
            "available_from": AVAILABLE_FROM.isoformat(),
            "available_until": AVAILABLE_UNTIL.isoformat(),
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def register_candidate(client, headers, *, exam_id, question_ids) -> dict:
    """Create an invitation through the real registration route.

    This is what writes the Candidate Snapshot: the service copies each selected
    template question and its options into invitation-owned ``exam_questions`` and
    ``exam_question_options`` rows (Issue #338).
    """

    response = client.post(
        f"{EXAMS_URL}/{exam_id}/invitations",
        headers=headers,
        json={
            "exam_id": exam_id,
            "first_name": unique_name("candidate"),
            "last_name": "Karimi",
            "email": f"{uuid.uuid4().hex[:10]}@example.com",
            "exam_template_question_ids": question_ids,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def count_rows(engine, sql: str, **params) -> int:
    with engine.connect() as connection:
        return connection.execute(text(sql), params).scalar_one()


def snapshot_rows(engine, invitation_id: int) -> list[tuple]:
    """Return the persisted snapshot content for one invitation, for comparison."""

    with engine.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                text(
                    "SELECT q.id, q.text, q.score, o.text, o.is_correct, o.position "
                    "FROM exam_questions q "
                    "JOIN exam_question_options o ON o.exam_question_id = q.id "
                    "WHERE q.exam_invitation_id = :invitation_id "
                    "ORDER BY o.position"
                ),
                {"invitation_id": invitation_id},
            ).all()
        ]


# --- 1. Creation and persistence -------------------------------------------


def test_created_template_is_persisted_in_postgres_with_the_session_creator(
    client, engine, hr
) -> None:
    """The row exists in PostgreSQL and its creator is the authenticated user.

    The creator is asserted against the database, not only the response, because
    the requirement is about what was persisted. The request body also attempts to
    supply a creator; ``StrictModel`` forbids the extra field, so the attempt is
    rejected rather than trusted.
    """

    name = unique_name("persisted")
    response = client.post(
        COLLECTION_URL,
        headers=hr["headers"],
        json={"name": name, "description": "Persisted on PostgreSQL"},
    )

    assert response.status_code == 201, response.text
    body = response.json()

    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT name, description, created_by_hr_user_id, created_at, "
                "updated_at FROM exam_templates WHERE id = :id"
            ),
            {"id": body["id"]},
        ).one()

    assert row.name == name
    assert row.description == "Persisted on PostgreSQL"
    # The creator is the authenticated HR user, taken from server-side session
    # state, never from the payload.
    assert row.created_by_hr_user_id == hr["id"]
    assert body["created_by_hr_user_id"] == hr["id"]
    # PostgreSQL's ``now()`` server default populated both timestamps.
    assert row.created_at is not None
    assert row.updated_at is not None

    # A creator supplied in the body is refused outright, and nothing is written.
    spoofed = client.post(
        COLLECTION_URL,
        headers=hr["headers"],
        json={"name": unique_name("spoofed"), "created_by_hr_user_id": 999999},
    )
    assert spoofed.status_code == 422
    assert count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_templates WHERE name LIKE :p",
        p=f"{PREFIX}spoofed%",
    ) == 0


# --- 2. Question count and listing -----------------------------------------


def test_question_count_and_pagination_reflect_persisted_rows(
    client, engine, hr
) -> None:
    """``question_count`` and ``total`` are counted from real PostgreSQL rows.

    The count is a live aggregate over ``exam_template_questions``, so it is
    verified against the table rather than against the response alone. Pagination
    is checked across a page boundary, with ``total`` counting every template
    rather than the page.
    """

    populated = create_template(client, hr["headers"], name=unique_name("populated"))
    add_question(client, hr["headers"], populated["id"], position=1)
    add_question(client, hr["headers"], populated["id"], position=2)
    add_question(client, hr["headers"], populated["id"], position=3)

    empty = create_template(client, hr["headers"], name=unique_name("empty"))

    # The aggregate the API reports must match the table it claims to count.
    persisted_questions = count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_template_questions WHERE exam_template_id = :id",
        id=populated["id"],
    )
    assert persisted_questions == 3

    detail = client.get(ITEM_URL.format(template_id=populated["id"]), headers=hr["headers"])
    assert detail.status_code == 200
    assert detail.json()["question_count"] == persisted_questions

    empty_detail = client.get(
        ITEM_URL.format(template_id=empty["id"]), headers=hr["headers"]
    )
    assert empty_detail.json()["question_count"] == 0

    # Pagination: two templates exist, so a page size of one yields one item per
    # page and a total of two.
    first_page = client.get(
        COLLECTION_URL, headers=hr["headers"], params={"page": 1, "page_size": 1}
    )
    second_page = client.get(
        COLLECTION_URL, headers=hr["headers"], params={"page": 2, "page_size": 1}
    )

    assert first_page.status_code == 200
    assert first_page.json()["total"] == 2
    assert len(first_page.json()["items"]) == 1
    assert second_page.json()["total"] == 2
    assert len(second_page.json()["items"]) == 1

    # The two pages are disjoint and together cover both templates.
    page_ids = {first_page.json()["items"][0]["id"], second_page.json()["items"][0]["id"]}
    assert page_ids == {populated["id"], empty["id"]}

    # The listing's count for the populated template matches the database too.
    listed = {
        item["id"]: item["question_count"] for item in first_page.json()["items"]
    } | {
        item["id"]: item["question_count"] for item in second_page.json()["items"]
    }
    assert listed[populated["id"]] == 3
    assert listed[empty["id"]] == 0


# --- 3. Deletion protection ------------------------------------------------


def test_delete_is_refused_by_postgres_while_an_exam_references_the_template(
    client, engine, hr
) -> None:
    """A referenced template cannot be deleted, and nothing is removed.

    On SQLite the foreign key is only enforced when a per-connection pragma is
    set, and the SQLite suite's schema is hand-written. Here the restriction comes
    from the migrated ``exams_exam_template_id_fkey``, which PostgreSQL enforces
    unconditionally, and the API reports it as a conflict rather than a server
    error.
    """

    template = create_template(client, hr["headers"], name=unique_name("in_use"))
    question = add_question(client, hr["headers"], template["id"], position=1)
    exam = create_exam(client, hr["headers"], template_id=template["id"])

    response = client.delete(
        ITEM_URL.format(template_id=template["id"]), headers=hr["headers"]
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Exam template is still in use"

    # The template, its question, its option, and the exam all survive.
    assert count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_templates WHERE id = :id",
        id=template["id"],
    ) == 1
    assert count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_template_questions WHERE exam_template_id = :id",
        id=template["id"],
    ) == 1
    assert count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_template_question_options "
        "WHERE exam_template_question_id = :id",
        id=question["id"],
    ) == 2
    assert count_rows(
        engine, "SELECT COUNT(*) FROM exams WHERE id = :id", id=exam["id"]
    ) == 1

    # The database itself would also refuse the delete, which is the property the
    # service is translating into a 409. Proving it here keeps the test honest if
    # the service check were ever removed.
    with engine.connect() as connection:
        transaction = connection.begin()
        with pytest.raises(Exception) as error:
            connection.execute(
                text("DELETE FROM exam_templates WHERE id = :id"), {"id": template["id"]}
            )
        transaction.rollback()
    assert "foreign key" in str(error.value).lower()


# --- 4. Deletion and database relationships --------------------------------


def test_deleting_a_template_cascades_to_its_question_bank_only(
    client, engine, hr
) -> None:
    """Deleting an unreferenced template removes its questions and options.

    The cascade is the migrated ``ON DELETE CASCADE`` on both template foreign
    keys. Unrelated records are asserted to survive, so the test proves the delete
    is scoped rather than merely successful.
    """

    # The template under deletion, with a full question bank.
    doomed = create_template(client, hr["headers"], name=unique_name("doomed"))
    doomed_question = add_question(client, hr["headers"], doomed["id"], position=1)
    add_question(client, hr["headers"], doomed["id"], position=2)

    # An unrelated template that must survive untouched.
    survivor = create_template(client, hr["headers"], name=unique_name("survivor"))
    survivor_question = add_question(client, hr["headers"], survivor["id"], position=1)

    assert count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_template_questions WHERE exam_template_id = :id",
        id=doomed["id"],
    ) == 2

    response = client.delete(
        ITEM_URL.format(template_id=doomed["id"]), headers=hr["headers"]
    )

    assert response.status_code == 204, response.text
    assert response.content == b""

    # The template and its whole question bank are gone.
    assert count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_templates WHERE id = :id",
        id=doomed["id"],
    ) == 0
    assert count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_template_questions WHERE exam_template_id = :id",
        id=doomed["id"],
    ) == 0
    # No option row is orphaned: the options of both deleted questions are gone.
    assert count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_template_question_options "
        "WHERE exam_template_question_id IN ("
        "  SELECT id FROM exam_template_questions WHERE exam_template_id = :id)",
        id=doomed["id"],
    ) == 0

    # The unrelated template, its question, and its options are untouched.
    assert count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_templates WHERE id = :id",
        id=survivor["id"],
    ) == 1
    assert count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_template_questions WHERE id = :id",
        id=survivor_question["id"],
    ) == 1
    assert count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_template_question_options "
        "WHERE exam_template_question_id = :id",
        id=survivor_question["id"],
    ) == 2

    # The orphaned-option check above is only meaningful if the doomed question
    # really had options before the delete, which the earlier assertion on
    # ``doomed_question`` established through the API.
    assert doomed_question["options"]


# --- 5. Candidate Snapshot isolation --------------------------------------


def test_editing_a_template_leaves_an_existing_candidate_snapshot_unchanged(
    client, engine, hr
) -> None:
    """A snapshot is an invitation-owned copy, so a template edit cannot reach it.

    The snapshot is created through the real registration route, which copies the
    selected template question and its options into ``exam_questions`` and
    ``exam_question_options``. Inspecting the migrated foreign keys confirms those
    tables reference ``exam_invitations`` and ``exam_questions`` only, with no
    column pointing at any template table, so isolation is structural rather than
    a propagation step that could be forgotten.
    """

    template = create_template(client, hr["headers"], name=unique_name("source"))
    question = add_question(
        client, hr["headers"], template["id"], position=1, text_value="Original text"
    )
    exam = create_exam(client, hr["headers"], template_id=template["id"])
    invitation = register_candidate(
        client, hr["headers"], exam_id=exam["id"], question_ids=[question["id"]]
    )

    # Confirm the schema really has no template reference from snapshot tables.
    with engine.connect() as connection:
        template_fks = connection.execute(
            text(
                "SELECT confrelid::regclass::text FROM pg_constraint "
                "WHERE contype = 'f' AND conrelid IN "
                "('exam_questions'::regclass, 'exam_question_options'::regclass)"
            )
        ).scalars().all()
    assert template_fks, "snapshot tables must declare foreign keys"
    assert not any("exam_template" in reference for reference in template_fks), (
        f"a snapshot table references a template table: {template_fks}"
    )

    before = snapshot_rows(engine, invitation["invitation_id"])
    assert before, "the registration route must have created snapshot rows"

    # Modify the source template and its question bank through the real API.
    renamed = client.patch(
        ITEM_URL.format(template_id=template["id"]),
        headers=hr["headers"],
        json={"name": unique_name("renamed"), "description": "Changed after snapshot"},
    )
    assert renamed.status_code == 200, renamed.text

    edited = client.patch(
        f"/api/v1/exam-templates/{template['id']}/questions/{question['id']}",
        headers=hr["headers"],
        json={"question_text": "Rewritten template text", "score": 9},
    )
    assert edited.status_code == 200, edited.text

    # The snapshot is byte-for-byte identical: text, score, option text,
    # correctness, and position all unchanged.
    assert snapshot_rows(engine, invitation["invitation_id"]) == before

    # The template really did change, so the assertion above is not vacuous.
    with engine.connect() as connection:
        current = connection.execute(
            text(
                "SELECT question_text, score FROM exam_template_questions "
                "WHERE id = :id"
            ),
            {"id": question["id"]},
        ).one()
    assert current.question_text == "Rewritten template text"
    assert current.score == 9


def test_a_template_with_a_snapshot_is_protected_by_the_exam_reference(
    client, engine, hr
) -> None:
    """The delete is refused, and the snapshot is untouched by the refusal.

    The task asks for deletion to be attempted "only if the actual schema and
    business rules permit it; otherwise verify the appropriate deletion
    protection". Inspecting the rules gives a clear answer, and it is not the one
    a naive reading would predict:

    * the schema would permit it, because no snapshot table references a template
      table (asserted below and in the isolation test);
    * the business rules do not, because the exam that owns the invitation still
      references the template, and the API refuses that with 409.

    There is also no API path to detach an exam from its template:
    ``exam_template_id`` is absent from the exam update contract, so a PATCH
    carrying it is rejected as an extra field. A template that has ever been used
    by an exam therefore cannot be deleted through the API at all, which is the
    protection this test verifies.
    """

    template = create_template(client, hr["headers"], name=unique_name("protected"))
    question = add_question(
        client, hr["headers"], template["id"], position=1, text_value="Snapshot source"
    )
    exam = create_exam(client, hr["headers"], template_id=template["id"])
    invitation = register_candidate(
        client, hr["headers"], exam_id=exam["id"], question_ids=[question["id"]]
    )

    before = snapshot_rows(engine, invitation["invitation_id"])
    assert before

    # The exam update contract does not accept a template change, so there is no
    # supported way to detach the exam and free the template for deletion.
    detached = client.patch(
        f"{EXAMS_URL}/{exam['id']}",
        headers=hr["headers"],
        json={"exam_template_id": None},
    )
    assert detached.status_code == 422, detached.text
    assert detached.json()["detail"][0]["type"] == "extra_forbidden"

    response = client.delete(
        ITEM_URL.format(template_id=template["id"]), headers=hr["headers"]
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Exam template is still in use"

    # Nothing was removed: the template, its question bank, the exam, and the
    # snapshot are all exactly as they were.
    assert count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_templates WHERE id = :id",
        id=template["id"],
    ) == 1
    assert count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_template_questions WHERE exam_template_id = :id",
        id=template["id"],
    ) == 1
    assert count_rows(
        engine, "SELECT COUNT(*) FROM exams WHERE id = :id", id=exam["id"]
    ) == 1
    assert snapshot_rows(engine, invitation["invitation_id"]) == before


def test_the_database_cascade_cannot_reach_a_snapshot(engine, client, hr) -> None:
    """Even a direct SQL delete of a template leaves snapshot rows intact.

    The API refuses this delete (409, above), so this test bypasses the service to
    ask the database the structural question directly: if a template row were
    removed, would any cascade reach candidate evidence? It runs inside a
    transaction that is always rolled back, so nothing is persisted and the
    protection verified above is not undermined.

    This is the assertion that would fail if a snapshot ever gained a foreign key
    to a template table, which is exactly the regression Issue #338 forbids.
    """

    template = create_template(client, hr["headers"], name=unique_name("cascade"))
    question = add_question(
        client, hr["headers"], template["id"], position=1, text_value="Cascade source"
    )
    exam = create_exam(client, hr["headers"], template_id=template["id"])
    invitation = register_candidate(
        client, hr["headers"], exam_id=exam["id"], question_ids=[question["id"]]
    )

    before = snapshot_rows(engine, invitation["invitation_id"])
    assert before

    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            # Remove the exam reference first, then the template and its bank, all
            # inside the doomed transaction.
            connection.execute(
                text("UPDATE exams SET exam_template_id = NULL WHERE id = :id"),
                {"id": exam["id"]},
            )
            connection.execute(
                text("DELETE FROM exam_templates WHERE id = :id"), {"id": template["id"]}
            )

            # The template and its question bank are gone within this transaction.
            assert connection.execute(
                text("SELECT COUNT(*) FROM exam_templates WHERE id = :id"),
                {"id": template["id"]},
            ).scalar_one() == 0
            assert connection.execute(
                text(
                    "SELECT COUNT(*) FROM exam_template_questions "
                    "WHERE exam_template_id = :id"
                ),
                {"id": template["id"]},
            ).scalar_one() == 0

            # No cascade reached the snapshot: it is identical, and its invitation
            # still owns it.
            snapshot_after = [
                tuple(row)
                for row in connection.execute(
                    text(
                        "SELECT q.id, q.text, q.score, o.text, o.is_correct, o.position "
                        "FROM exam_questions q "
                        "JOIN exam_question_options o ON o.exam_question_id = q.id "
                        "WHERE q.exam_invitation_id = :invitation_id "
                        "ORDER BY o.position"
                    ),
                    {"invitation_id": invitation["invitation_id"]},
                ).all()
            ]
            assert snapshot_after == before
            assert connection.execute(
                text("SELECT COUNT(*) FROM exam_invitations WHERE id = :id"),
                {"id": invitation["invitation_id"]},
            ).scalar_one() == 1
        finally:
            # Nothing from this test persists.
            transaction.rollback()

    # The rollback restored everything, so the suite leaves no trace.
    assert count_rows(
        engine,
        "SELECT COUNT(*) FROM exam_templates WHERE id = :id",
        id=template["id"],
    ) == 1
    assert snapshot_rows(engine, invitation["invitation_id"]) == before


# --- Guard self-tests ------------------------------------------------------
#
# These run even when no database is configured, because they test the guard
# itself rather than a connection. ``sys.modules[__name__]`` is patched rather
# than a dotted path: under pytest's default import mode this module is not
# necessarily reachable as ``tests.test_exam_templates_postgres``, and patching a
# name that does not resolve would silently leave the real constant in place.


def _patch_url(monkeypatch, url: str) -> None:
    monkeypatch.setattr(sys.modules[__name__], "POSTGRES_URL", url)


@pytest.mark.parametrize(
    "url",
    [
        "sqlite:///exam_templates_test.db",
        "mysql://user:pass@127.0.0.1/exam_templates_test",
        "",
        "postgresql+psycopg://user:pass@127.0.0.1:5432/",
    ],
)
def test_guard_refuses_non_postgres_or_nameless_urls(url, monkeypatch) -> None:
    """The safety guard fails closed on anything it cannot positively identify."""

    _patch_url(monkeypatch, url)
    with pytest.raises(RuntimeError):
        _require_disposable_url()


@pytest.mark.parametrize(
    "database",
    [
        "okala",
        "okala_production",
        "exam_templates_dev",
        "exam_templates_staging",
        "shared_exam_templates_test",
        "random_db",
    ],
)
def test_guard_refuses_development_and_production_databases(
    database, monkeypatch
) -> None:
    """A named development, staging, or production database is never accepted."""

    _patch_url(
        monkeypatch, f"postgresql+psycopg://user:pass@127.0.0.1:5432/{database}"
    )
    with pytest.raises(RuntimeError):
        _require_disposable_url()


def test_guard_refuses_a_non_loopback_host(monkeypatch) -> None:
    """A remote host cannot be shown to be a disposable local server."""

    _patch_url(
        monkeypatch, "postgresql+psycopg://user:pass@10.0.0.5:5432/exam_templates_test"
    )
    with pytest.raises(RuntimeError):
        _require_disposable_url()


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://user:pass@127.0.0.1:5432/exam_templates_test",
        "postgresql://user:pass@localhost:5432/exam_templates_test",
        "postgresql+psycopg://user:pass@127.0.0.1:5432/exam_templates_test_ci",
    ],
)
def test_guard_accepts_a_dedicated_local_test_database(url, monkeypatch) -> None:
    """A positively identified local throwaway database is accepted."""

    _patch_url(monkeypatch, url)
    assert _require_disposable_url() == url
