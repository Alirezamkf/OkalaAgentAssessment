"""Focused tests for the Issue #47 highest-event-count report.

The report is exercised against in-memory SQLite tables that mirror
``attempt_events`` and ``assessment_attempts``, so the aggregate runs through real
SQL and a real ``Session`` rather than a stub. No test contacts PostgreSQL, the
Agent Service, or an LLM; the PostgreSQL-specific properties live in
``test_highest_event_count_report_postgres``.

These tests carry the behavioural proof for the service. The PostgreSQL module is
gated on an operator-supplied disposable URL and skips in CI, so nothing here may
depend on it.
"""

import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

# Backend settings require DATABASE_URL at import time. These tests never use the
# configured database, so provide an inert placeholder only when the environment
# has not already supplied one.
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.models.attempt_event import AttemptEventType  # noqa: E402
from app.services import highest_event_count_report as report  # noqa: E402
from app.services.highest_event_count_report import (  # noqa: E402
    AVAILABLE_STATE,
    EMPTY_STATE,
    HighestEventCountReport,
    UnknownReportedEventTypeError,
    build_highest_event_count_query,
    load_highest_event_count_report,
)

APPROVED_VALUES = [member.value for member in AttemptEventType]

# The eleven types the approved PRD event table lists (section 8, page 11).
PRD_EVENT_TYPES = (
    "TabHidden",
    "CameraStopped",
    "ScreenShareStopped",
    "CopyAttempt",
    "PasteAttempt",
    "Reentered",
    "ConcurrentSessionBlocked",
    "Idle",
    "NetworkDisconnected",
    "NetworkRestored",
    "RecordingGap",
)

# ``TabVisible`` is the Issue #18 product-owner refinement, not a PRD value.
ISSUE_18_EVENT_TYPE = "TabVisible"


def _ddl(*, enforce_event_type: bool) -> tuple[str, str]:
    """Return DDL mirroring the two tables the report reads.

    ``enforce_event_type`` adds the CHECK constraint that stands in for the
    native PostgreSQL enum on SQLite. The invalid-type test drops it so an
    unapproved value can be persisted at all.

    Two statements are returned separately because SQLite executes one statement
    per call.
    """

    values = ", ".join("'" + value + "'" for value in APPROVED_VALUES)
    check = (
        ",\n    CONSTRAINT ck_attempt_events_type_allowed"
        " CHECK (event_type IN (" + values + "))"
        if enforce_event_type
        else ""
    )
    attempts_ddl = """
CREATE TABLE assessment_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exam_id INTEGER NOT NULL,
    candidate_id INTEGER NOT NULL,
    exam_invitation_id INTEGER NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'Not Started'
)
"""
    events_ddl = """
CREATE TABLE attempt_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id INTEGER NOT NULL,
    event_type VARCHAR(32) NOT NULL,
    occurred_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    duration_seconds INTEGER,
    event_metadata TEXT NOT NULL DEFAULT '{}'""" + check + """
)
"""
    return attempts_ddl, events_ddl


def _create_schema(connection, *, enforce_event_type: bool) -> None:
    for statement in _ddl(enforce_event_type=enforce_event_type):
        connection.exec_driver_sql(statement)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        _create_schema(connection, enforce_event_type=True)
    with Session(engine) as db:
        yield db
    engine.dispose()


@pytest.fixture
def loose_session():
    """A session whose event table has no CHECK constraint.

    Used only to prove that an unapproved persisted value is rejected rather than
    silently dropped. A well-formed database cannot reach this state.
    """

    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        _create_schema(connection, enforce_event_type=False)
    with Session(engine) as db:
        yield db
    engine.dispose()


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
    """Create one attempt per key and one event per listed type."""

    for attempt_id, event_types in plan.items():
        _add_attempt(db, attempt_id, exam_id=exam_id)
        for event_type in event_types:
            _add_event(db, attempt_id, event_type)
    db.commit()


