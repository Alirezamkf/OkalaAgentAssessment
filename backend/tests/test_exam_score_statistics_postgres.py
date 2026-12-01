"""PostgreSQL-specific tests for the Issue #46 exam score statistics report.

SQLite has no decimal type: its ``AVG`` returns a float, so it cannot prove that
the average keeps ``NUMERIC(10, 2)`` precision, that the three statistics come
back as ``Decimal``, or that the real status CHECK accepts exactly the six
approved values. Those properties are verified here against a real PostgreSQL
server. Following the convention in ``test_attempt_status_counts_postgres``,
these tests require an operator-supplied disposable URL in
``ISSUE46_TEST_POSTGRES_URL``, never fall back to a development or production
database, and confine every object to a private schema that is dropped
afterwards.

These tests are expected to skip in CI, which runs no PostgreSQL service
container. ``test_exam_score_statistics`` carries the behavioural proof; nothing
here is the only evidence for a requirement.
"""

import os
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AttemptStatus
from app.services.exam_score_statistics import (
    AVAILABLE_STATE,
    EMPTY_STATE,
    load_exam_score_statistics,
)

PG_URL_ENV = "ISSUE46_TEST_POSTGRES_URL"
TEST_DB_MARKERS = ("test", "tmp", "temp", "disposable")

APPROVED_VALUES = [member.value for member in AttemptStatus]
ELIGIBLE_VALUES = ("Submitted", "Timed Out", "Interrupted")
EXCLUDED_VALUES = ("Not Started", "In Progress", "Cancelled")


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

    schema = "issue46_" + uuid.uuid4().hex[:12]
    admin = create_engine(url)
    table_name = f'"{schema}".assessment_attempts'

    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            # Mirrors the real column: ``native_enum=False`` yields a VARCHAR
            # with a CHECK constraint enumerating the six approved values, and
            # ``official_score`` is a nullable NUMERIC(10, 2) with no range CHECK.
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
                    " max_score NUMERIC(10, 2),"
                    " hr_decision VARCHAR(16) NOT NULL DEFAULT 'Unset',"
                    f" CONSTRAINT ck_issue46_status_allowed CHECK (status IN ({values}))"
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


def _insert(
    db: Session,
    status: str,
    *,
    score=None,
    exam_id: int = 1,
    offset: int = 0,
    count: int = 1,
) -> None:
    for index in range(count):
        db.execute(
            text(
                "INSERT INTO assessment_attempts "
                "(exam_id, candidate_id, exam_invitation_id, status, official_score) "
                "VALUES (:exam_id, :candidate_id, :invitation_id, :status, :score)"
            ),
            {
                "exam_id": exam_id,
                "candidate_id": 1,
                "invitation_id": offset + index + 1,
                "status": status,
                "score": score,
            },
        )


# ---------------------------------------------------------------------------
# Decimal precision
# ---------------------------------------------------------------------------


def test_average_keeps_numeric_precision_as_decimal(pg_session):
    # 10 + 11 + 11 = 32 over 3 attempts. PostgreSQL AVG on NUMERIC returns a
    # high-precision Decimal, and the loader must not round or quantize it.
    for index, score in enumerate(("10.00", "11.00", "11.00")):
        _insert(pg_session, "Submitted", score=score, offset=index * 10)
    pg_session.commit()

    result = load_exam_score_statistics(pg_session, 1)

    assert result.state == AVAILABLE_STATE
    assert isinstance(result.average_score, Decimal)
    # Unrounded: not the two-decimal value a rounding rule would produce.
    assert result.average_score != Decimal("10.67")
    # Exact repeating value to PostgreSQL's NUMERIC division precision.
    assert abs(result.average_score - Decimal("32") / Decimal("3")) < Decimal(
        "0.0000000001"
    )
    # More precision than the column scale of two decimal places.
    assert -result.average_score.as_tuple().exponent > 2


def test_statistics_are_decimals_not_floats(pg_session):
    _insert(pg_session, "Submitted", score="13.25")
    pg_session.commit()

    result = load_exam_score_statistics(pg_session, 1)

    for value in (
        result.average_score,
        result.minimum_score,
        result.maximum_score,
    ):
        assert isinstance(value, Decimal)
        assert not isinstance(value, float)


def test_minimum_and_maximum_preserve_two_decimal_scale(pg_session):
    _insert(pg_session, "Submitted", score="10.05")
    _insert(pg_session, "Submitted", score="19.95")
    pg_session.commit()

    result = load_exam_score_statistics(pg_session, 1)

    assert result.minimum_score == Decimal("10.05")
    assert result.maximum_score == Decimal("19.95")
    assert result.average_score == Decimal("15.00")


def test_aggregate_returns_native_integer_count(pg_session):
    _insert(pg_session, "Submitted", score="10.00", count=3)
    pg_session.commit()

    result = load_exam_score_statistics(pg_session, 1)

    assert isinstance(result.eligible_finalized_score_count, int)
    assert not isinstance(result.eligible_finalized_score_count, bool)
    assert result.eligible_finalized_score_count == 3


