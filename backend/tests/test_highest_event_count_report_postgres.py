"""PostgreSQL-specific tests for the Issue #47 highest-event-count report.

SQLite cannot prove the properties that matter most here. ``event_type`` is a
native PostgreSQL enum restricted to the twelve approved values, so the database
itself is the guarantee that no thirteenth type can be counted; on SQLite a CHECK
constraint only stands in for it. Real enum behaviour, real aggregation over a
larger population, and real scope isolation are verified here against a
PostgreSQL server. Following the convention in
``test_attempt_status_counts_postgres`` and ``test_exam_score_statistics_postgres``,
these tests require an operator-supplied disposable URL in
``ISSUE47_TEST_POSTGRES_URL``, never fall back to a development or production
database, and confine every object to a private schema that is dropped
afterwards.

These tests are expected to skip in CI, which runs no PostgreSQL service
container. ``test_highest_event_count_report`` carries the behavioural proof;
nothing here is the only evidence for a requirement.
"""

import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.models.attempt_event import AttemptEventType
from app.services.highest_event_count_report import (
    AVAILABLE_STATE,
    EMPTY_STATE,
    load_highest_event_count_report,
)

PG_URL_ENV = "ISSUE47_TEST_POSTGRES_URL"
TEST_DB_MARKERS = ("test", "tmp", "temp", "disposable")