# ---------------------------------------------------------------------------
# The twelve approved event types
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("event_type", APPROVED_VALUES, ids=lambda v: v)
def test_each_approved_event_type_is_counted(session, event_type):
    _seed(session, {1: [event_type]})

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.state == AVAILABLE_STATE
    assert result.maximum_recorded_event_count == 1
    assert result.tied_attempt_ids == (1,)


def test_the_enum_holds_exactly_the_eleven_prd_types_plus_tab_visible():
    # Provenance matters: the approved PRD table lists eleven types, and
    # ``TabVisible`` is the Issue #18 refinement. The application recognises
    # twelve, and this test pins both the count and the split.
    assert len(APPROVED_VALUES) == 12
    assert set(PRD_EVENT_TYPES) <= set(APPROVED_VALUES)
    assert ISSUE_18_EVENT_TYPE in APPROVED_VALUES
    assert ISSUE_18_EVENT_TYPE not in PRD_EVENT_TYPES
    assert set(APPROVED_VALUES) == set(PRD_EVENT_TYPES) | {ISSUE_18_EVENT_TYPE}


def test_tab_hidden_tab_visible_and_reentered_stay_distinct(session):
    # Three separate events on one attempt, not one event rewritten into another.
    _seed(session, {1: ["TabHidden", "TabVisible", "Reentered"]})

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.maximum_recorded_event_count == 3


def test_tab_visible_is_never_folded_into_reentered(session):
    # If TabVisible were folded into Reentered, attempt 2 would tie at two.
    _seed(session, {1: ["TabVisible", "TabVisible"], 2: ["Reentered"]})

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.maximum_recorded_event_count == 2
    assert result.tied_attempt_ids == (1,)


# ---------------------------------------------------------------------------
# Counting
# ---------------------------------------------------------------------------


def test_per_attempt_counts_are_correct(session):
    _seed(
        session,
        {
            1: ["TabHidden"],
            2: ["TabHidden", "CopyAttempt"],
            3: ["Idle", "Idle", "Idle"],
        },
    )

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.maximum_recorded_event_count == 3
    assert result.tied_attempt_ids == (3,)


def test_counts_accumulate_across_event_types(session):
    # The query groups by (attempt_id, event_type), so the tally must sum across
    # types rather than report only the largest single type.
    _seed(session, {1: ["TabHidden", "CopyAttempt", "Idle", "RecordingGap"]})

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.maximum_recorded_event_count == 4


def test_a_single_highest_attempt_is_selected(session):
    _seed(
        session,
        {
            1: ["TabHidden"],
            2: ["TabHidden", "TabHidden", "TabHidden"],
            3: ["TabHidden", "TabHidden"],
        },
    )

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.maximum_recorded_event_count == 3
    assert result.tied_attempt_count == 1
    assert result.tied_attempt_ids == (2,)


def test_every_attempt_tied_at_the_maximum_is_returned(session):
    _seed(
        session,
        {
            1: ["TabHidden", "Idle"],
            2: ["TabHidden"],
            3: ["Idle", "Idle"],
            4: ["CopyAttempt", "PasteAttempt"],
        },
    )

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.maximum_recorded_event_count == 2
    assert result.tied_attempt_count == 3
    assert result.tied_attempt_ids == (1, 3, 4)


def test_global_report_finds_ties_across_exam_boundaries(session):
    _add_attempt(session, 1, exam_id=1)
    _add_attempt(session, 2, exam_id=1)
    _add_attempt(session, 3, exam_id=2)
    for event_type in ("TabHidden", "Idle"):
        _add_event(session, 1, event_type)
        _add_event(session, 3, event_type)
    _add_event(session, 2, "CopyAttempt")
    session.commit()

    result = load_highest_event_count_report(session)

    assert result.maximum_recorded_event_count == 2
    assert result.tied_attempt_count == 2
    assert result.tied_attempt_ids == (1, 3)