# ---------------------------------------------------------------------------
# Eligibility across the real status column
# ---------------------------------------------------------------------------


def test_each_approved_status_is_accepted_by_the_check_constraint(pg_session):
    for index, value in enumerate(APPROVED_VALUES):
        _insert(pg_session, value, score="10.00", offset=index * 10)
    pg_session.commit()

    result = load_exam_score_statistics(pg_session, 1)

    # Only the three eligible statuses contribute.
    assert result.eligible_finalized_score_count == 3
    assert result.average_score == Decimal("10.00")


def test_unsupported_seventh_status_is_rejected_by_the_database(pg_session):
    # The storage layer is the guarantee that no status outside the PRD can reach
    # the report, so prove the constraint actually bites.
    with pytest.raises(DBAPIError):
        _insert(pg_session, "Abandoned", score="10.00")
        pg_session.commit()


def test_cancelled_attempt_with_a_score_is_excluded_in_postgres(pg_session):
    _insert(pg_session, "Cancelled", score="20.00")
    _insert(pg_session, "Submitted", score="10.00")
    pg_session.commit()

    result = load_exam_score_statistics(pg_session, 1)

    assert result.eligible_finalized_score_count == 1
    assert result.average_score == Decimal("10.00")
    assert result.maximum_score == Decimal("10.00")


def test_null_score_is_excluded_and_never_zero_in_postgres(pg_session):
    _insert(pg_session, "Submitted", score=None)
    _insert(pg_session, "Submitted", score="10.00")
    pg_session.commit()

    result = load_exam_score_statistics(pg_session, 1)

    assert result.eligible_finalized_score_count == 1
    assert result.minimum_score == Decimal("10.00")
    assert result.minimum_score != Decimal("0.00")


def test_another_exam_is_excluded_in_postgres(pg_session):
    _insert(pg_session, "Submitted", score="10.00", exam_id=1)
    _insert(pg_session, "Submitted", score="99.00", exam_id=2, offset=5)
    pg_session.commit()

    result = load_exam_score_statistics(pg_session, 1)

    assert result.eligible_finalized_score_count == 1
    assert result.maximum_score == Decimal("10.00")


def test_no_eligible_scores_returns_empty_in_postgres(pg_session):
    _insert(pg_session, "In Progress", score=None)
    _insert(pg_session, "Cancelled", score="20.00")
    _insert(pg_session, "Submitted", score=None, offset=10)
    pg_session.commit()

    result = load_exam_score_statistics(pg_session, 1)

    assert result.state == EMPTY_STATE
    assert result.eligible_finalized_score_count == 0
    assert result.as_payload() == {
        "state": "empty",
        "eligible_finalized_score_count": 0,
    }


def test_empty_table_returns_empty_in_postgres(pg_session):
    result = load_exam_score_statistics(pg_session, 1)

    assert result.state == EMPTY_STATE
    assert result.eligible_finalized_score_count == 0


# ---------------------------------------------------------------------------
# Larger mixed population
# ---------------------------------------------------------------------------


def test_large_mixed_population_aggregates_correctly(pg_session):
    # Eligible: 300 Submitted at 10.00, 60 Timed Out at 15.00, 15 Interrupted at
    # 20.00. Excluded: 120 Not Started, 45 In Progress, 30 Cancelled at 99.00,
    # plus 25 Submitted rows with a NULL score.
    offset = 0
    for value, count in (
        ("Not Started", 120),
        ("In Progress", 45),
        ("Submitted", 300),
        ("Timed Out", 60),
        ("Interrupted", 15),
        ("Cancelled", 30),
    ):
        score = {
            "Submitted": "10.00",
            "Timed Out": "15.00",
            "Interrupted": "20.00",
            "Cancelled": "99.00",
        }.get(value)
        _insert(pg_session, value, score=score, offset=offset, count=count)
        offset += count
    _insert(pg_session, "Submitted", score=None, offset=offset, count=25)
    pg_session.commit()

    result = load_exam_score_statistics(pg_session, 1)

    assert result.eligible_finalized_score_count == 375
    assert result.minimum_score == Decimal("10.00")
    assert result.maximum_score == Decimal("20.00")
    # (300*10 + 60*15 + 15*20) / 375 = 4200 / 375 = 11.2
    assert result.average_score == Decimal("11.2")


def test_payload_shape_is_unchanged_in_postgres(pg_session):
    _insert(pg_session, "Submitted", score="10.00")
    _insert(pg_session, "Timed Out", score="15.00")
    pg_session.commit()

    payload = load_exam_score_statistics(pg_session, 1).as_payload()

    assert payload == {
        "state": "available",
        "data": {
            "eligible_finalized_score_count": 2,
            "average_score": Decimal("12.5"),
            "minimum_score": Decimal("10.00"),
            "maximum_score": Decimal("15.00"),
        },
    }
