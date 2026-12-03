"""Issue #98 PostgreSQL integration tests: endpoint transaction ownership.

These require an operator-supplied disposable PostgreSQL URL in
``ISSUE98_TEST_POSTGRES_URL``. They never fall back to a development or
production database, and they are skipped when the variable is absent.

Why PostgreSQL and not SQLite
-----------------------------
Two things this issue depends on cannot be proved on SQLite:

* The consent service inserts inside a SAVEPOINT and the route owns the outer
  commit. On PostgreSQL a released savepoint is still part of the enclosing
  transaction, so the route's ``rollback()`` really does discard the row. SQLite
  commits a released savepoint on its own, so the same assertion there would be
  testing the engine's limitation rather than the route's behaviour.
* ``record_candidate_consent`` reads the invitation under ``SELECT ... FOR
  UPDATE``. SQLite ignores that clause, so only a real server shows two
  concurrent submissions through the endpoint serialising on the row lock.

What is proved here
-------------------
* The endpoint persists exactly one consent row through the real app.
* A repeat submission returns the original acceptance and writes nothing.
* A failed commit leaves no consent row behind.
* A failed commit leaves the invitation usable, so an honest retry succeeds.
* Concurrent submissions through the endpoint create exactly one row.
* The endpoint creates no assessment attempt.
"""

import os
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.services.candidate_consent import CONSENT_TEXT_VERSION
from app.services.invitation_token import (
    generate_invitation_token,
    hash_invitation_token,
)

PG_URL_ENV = "ISSUE98_TEST_POSTGRES_URL"
POSTGRES_URL = os.getenv(PG_URL_ENV)

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason=f"{PG_URL_ENV} is not set; PostgreSQL integration tests skipped",
)

ENDPOINT = "/api/v1/candidates/consent"
NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
PREFIX = "ISSUE98_"


@pytest.fixture
def engine():
    engine = create_engine(POSTGRES_URL, pool_size=12, max_overflow=4)
    try:
        yield engine
    finally:
        engine.dispose()


def cleanup(connection) -> None:
    """Remove this suite's rows, children before parents."""

    for statement in (
        "DELETE FROM candidate_consents WHERE exam_invitation_id IN ("
        "SELECT id FROM exam_invitations WHERE exam_id IN ("
        "SELECT id FROM exams WHERE name LIKE :prefix))",
        "DELETE FROM assessment_attempts WHERE exam_invitation_id IN ("
        "SELECT id FROM exam_invitations WHERE exam_id IN ("
        "SELECT id FROM exams WHERE name LIKE :prefix))",
        "DELETE FROM exam_invitations WHERE exam_id IN ("
        "SELECT id FROM exams WHERE name LIKE :prefix)",
        "DELETE FROM exams WHERE name LIKE :prefix",
    ):
        connection.execute(text(statement), {"prefix": f"{PREFIX}%"})
    connection.execute(
        text("DELETE FROM candidates WHERE email LIKE :prefix"),
        {"prefix": f"{PREFIX.lower()}%"},
    )
    connection.execute(
        text("DELETE FROM hr_users WHERE username LIKE :prefix"),
        {"prefix": f"{PREFIX.lower()}%"},
    )


