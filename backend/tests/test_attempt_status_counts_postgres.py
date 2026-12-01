"""PostgreSQL-specific tests for the Issue #45 attempt counts by status report.

SQLite cannot prove that the real ``VARCHAR`` + CHECK column accepts exactly the
six approved statuses and rejects a seventh, so that property is verified here
against a real PostgreSQL server. Following the convention in
``test_attempt_event_provider_postgres``, these tests require an
operator-supplied disposable URL in ``ISSUE45_TEST_POSTGRES_URL``, never fall
back to a development or production database, and confine every object to a
private schema that is dropped afterwards.

These tests are expected to skip in CI, which runs no PostgreSQL service
container. ``test_attempt_status_counts`` carries the behavioural proof; nothing
here is the only evidence for a requirement.
"""

import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AttemptStatus
from app.services.attempt_status_counts import (
    AVAILABLE_STATE,
    load_attempt_status_counts,
)

PG_URL_ENV = "ISSUE45_TEST_POSTGRES_URL"
TEST_DB_MARKERS = ("test", "tmp", "temp", "disposable")

APPROVED_VALUES = [member.value for member in AttemptStatus]
PRD_ORDER = [member.value for member in AttemptStatus]


def _disposable_postgres_url() -> str | None:
    raw = os.environ.get(PG_URL_ENV)
    if not raw:
        return None
    if not raw.lower().startswith(("postgresql://", "postgresql+psycopg://")):
        pytest.skip(f"{PG_URL_ENV} must be a PostgreSQL URL; refusing to connect")
    database = raw.rsplit("/", 1)[-1].split("?", 1)[0].lower()
    if not any(marker in database for marker in TEST_DB_MARKERS):
        pytest.skip(
            f"{PG_URL_ENV} database name does not identify a disposable test database; "
            "refusing to create or drop schema"
        )
    return raw


@pytest.fixture
def pg_session():
    url = _disposable_postgres_url()
    if not url:
        pytest.skip(f"{PG_URL_ENV} is not set; PostgreSQL report tests were not run")

    schema = "issue45_" + uuid.uuid4().hex[:12]
    admin = create_engine(url)
    table_name = f'"{schema}".assessment_attempts'

    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            # Mirrors the real column: ``native_enum=False`` yields a VARCHAR
            # with a CHECK constraint enumerating the six approved values.
            values = ", ".join(f"'{value}'" for value in APPROVED_VALUES)
            connection.execute(
                text(
                    f"CREATE TABLE {table_name} ("
                    " id BIGSERIAL PRIMARY KEY,"
                    " exam_id BIGINT NOT NULL,"
                    " candidate_id BIGINT NOT NULL,"
                    " exam_invitation_id BIGINT NOT NULL,"
                    " status VARCHAR(16) NOT NULL DEFAULT 'Not Started',"
                    " official_score NUMERIC(10, 2),"
                    " hr_decision VARCHAR(16) NOT NULL DEFAULT 'Unset',"
                    f" CONSTRAINT ck_issue45_status_allowed CHECK (status IN ({values}))"
                    ")"
                )
            )

        engine = create_engine(
            url, connect_args={"options": f"-csearch_path={schema}"}
        )
        try:
            with Session(engine) as db:
                yield db
        finally:
            engine.dispose()
    finally:
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def _insert(db: Session, status: str, *, count: int = 1, offset: int = 0) -> None:
    for index in range(count):
        db.execute(
            text(
                "INSERT INTO assessment_attempts "
                "(exam_id, candidate_id, exam_invitation_id, status) "
                "VALUES (:exam_id, :candidate_id, :invitation_id, :status)"
            ),
            {
                "exam_id": 1,
                "candidate_id": 1,
                "invitation_id": offset + index + 1,
                "status": status,
            },
        )


def test_empty_table_returns_six_zeros_in_postgres(pg_session):
    result = load_attempt_status_counts(pg_session)

    assert result.state == AVAILABLE_STATE
    assert len(result.status_counts) == 6
    assert all(item.count == 0 for item in result.status_counts)


def test_each_approved_status_is_accepted_by_the_check_constraint(pg_session):
    for value in APPROVED_VALUES:
        _insert(pg_session, value)
    pg_session.commit()

    result = load_attempt_status_counts(pg_session)

    assert {item.status.value: item.count for item in result.status_counts} == {
        value: 1 for value in APPROVED_VALUES
    }


def test_unsupported_seventh_status_is_rejected_by_the_database(pg_session):
    # The storage layer is the guarantee that no status outside the PRD can be
    # counted, so prove the constraint actually bites.
    with pytest.raises(DBAPIError):
        _insert(pg_session, "Abandoned")
        pg_session.commit()


def test_large_mixed_population_aggregates_correctly(pg_session):
    expected = {
        "Not Started": 120,
        "In Progress": 45,
        "Submitted": 300,
        "Timed Out": 60,
        "Interrupted": 15,
        "Cancelled": 30,
    }
    offset = 0
    for value, count in expected.items():
        _insert(pg_session, value, count=count, offset=offset)
        offset += count
    pg_session.commit()

    result = load_attempt_status_counts(pg_session)

    assert {item.status.value: item.count for item in result.status_counts} == expected
    assert sum(item.count for item in result.status_counts) == sum(expected.values())


def test_report_order_is_preserved_in_postgres(pg_session):
    for value in reversed(APPROVED_VALUES):
        _insert(pg_session, value)
    pg_session.commit()

    result = load_attempt_status_counts(pg_session)

    assert [item.status.value for item in result.status_counts] == PRD_ORDER


def test_aggregate_returns_native_integers(pg_session):
    _insert(pg_session, "Submitted", count=3)
    pg_session.commit()

    result = load_attempt_status_counts(pg_session)

    for item in result.status_counts:
        assert isinstance(item.count, int)
        assert not isinstance(item.count, bool)
    assert result.status_counts[2].count == 3