APPROVED_VALUES = [member.value for member in AttemptEventType]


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

    schema = "issue47_" + uuid.uuid4().hex[:12]
    admin = create_engine(url)
    attempts_table = f'"{schema}".assessment_attempts'
    events_table = f'"{schema}".attempt_events'

    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            # Mirrors the real storage: ``event_type`` is a native enum with
            # exactly the twelve approved values, so the database rejects a
            # thirteenth rather than this report having to police it.
            values = ", ".join(f"'{value}'" for value in APPROVED_VALUES)
            connection.execute(
                text(f'CREATE TYPE "{schema}".attempt_event_type AS ENUM ({values})')
            )
            connection.execute(
                text(
                    f"CREATE TABLE {attempts_table} ("
                    " id BIGSERIAL PRIMARY KEY,"
                    " exam_id BIGINT NOT NULL,"
                    " candidate_id BIGINT NOT NULL,"
                    " exam_invitation_id BIGINT NOT NULL,"
                    " status VARCHAR(16) NOT NULL DEFAULT 'Not Started'"
                    ")"
                )
            )
            connection.execute(
                text(
                    f"CREATE TABLE {events_table} ("
                    " id BIGSERIAL PRIMARY KEY,"
                    f' attempt_id BIGINT NOT NULL REFERENCES {attempts_table}(id),'
                    f' event_type "{schema}".attempt_event_type NOT NULL,'
                    " occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
                    " duration_seconds INTEGER,"
                    " event_metadata JSONB NOT NULL DEFAULT '{}'::jsonb"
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


def _add_attempt(db: Session, attempt_id: int, *, exam_id: int = 1) -> None:
    db.execute(
        text(
            "INSERT INTO assessment_attempts "
            "(id, exam_id, candidate_id, exam_invitation_id, status) "
            "VALUES (:id, :exam_id, :candidate_id, :invitation_id, 'Submitted')"
        ),
        {
            "id": attempt_id,
            "exam_id": exam_id,
            "candidate_id": attempt_id,
            "invitation_id": attempt_id,
        },
    )


def _add_event(db: Session, attempt_id: int, event_type: str) -> None:
    db.execute(
        text(
            "INSERT INTO attempt_events (attempt_id, event_type) "
            "VALUES (:attempt_id, :event_type)"
        ),
        {"attempt_id": attempt_id, "event_type": event_type},
    )


def _seed(db: Session, plan: dict[int, list[str]], *, exam_id: int = 1) -> None:
    for attempt_id, event_types in plan.items():
        _add_attempt(db, attempt_id, exam_id=exam_id)
        for event_type in event_types:
            _add_event(db, attempt_id, event_type)
    db.commit()


# ---------------------------------------------------------------------------
# Native enum behaviour
# ---------------------------------------------------------------------------


def test_every_approved_event_type_is_accepted_by_the_native_enum(pg_session):
    for index, value in enumerate(APPROVED_VALUES, start=1):
        _add_attempt(pg_session, index)
        _add_event(pg_session, index, value)
    pg_session.commit()

    result = load_highest_event_count_report(pg_session, exam_id=1)

    # Twelve attempts, one event each: every one of them ties at the maximum.
    assert result.state == AVAILABLE_STATE
    assert result.maximum_recorded_event_count == 1
    assert result.tied_attempt_count == len(APPROVED_VALUES)
    assert result.tied_attempt_ids == tuple(range(1, len(APPROVED_VALUES) + 1))


def test_unapproved_thirteenth_event_type_is_rejected_by_the_database(pg_session):
    # The storage layer is the guarantee that no type outside the approved set can
    # reach the report, so prove the native enum actually bites.
    _add_attempt(pg_session, 1)
    with pytest.raises(DBAPIError):
        _add_event(pg_session, 1, "Abandoned")
        pg_session.commit()


def test_incorrectly_cased_event_type_is_rejected_by_the_database(pg_session):
    _add_attempt(pg_session, 1)
    with pytest.raises(DBAPIError):
        _add_event(pg_session, 1, "tabhidden")
        pg_session.commit()


def test_tab_hidden_tab_visible_and_reentered_are_three_distinct_values(pg_session):
    _seed(pg_session, {1: ["TabHidden", "TabVisible", "Reentered"]})

    result = load_highest_event_count_report(pg_session, exam_id=1)

    assert result.maximum_recorded_event_count == 3


# ---------------------------------------------------------------------------
# Aggregation and tie selection
# ---------------------------------------------------------------------------


def test_large_mixed_population_aggregates_correctly(pg_session):
    # Attempts 1-3 tie at the maximum of 4; attempts 4-6 have fewer.
    _seed(
        pg_session,
        {
            1: ["TabHidden"] * 4,
            2: ["Idle"] * 4,
            3: ["CopyAttempt", "PasteAttempt", "RecordingGap", "TabVisible"],
            4: ["Idle"] * 3,
            5: ["Idle"] * 2,
            6: ["Idle"],
        },
    )

    result = load_highest_event_count_report(pg_session, exam_id=1)

    assert result.maximum_recorded_event_count == 4
    assert result.tied_attempt_count == 3
    assert result.tied_attempt_ids == (1, 2, 3)


def test_counts_accumulate_across_event_types_in_postgres(pg_session):
    _seed(pg_session, {1: ["TabHidden", "CameraStopped", "Idle", "NetworkRestored"]})

    result = load_highest_event_count_report(pg_session, exam_id=1)

    assert result.maximum_recorded_event_count == 4


def test_tie_order_is_ascending_in_postgres(pg_session):
    for attempt_id in (30, 10, 20):
        _add_attempt(pg_session, attempt_id)
        _add_event(pg_session, attempt_id, "Idle")
        _add_event(pg_session, attempt_id, "Idle")
    pg_session.commit()

    result = load_highest_event_count_report(pg_session, exam_id=1)

    assert result.tied_attempt_ids == (10, 20, 30)


def test_repeated_calls_are_deterministic_in_postgres(pg_session):
    _seed(pg_session, {2: ["Idle", "Idle"], 1: ["Idle", "Idle"]})

    first = load_highest_event_count_report(pg_session, exam_id=1)
    second = load_highest_event_count_report(pg_session, exam_id=1)

    assert first == second
    assert first.tied_attempt_ids == (1, 2)


def test_counts_are_native_integers_in_postgres(pg_session):
    _seed(pg_session, {1: ["Idle", "Idle"]})

    result = load_highest_event_count_report(pg_session, exam_id=1)

    assert isinstance(result.maximum_recorded_event_count, int)
    assert not isinstance(result.maximum_recorded_event_count, bool)
    assert isinstance(result.tied_attempt_count, int)
    assert not isinstance(result.tied_attempt_count, bool)


# ---------------------------------------------------------------------------
# Scope isolation
# ---------------------------------------------------------------------------


def test_another_exam_is_excluded_in_postgres(pg_session):
    _add_attempt(pg_session, 1, exam_id=1)
    _add_event(pg_session, 1, "TabHidden")
    _add_attempt(pg_session, 2, exam_id=2)
    for _ in range(6):
        _add_event(pg_session, 2, "TabHidden")
    pg_session.commit()

    result = load_highest_event_count_report(pg_session, exam_id=1)

    assert result.maximum_recorded_event_count == 1
    assert result.tied_attempt_ids == (1,)


def test_an_exam_with_only_other_exam_activity_returns_empty_in_postgres(pg_session):
    _add_attempt(pg_session, 1, exam_id=2)
    _add_event(pg_session, 1, "Idle")
    pg_session.commit()

    result = load_highest_event_count_report(pg_session, exam_id=1)

    assert result.state == EMPTY_STATE


# ---------------------------------------------------------------------------
# Empty results
# ---------------------------------------------------------------------------


def test_empty_tables_return_empty_in_postgres(pg_session):
    result = load_highest_event_count_report(pg_session, exam_id=1)

    assert result.state == EMPTY_STATE
    assert result.as_payload() == {"state": "empty"}


def test_attempts_with_no_events_return_empty_in_postgres(pg_session):
    _seed(pg_session, {1: [], 2: [], 3: []})

    result = load_highest_event_count_report(pg_session, exam_id=1)

    assert result.state == EMPTY_STATE
    assert result.tied_attempt_ids == ()


def test_one_positive_event_is_available_in_postgres(pg_session):
    _seed(pg_session, {1: ["TabVisible"], 2: []})

    result = load_highest_event_count_report(pg_session, exam_id=1)

    assert result.state == AVAILABLE_STATE
    assert result.maximum_recorded_event_count == 1
    assert result.tied_attempt_ids == (1,)


# ---------------------------------------------------------------------------
# Payload
# ---------------------------------------------------------------------------


def test_payload_shape_is_unchanged_in_postgres(pg_session):
    _seed(pg_session, {1: ["Idle", "Idle", "Idle"], 2: ["Idle", "Idle", "Idle"]})

    payload = load_highest_event_count_report(pg_session, exam_id=1).as_payload()

    assert payload == {
        "state": "available",
        "data": {
            "maximum_recorded_event_count": 3,
            "tied_attempt_count": 2,
        },
    }


def test_payload_excludes_attempt_identifiers_in_postgres(pg_session):
    _seed(pg_session, {51: ["Idle"], 53: ["Idle"]})

    result = load_highest_event_count_report(pg_session, exam_id=1)

    assert result.tied_attempt_ids == (51, 53)
    rendered = repr(result.as_payload())
    assert "51" not in rendered
    assert "53" not in rendered