def test_tie_order_is_ascending_regardless_of_insertion_order(session):
    # Insert the tied attempts in descending id order; the report must still be
    # ascending, so the ordering cannot depend on the database's row order.
    _add_attempt(session, 9)
    _add_attempt(session, 5)
    _add_attempt(session, 7)
    for attempt_id in (9, 5, 7):
        _add_event(session, attempt_id, "TabHidden")
        _add_event(session, attempt_id, "Idle")
    session.commit()

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.tied_attempt_ids == (5, 7, 9)


def test_repeated_calls_are_deterministic(session):
    _seed(session, {3: ["Idle", "Idle"], 1: ["Idle", "Idle"], 2: ["Idle"]})

    first = load_highest_event_count_report(session, exam_id=1)
    second = load_highest_event_count_report(session, exam_id=1)

    assert first == second
    assert first.tied_attempt_ids == (1, 3)


# ---------------------------------------------------------------------------
# Empty results
# ---------------------------------------------------------------------------


def test_no_attempts_in_scope_returns_empty(session):
    result = load_highest_event_count_report(session, exam_id=1)

    assert result.state == EMPTY_STATE
    assert result.maximum_recorded_event_count is None
    assert result.tied_attempt_count is None
    assert result.tied_attempt_ids == ()


def test_attempts_with_no_events_return_empty(session):
    # Attempts exist but recorded nothing: not every attempt tied at zero.
    _seed(session, {1: [], 2: [], 3: []})

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.state == EMPTY_STATE
    assert result.tied_attempt_ids == ()


def test_attempts_with_no_events_are_not_reported_as_tied_at_zero(session):
    _seed(session, {1: [], 2: []})

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.state == EMPTY_STATE
    assert result.as_payload() == {"state": "empty"}


def test_one_positive_event_produces_an_available_result(session):
    _seed(session, {1: ["TabHidden"], 2: [], 3: []})

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.state == AVAILABLE_STATE
    assert result.maximum_recorded_event_count == 1
    assert result.tied_attempt_count == 1
    assert result.tied_attempt_ids == (1,)


def test_attempts_without_events_do_not_join_a_positive_tie(session):
    # Attempt 2 has no events, so it must not appear as tied at the maximum.
    _seed(session, {1: ["Idle", "Idle"], 2: []})

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.tied_attempt_ids == (1,)


# ---------------------------------------------------------------------------
# Scope isolation
# ---------------------------------------------------------------------------


def test_attempts_from_another_exam_are_excluded(session):
    _add_attempt(session, 1, exam_id=1)
    _add_event(session, 1, "TabHidden")
    _add_attempt(session, 2, exam_id=2)
    for _ in range(5):
        _add_event(session, 2, "TabHidden")
    session.commit()

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.maximum_recorded_event_count == 1
    assert result.tied_attempt_ids == (1,)


def test_events_from_another_exam_cannot_change_this_report(session):
    # The busiest attempt in the database belongs to exam 2; exam 1's report must
    # be unaffected by it.
    _add_attempt(session, 1, exam_id=1)
    _add_event(session, 1, "Idle")
    _add_attempt(session, 2, exam_id=2)
    for _ in range(10):
        _add_event(session, 2, "Idle")
    session.commit()

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.maximum_recorded_event_count == 1
    assert result.tied_attempt_ids == (1,)


def test_an_exam_with_only_other_exam_activity_returns_empty(session):
    _add_attempt(session, 1, exam_id=2)
    _add_event(session, 1, "TabHidden")
    session.commit()

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.state == EMPTY_STATE


def test_a_nonexistent_exam_returns_empty(session):
    result = load_highest_event_count_report(session, exam_id=999_999)

    assert result.state == EMPTY_STATE
    assert result.as_payload() == {"state": "empty"}


# ---------------------------------------------------------------------------
# Invalid persisted event types
# ---------------------------------------------------------------------------