def seed(engine, *, verified: bool = True) -> tuple[int, str]:
    """Create one published exam, one candidate and one invitation."""

    raw = generate_invitation_token()
    with engine.begin() as connection:
        cleanup(connection)

        hr_id = connection.execute(
            text(
                "INSERT INTO hr_users "
                "(username, password_hash, first_name, last_name, position) "
                "VALUES (:username, 'hash', 'Test', 'HR', 'Recruiter') "
                "RETURNING id"
            ),
            {"username": f"{PREFIX.lower()}hr"},
        ).scalar_one()

        exam_id = connection.execute(
            text(
                "INSERT INTO exams "
                "(name, status, duration_minutes, available_from, available_until, "
                "created_by_hr_user_id) "
                "VALUES (:name, 'Published', 25, :available_from, :available_until, "
                ":hr_id) RETURNING id"
            ),
            {
                "name": f"{PREFIX}Exam",
                "available_from": NOW - DAY,
                "available_until": NOW + DAY,
                "hr_id": hr_id,
            },
        ).scalar_one()

        candidate_id = connection.execute(
            text(
                "INSERT INTO candidates (first_name, last_name, email, phone) "
                "VALUES ('Sara', 'Ahmadi', :email, :phone) RETURNING id"
            ),
            {
                "email": f"{PREFIX.lower()}sara@example.com",
                "phone": "+989121234567",
            },
        ).scalar_one()

        invitation_id = connection.execute(
            text(
                "INSERT INTO exam_invitations "
                "(candidate_id, exam_id, token_hash, status, created_at, "
                "expires_at, failed_identity_attempts, identity_verified_at) "
                "VALUES (:candidate_id, :exam_id, :token_hash, 'Pending', "
                ":created_at, :expires_at, 0, :verified_at) RETURNING id"
            ),
            {
                "candidate_id": candidate_id,
                "exam_id": exam_id,
                "token_hash": hash_invitation_token(raw),
                "created_at": NOW - 2 * DAY,
                "expires_at": NOW + DAY,
                "verified_at": (NOW - timedelta(minutes=5)) if verified else None,
            },
        ).scalar_one()

    return invitation_id, raw


@pytest.fixture
def clock(monkeypatch):
    """Pin the server clock so the seeded window is valid.

    The endpoint calls the service without a ``now_fn``, so the service reads its
    own module clock. Both modules are patched, exactly as the SQLite suite does,
    otherwise the June-dated seed rows would be expired against the wall clock.
    """

    from app.services import candidate_consent as consent_module
    from app.services import invitation_validation as validation_module

    def now() -> datetime:
        return NOW

    monkeypatch.setattr(validation_module, "_utc_now", now)
    monkeypatch.setattr(consent_module, "_utc_now", now)
    return now


@pytest.fixture
def client(engine, clock):
    """The real app, with each request getting its own PostgreSQL session.

    A fresh session per request is what the production ``get_db`` dependency
    does, and it is what makes the concurrent test meaningful: two requests must
    not share a transaction.
    """

    from app.database.connection import get_db
    from app.main import app

    app.dependency_overrides[get_db] = lambda: Session(engine)
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def post(client: TestClient, token: str, **body):
    return client.post(ENDPOINT, json={"token": token, **body})


def consent_rows(engine, invitation_id: int) -> list[tuple]:
    with engine.connect() as connection:
        return list(
            connection.execute(
                text(
                    "SELECT id, exam_invitation_id, accepted_at, consent_text_version "
                    "FROM candidate_consents WHERE exam_invitation_id = :invitation_id"
                ),
                {"invitation_id": invitation_id},
            ).all()
        )


def attempt_rows(engine, invitation_id: int) -> list[tuple]:
    with engine.connect() as connection:
        return list(
            connection.execute(
                text(
                    "SELECT id FROM assessment_attempts "
                    "WHERE exam_invitation_id = :invitation_id"
                ),
                {"invitation_id": invitation_id},
            ).all()
        )


# ---------------------------------------------------------------------------
# Persistence through the endpoint
# ---------------------------------------------------------------------------


def test_endpoint_persists_one_consent_row(engine, client) -> None:
    invitation_id, raw = seed(engine)

    response = post(client, raw, accepted=True)

    assert response.status_code == 200
    rows = consent_rows(engine, invitation_id)
    assert len(rows) == 1
    assert rows[0].consent_text_version == CONSENT_TEXT_VERSION


def test_endpoint_creates_no_attempt(engine, client) -> None:
    invitation_id, raw = seed(engine)

    post(client, raw, accepted=True)

    assert attempt_rows(engine, invitation_id) == []