def test_unknown_event_type_raises_instead_of_being_counted(loose_session):
    _add_attempt(loose_session, 1)
    _add_event(loose_session, 1, "TabHidden")
    _add_event(loose_session, 1, "Abandoned")
    loose_session.commit()

    with pytest.raises(UnknownReportedEventTypeError):
        load_highest_event_count_report(loose_session, exam_id=1)


def test_unknown_event_type_is_never_silently_skipped(loose_session):
    # If the bad row were skipped, attempt 1 would report a maximum of one and
    # look like a clean result. It must fail instead.
    _add_attempt(loose_session, 1)
    _add_event(loose_session, 1, "NotARealEvent")
    loose_session.commit()

    with pytest.raises(UnknownReportedEventTypeError):
        load_highest_event_count_report(loose_session, exam_id=1)


def test_the_error_message_carries_no_stored_value(loose_session):
    _add_attempt(loose_session, 1)
    _add_event(loose_session, 1, "SensitiveLeakProbe")
    loose_session.commit()

    with pytest.raises(UnknownReportedEventTypeError) as excinfo:
        load_highest_event_count_report(loose_session, exam_id=1)

    assert "SensitiveLeakProbe" not in str(excinfo.value)
    assert excinfo.value.code == "highest_event_count_unknown_event_type"


def test_an_incorrectly_cased_event_type_is_rejected(loose_session):
    _add_attempt(loose_session, 1)
    _add_event(loose_session, 1, "tabhidden")
    loose_session.commit()

    with pytest.raises(UnknownReportedEventTypeError):
        load_highest_event_count_report(loose_session, exam_id=1)


def test_a_key_error_is_not_reported_as_an_unknown_event_type(session, monkeypatch):
    # ``KeyError`` is a ``LookupError`` subclass, so a broad ``except LookupError``
    # would misreport an unrelated failure as a bad event type. Only the exact
    # enum lookup error may be converted; anything else propagates unchanged.
    def _raise_key_error(*args, **kwargs):
        raise KeyError("unrelated failure")

    monkeypatch.setattr(session, "execute", _raise_key_error)

    with pytest.raises(KeyError):
        load_highest_event_count_report(session, exam_id=1)


def test_an_index_error_is_not_reported_as_an_unknown_event_type(session, monkeypatch):
    def _raise_index_error(*args, **kwargs):
        raise IndexError("unrelated failure")

    monkeypatch.setattr(session, "execute", _raise_index_error)

    with pytest.raises(IndexError):
        load_highest_event_count_report(session, exam_id=1)


def test_a_database_error_is_not_reported_as_an_unknown_event_type(session, monkeypatch):
    from sqlalchemy.exc import OperationalError

    def _raise_db_error(*args, **kwargs):
        raise OperationalError("SELECT 1", {}, Exception("connection lost"))

    monkeypatch.setattr(session, "execute", _raise_db_error)

    with pytest.raises(OperationalError):
        load_highest_event_count_report(session, exam_id=1)


# ---------------------------------------------------------------------------
# Payload and identifier separation
# ---------------------------------------------------------------------------


def test_available_payload_matches_the_issue_43_shape(session):
    _seed(session, {1: ["Idle", "Idle"], 2: ["Idle", "Idle"]})

    payload = load_highest_event_count_report(session, exam_id=1).as_payload()

    assert payload == {
        "state": "available",
        "data": {
            "maximum_recorded_event_count": 2,
            "tied_attempt_count": 2,
        },
    }


def test_payload_contains_exactly_the_two_aggregates(session):
    _seed(session, {1: ["Idle"]})

    payload = load_highest_event_count_report(session, exam_id=1).as_payload()

    assert set(payload) == {"state", "data"}
    assert set(payload["data"]) == {
        "maximum_recorded_event_count",
        "tied_attempt_count",
    }