def test_repeat_through_the_endpoint_returns_the_original_and_writes_nothing(
    engine, client
) -> None:
    invitation_id, raw = seed(engine)

    first = post(client, raw, accepted=True)
    second = post(client, raw, accepted=True)

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["accepted_at"] == first.json()["accepted_at"]
    assert len(consent_rows(engine, invitation_id)) == 1


def test_unverified_identity_writes_nothing_on_postgres(engine, client) -> None:
    invitation_id, raw = seed(engine, verified=False)

    response = post(client, raw, accepted=True)

    assert response.status_code == 409
    assert consent_rows(engine, invitation_id) == []


# ---------------------------------------------------------------------------
# Transaction ownership: the route's rollback really discards the row
# ---------------------------------------------------------------------------


def test_a_failed_commit_leaves_no_consent_row(engine, client, monkeypatch) -> None:
    """The service's released savepoint must not survive the route's rollback."""

    invitation_id, raw = seed(engine)

    def failing_commit(self):
        raise SQLAlchemyError("commit failed")

    monkeypatch.setattr(Session, "commit", failing_commit)

    response = post(client, raw, accepted=True)

    assert response.status_code == 500
    assert response.json() == {"detail": "Consent could not be recorded"}
    assert consent_rows(engine, invitation_id) == []


def test_a_failed_commit_leaves_the_invitation_usable(engine, client, monkeypatch) -> None:
    """A rolled-back attempt must not block the candidate's honest retry."""

    invitation_id, raw = seed(engine)

    original_commit = Session.commit

    def failing_commit(self):
        raise SQLAlchemyError("commit failed")

    monkeypatch.setattr(Session, "commit", failing_commit)
    failed = post(client, raw, accepted=True)
    monkeypatch.setattr(Session, "commit", original_commit)

    assert failed.status_code == 500
    assert consent_rows(engine, invitation_id) == []

    retried = post(client, raw, accepted=True)

    assert retried.status_code == 200
    rows = consent_rows(engine, invitation_id)
    assert len(rows) == 1
    assert rows[0].consent_text_version == CONSENT_TEXT_VERSION


def test_a_failed_commit_does_not_poison_the_next_request(engine, client, monkeypatch) -> None:
    """The session is closed per request, so a failed one cannot leak state."""

    invitation_id, raw = seed(engine)

    original_commit = Session.commit

    def failing_commit(self):
        raise SQLAlchemyError("commit failed")

    monkeypatch.setattr(Session, "commit", failing_commit)
    post(client, raw, accepted=True)
    monkeypatch.setattr(Session, "commit", original_commit)

    # A different, unrelated invitation must be unaffected.
    second_invitation_id, second_raw = seed(engine)
    response = post(client, second_raw, accepted=True)

    assert response.status_code == 200
    assert len(consent_rows(engine, second_invitation_id)) == 1


# ---------------------------------------------------------------------------
# Concurrency through the endpoint
# ---------------------------------------------------------------------------


def test_concurrent_submissions_through_the_endpoint_create_one_row(engine, client) -> None:
    """Two simultaneous submissions must not both create a consent row.

    The route commits, so this exercises the whole path: the service's invitation
    row lock, the unique constraint, and the route's commit. Exactly one row may
    exist and both callers must be told they accepted.
    """

    invitation_id, raw = seed(engine)
    barrier = threading.Barrier(2)
    responses: list = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def submit() -> None:
        try:
            barrier.wait(timeout=10)
            result = post(client, raw, accepted=True)
            with lock:
                responses.append(result)
        except BaseException as error:  # noqa: BLE001 - reported below
            with lock:
                errors.append(error)

    threads = [threading.Thread(target=submit) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors, errors
    assert len(responses) == 2
    assert [response.status_code for response in responses] == [200, 200]

    rows = consent_rows(engine, invitation_id)
    assert len(rows) == 1

    timestamps = {response.json()["accepted_at"] for response in responses}
    assert len(timestamps) == 1
    stored = rows[0].accepted_at
    if stored.tzinfo is None:
        stored = stored.replace(tzinfo=timezone.utc)
    assert datetime.fromisoformat(timestamps.pop()) == stored