def test_payload_excludes_attempt_identifiers(session):
    # Attempt ids 41 and 43 must stay in the Backend.
    _seed(session, {41: ["Idle", "Idle"], 43: ["Idle", "Idle"]})

    result = load_highest_event_count_report(session, exam_id=1)
    payload = result.as_payload()

    assert result.tied_attempt_ids == (41, 43)
    rendered = repr(payload)
    assert "41" not in rendered
    assert "43" not in rendered
    assert "attempt_id" not in rendered


def test_payload_carries_no_candidate_or_event_detail(session):
    _seed(session, {1: ["TabHidden", "Idle"]})

    rendered = repr(load_highest_event_count_report(session, exam_id=1).as_payload())

    for forbidden in ("candidate", "TabHidden", "Idle", "occurred_at", "metadata"):
        assert forbidden not in rendered


def test_result_retains_identifiers_for_the_backend(session):
    _seed(session, {7: ["Idle", "Idle"]})

    result = load_highest_event_count_report(session, exam_id=1)

    assert result.tied_attempt_ids == (7,)
    assert result.tied_attempt_count == 1


# ---------------------------------------------------------------------------
# Query shape and data minimization
# ---------------------------------------------------------------------------


def test_query_selects_only_attempt_id_event_type_and_count():
    query = build_highest_event_count_query(1)

    selected = [str(column) for column in query.selected_columns]

    assert selected == [
        "attempt_events.attempt_id",
        "attempt_events.event_type",
        "count(*)",
    ]


def test_query_filters_by_exam_through_the_join():
    rendered = str(build_highest_event_count_query(5))

    assert "JOIN assessment_attempts" in rendered
    assert "assessment_attempts.exam_id = " in rendered
    assert "GROUP BY attempt_events.attempt_id, attempt_events.event_type" in rendered


def test_query_binds_the_requested_exam_id():
    query = build_highest_event_count_query(5)

    assert 5 in query.compile().params.values()


def test_query_never_selects_candidate_or_metadata_columns():
    rendered = str(build_highest_event_count_query(1))

    for forbidden in ("candidate_id", "event_metadata", "occurred_at", "duration"):
        assert forbidden not in rendered


def test_loader_never_loads_attempt_entities(session):
    _seed(session, {1: ["Idle"]})

    row = session.execute(build_highest_event_count_query(1)).first()

    assert not hasattr(row, "__table__")


# ---------------------------------------------------------------------------
# Result invariants
# ---------------------------------------------------------------------------


def test_empty_result_rejects_a_maximum_count():
    with pytest.raises(ValueError):
        HighestEventCountReport(state=EMPTY_STATE, maximum_recorded_event_count=1)


def test_empty_result_rejects_a_tied_count():
    with pytest.raises(ValueError):
        HighestEventCountReport(state=EMPTY_STATE, tied_attempt_count=1)


def test_empty_result_rejects_tied_ids():
    with pytest.raises(ValueError):
        HighestEventCountReport(state=EMPTY_STATE, tied_attempt_ids=(1,))


def test_available_result_requires_a_positive_maximum():
    with pytest.raises(ValueError):
        HighestEventCountReport(
            state=AVAILABLE_STATE,
            maximum_recorded_event_count=0,
            tied_attempt_count=1,
            tied_attempt_ids=(1,),
        )


def test_available_result_requires_a_tied_attempt():
    with pytest.raises(ValueError):
        HighestEventCountReport(
            state=AVAILABLE_STATE,
            maximum_recorded_event_count=3,
            tied_attempt_count=0,
            tied_attempt_ids=(),
        )


def test_available_result_rejects_a_count_mismatch():
    with pytest.raises(ValueError):
        HighestEventCountReport(
            state=AVAILABLE_STATE,
            maximum_recorded_event_count=3,
            tied_attempt_count=2,
            tied_attempt_ids=(1,),
        )


def test_available_result_rejects_duplicate_ids():
    with pytest.raises(ValueError):
        HighestEventCountReport(
            state=AVAILABLE_STATE,
            maximum_recorded_event_count=3,
            tied_attempt_count=2,
            tied_attempt_ids=(1, 1),
        )


def test_available_result_rejects_unordered_ids():
    with pytest.raises(ValueError):
        HighestEventCountReport(
            state=AVAILABLE_STATE,
            maximum_recorded_event_count=3,
            tied_attempt_count=2,
            tied_attempt_ids=(2, 1),
        )


def test_available_result_rejects_a_list_of_ids():
    with pytest.raises(ValueError):
        HighestEventCountReport(
            state=AVAILABLE_STATE,
            maximum_recorded_event_count=3,
            tied_attempt_count=1,
            tied_attempt_ids=[1],
        )


@pytest.mark.parametrize("bad_id", [0, -1, "1", 1.0, True, None])
def test_available_result_rejects_an_invalid_attempt_id(bad_id):
    with pytest.raises(ValueError):
        HighestEventCountReport(
            state=AVAILABLE_STATE,
            maximum_recorded_event_count=3,
            tied_attempt_count=1,
            tied_attempt_ids=(bad_id,),
        )


@pytest.mark.parametrize("bad_count", [True, 1.0, "1", None])
def test_available_result_rejects_a_non_integer_maximum(bad_count):
    with pytest.raises(ValueError):
        HighestEventCountReport(
            state=AVAILABLE_STATE,
            maximum_recorded_event_count=bad_count,
            tied_attempt_count=1,
            tied_attempt_ids=(1,),
        )


def test_result_rejects_an_unknown_state():
    with pytest.raises(ValueError):
        HighestEventCountReport(state="unavailable")


def test_result_is_frozen(session):
    result = load_highest_event_count_report(session, exam_id=1)

    with pytest.raises(Exception):
        result.state = AVAILABLE_STATE


def test_loader_returns_native_integer_counts(session):
    _seed(session, {1: ["Idle", "Idle"]})

    result = load_highest_event_count_report(session, exam_id=1)

    assert isinstance(result.maximum_recorded_event_count, int)
    assert not isinstance(result.maximum_recorded_event_count, bool)
    assert isinstance(result.tied_attempt_count, int)
    assert not isinstance(result.tied_attempt_count, bool)


# ---------------------------------------------------------------------------
# Import hygiene: no Agent, LLM, HTTP, or network dependency
# ---------------------------------------------------------------------------


def test_service_does_not_import_agent_llm_or_http_modules():
    import ast

    source = Path(report.__file__).read_text(encoding="utf-8")
    roots = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])

    for forbidden in ("httpx", "requests", "openai", "anthropic", "aiohttp"):
        assert forbidden not in roots
    assert "agents" not in roots


def test_service_does_not_import_the_classifier_or_agent_contracts():
    import ast

    source = Path(report.__file__).read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)

    assert not any("hr_query_classifier" in name for name in imported)
    assert not any("integrations" in name for name in imported)


def test_public_surface_is_exported():
    for name in (
        "HighestEventCountReport",
        "UnknownReportedEventTypeError",
        "load_highest_event_count_report",
        "build_highest_event_count_query",
        "AVAILABLE_STATE",
        "EMPTY_STATE",
    ):
        assert name in report.__all__


def test_loader_does_not_open_a_network_connection(session, monkeypatch):
    import socket

    def _explode(*args, **kwargs):
        raise AssertionError("the report must not open a network connection")

    monkeypatch.setattr(socket, "socket", _explode)
    monkeypatch.setattr(socket, "create_connection", _explode)

    _seed(session, {1: ["Idle"]})

    assert load_highest_event_count_report(session, exam_id=1).tied_attempt_ids == (1,)


def test_loader_does_not_write_to_the_database(session):
    _seed(session, {1: ["Idle", "Idle"]})

    before = session.execute(text("SELECT COUNT(*) FROM attempt_events")).scalar()
    load_highest_event_count_report(session, exam_id=1)
    after = session.execute(text("SELECT COUNT(*) FROM attempt_events")).scalar()

    assert before == after == 2
    assert not session.new
    assert not session.dirty
    assert not session.deleted
