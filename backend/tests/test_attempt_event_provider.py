"""Focused tests for the Issue #35 attempt event data provider.

Unit tests exercise the pure row mapping with aware datetimes, so they are
driver-independent. Database tests run against in-memory SQLite with a physical
table that mirrors ``attempt_events`` columns, the non-negative duration check,
and the twelve-value event-type allow-list, following the convention already
used by ``test_attempt_event_persistence``.

SQLite cannot prove PostgreSQL ``TIMESTAMPTZ`` or native-enum behavior; those
are covered separately in ``test_attempt_event_provider_postgres``.
"""

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path

import pytest
from pydantic import BaseModel, StrictInt, StrictStr
from sqlalchemy import create_engine, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.integrations.agents.contracts import (
    AttemptEventRecord,
    AttemptEventSummaryRequest,
    AttemptEventType as WireAttemptEventType,
)
from app.models.attempt_event import AttemptEvent, AttemptEventType
from app.services.attempt_event_provider import (
    InvalidAttemptEventDurationError,
    UnknownAttemptEventTypeError,
    build_attempt_event_query,
    load_attempt_event_summary_request,
    map_attempt_event_row,
)

APPROVED_VALUES = [member.value for member in AttemptEventType]
BASE = datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc)

# Mirrors attempt_events columns and constraints, with a SQLite-compatible
# event-type CHECK standing in for the PostgreSQL native enum.
DDL = """
CREATE TABLE attempt_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id INTEGER NOT NULL,
    event_type VARCHAR(24) NOT NULL,
    occurred_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
    duration_seconds INTEGER,
    event_metadata TEXT NOT NULL DEFAULT '{}',
    CONSTRAINT ck_attempt_events_duration_seconds_non_negative
        CHECK (duration_seconds IS NULL OR duration_seconds >= 0),
    CONSTRAINT ck_attempt_events_event_type_allowed
        CHECK (event_type IN (%(values)s))
)
""" % {"values": ", ".join("'{}'".format(value) for value in APPROVED_VALUES)}

# The three approved facts, and nothing else, may appear in the Agent payload.
APPROVED_RECORD_FIELDS = {"event_type", "occurred_at", "duration_seconds"}


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(DDL)
    with Session(engine) as db:
        yield db
    engine.dispose()


def _add(db: Session, attempt_id: int, event_type, occurred_at, duration_seconds=None, metadata=None):
    db.add(
        AttemptEvent(
            attempt_id=attempt_id,
            event_type=event_type,
            occurred_at=occurred_at,
            duration_seconds=duration_seconds,
            event_metadata=metadata or {},
        )
    )


def _collect_keys(value) -> set[str]:
    """Recursively collect every key present in a JSON-serializable payload."""

    keys: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            keys.add(key)
            keys |= _collect_keys(item)
    elif isinstance(value, list):
        for item in value:
            keys |= _collect_keys(item)
    return keys


# ---------------------------------------------------------------------------
# Pure mapping: duration preservation
# ---------------------------------------------------------------------------


def test_positive_duration_is_preserved_exactly():
    record = map_attempt_event_row(
        event_type=AttemptEventType.RECORDING_GAP,
        occurred_at=BASE,
        duration_seconds=42,
    )
    assert record.duration_seconds == 42
    assert record.event_type is WireAttemptEventType.RECORDING_GAP


def test_zero_duration_is_preserved_as_zero_not_missing():
    record = map_attempt_event_row(
        event_type=AttemptEventType.IDLE,
        occurred_at=BASE,
        duration_seconds=0,
    )
    assert record.duration_seconds == 0
    assert record.duration_seconds is not None


def test_null_duration_stays_unavailable_and_is_not_zero():
    record = map_attempt_event_row(
        event_type=AttemptEventType.TAB_HIDDEN,
        occurred_at=BASE,
        duration_seconds=None,
    )
    assert record.duration_seconds is None


def test_recording_gap_uses_the_typed_column_and_ignores_metadata():
    # The provider never receives event_metadata at all: the query projects it
    # away. This pins that a gap duration comes from the typed column only.
    record = map_attempt_event_row(
        event_type=AttemptEventType.RECORDING_GAP,
        occurred_at=BASE,
        duration_seconds=15,
    )
    assert record.duration_seconds == 15
    assert set(record.model_dump(mode="json")) == APPROVED_RECORD_FIELDS


def test_negative_duration_is_rejected_and_never_clamped():
    with pytest.raises(InvalidAttemptEventDurationError):
        map_attempt_event_row(
            event_type=AttemptEventType.RECORDING_GAP,
            occurred_at=BASE,
            duration_seconds=-1,
        )


def test_non_integer_duration_is_rejected():
    with pytest.raises(InvalidAttemptEventDurationError):
        map_attempt_event_row(
            event_type=AttemptEventType.IDLE,
            occurred_at=BASE,
            duration_seconds=1.5,
        )


def test_boolean_duration_is_rejected():
    with pytest.raises(InvalidAttemptEventDurationError):
        map_attempt_event_row(
            event_type=AttemptEventType.IDLE,
            occurred_at=BASE,
            duration_seconds=True,
        )


# ---------------------------------------------------------------------------
# Pure mapping: event types
# ---------------------------------------------------------------------------


def test_tab_hidden_tab_visible_and_reentered_stay_distinct():
    hidden = map_attempt_event_row(
        event_type=AttemptEventType.TAB_HIDDEN, occurred_at=BASE, duration_seconds=None
    )
    visible = map_attempt_event_row(
        event_type=AttemptEventType.TAB_VISIBLE, occurred_at=BASE, duration_seconds=None
    )
    reentered = map_attempt_event_row(
        event_type=AttemptEventType.REENTERED, occurred_at=BASE, duration_seconds=None
    )
    assert hidden.event_type is WireAttemptEventType.TAB_HIDDEN
    assert visible.event_type is WireAttemptEventType.TAB_VISIBLE
    assert reentered.event_type is WireAttemptEventType.REENTERED
    assert len({hidden.event_type, visible.event_type, reentered.event_type}) == 3


@pytest.mark.parametrize("event_type", APPROVED_VALUES)
def test_every_approved_event_type_maps(event_type):
    record = map_attempt_event_row(
        event_type=event_type, occurred_at=BASE, duration_seconds=None
    )
    assert record.event_type.value == event_type


def test_unknown_event_type_is_rejected_not_forwarded():
    with pytest.raises(UnknownAttemptEventTypeError):
        map_attempt_event_row(
            event_type="BogusEvent", occurred_at=BASE, duration_seconds=None
        )


def test_incorrectly_cased_event_type_is_rejected():
    with pytest.raises(UnknownAttemptEventTypeError):
        map_attempt_event_row(
            event_type="tabhidden", occurred_at=BASE, duration_seconds=None
        )


def test_provider_errors_do_not_carry_the_offending_value():
    try:
        map_attempt_event_row(
            event_type="LeakedCandidateName", occurred_at=BASE, duration_seconds=None
        )
    except UnknownAttemptEventTypeError as exc:
        assert "LeakedCandidateName" not in str(exc)
        assert exc.code == "attempt_event_unknown_type"
    else:  # pragma: no cover - guard
        raise AssertionError("unknown event type was accepted")


# ---------------------------------------------------------------------------
# Pure mapping: timestamps
# ---------------------------------------------------------------------------


def test_timestamp_text_is_serialized_with_an_explicit_offset():
    record = map_attempt_event_row(
        event_type=AttemptEventType.IDLE, occurred_at=BASE, duration_seconds=None
    )
    assert record.occurred_at == "2026-11-30T10:00:00+00:00"


def test_naive_timestamp_is_interpreted_as_utc():
    naive = datetime(2026, 11, 30, 10, 0, 0)
    record = map_attempt_event_row(
        event_type=AttemptEventType.IDLE, occurred_at=naive, duration_seconds=None
    )
    assert record.occurred_at == "2026-11-30T10:00:00+00:00"


def test_non_utc_offset_is_normalized_without_changing_the_instant():
    tehran = timezone(timedelta(hours=3, minutes=30))
    aware = datetime(2026, 11, 30, 13, 30, 0, tzinfo=tehran)
    record = map_attempt_event_row(
        event_type=AttemptEventType.IDLE, occurred_at=aware, duration_seconds=None
    )
    assert record.occurred_at == "2026-11-30T10:00:00+00:00"
    assert datetime.fromisoformat(record.occurred_at) == aware


def test_microsecond_precision_is_preserved():
    precise = BASE + timedelta(microseconds=123456)
    record = map_attempt_event_row(
        event_type=AttemptEventType.IDLE, occurred_at=precise, duration_seconds=None
    )
    assert record.occurred_at == "2026-11-30T10:00:00.123456+00:00"


# ---------------------------------------------------------------------------
# Query shape: projection, filtering, ordering
# ---------------------------------------------------------------------------


def test_query_projects_only_the_three_approved_columns():
    sql = str(build_attempt_event_query(7).compile(dialect=postgresql.dialect()))
    assert (
        "SELECT attempt_events.event_type, attempt_events.occurred_at, "
        "attempt_events.duration_seconds"
    ) in sql
    assert "event_metadata" not in sql
    assert "JOIN" not in sql.upper()


def test_query_filters_by_the_requested_attempt_only():
    sql = str(build_attempt_event_query(7).compile(dialect=postgresql.dialect()))
    assert "WHERE attempt_events.attempt_id = " in sql


def test_query_orders_by_occurred_at_then_id():
    sql = str(build_attempt_event_query(7).compile(dialect=postgresql.dialect()))
    assert "ORDER BY attempt_events.occurred_at ASC, attempt_events.id ASC" in sql


# ---------------------------------------------------------------------------
# Database retrieval
# ---------------------------------------------------------------------------


def test_retrieves_only_the_requested_attempt(session):
    _add(session, 1, AttemptEventType.TAB_HIDDEN, BASE)
    _add(session, 2, AttemptEventType.TAB_VISIBLE, BASE + timedelta(minutes=1))
    session.commit()

    request = load_attempt_event_summary_request(session, 1)

    assert [event.event_type for event in request.events] == [
        WireAttemptEventType.TAB_HIDDEN
    ]


def test_interleaved_attempts_do_not_leak_across(session):
    _add(session, 1, AttemptEventType.TAB_HIDDEN, BASE)
    _add(session, 2, AttemptEventType.COPY_ATTEMPT, BASE + timedelta(seconds=1))
    _add(session, 1, AttemptEventType.TAB_VISIBLE, BASE + timedelta(seconds=2))
    _add(session, 2, AttemptEventType.PASTE_ATTEMPT, BASE + timedelta(seconds=3))
    _add(session, 1, AttemptEventType.REENTERED, BASE + timedelta(seconds=4))
    session.commit()

    first = load_attempt_event_summary_request(session, 1)
    second = load_attempt_event_summary_request(session, 2)

    assert [event.event_type for event in first.events] == [
        WireAttemptEventType.TAB_HIDDEN,
        WireAttemptEventType.TAB_VISIBLE,
        WireAttemptEventType.REENTERED,
    ]
    assert [event.event_type for event in second.events] == [
        WireAttemptEventType.COPY_ATTEMPT,
        WireAttemptEventType.PASTE_ATTEMPT,
    ]


def test_events_are_returned_chronologically_not_in_insertion_order(session):
    _add(session, 1, AttemptEventType.NETWORK_RESTORED, BASE + timedelta(minutes=3))
    _add(session, 1, AttemptEventType.TAB_HIDDEN, BASE + timedelta(minutes=1))
    _add(session, 1, AttemptEventType.RECORDING_GAP, BASE + timedelta(minutes=2), 5)
    session.commit()

    request = load_attempt_event_summary_request(session, 1)

    assert [event.event_type for event in request.events] == [
        WireAttemptEventType.TAB_HIDDEN,
        WireAttemptEventType.RECORDING_GAP,
        WireAttemptEventType.NETWORK_RESTORED,
    ]
    assert [event.duration_seconds for event in request.events] == [None, 5, None]


def test_equal_timestamps_are_ordered_deterministically_by_id(session):
    # Same instant for every row: only the id tie-break can order these.
    for event_type in (
        AttemptEventType.TAB_HIDDEN,
        AttemptEventType.COPY_ATTEMPT,
        AttemptEventType.TAB_VISIBLE,
    ):
        _add(session, 1, event_type, BASE)
    session.commit()

    first = load_attempt_event_summary_request(session, 1)
    second = load_attempt_event_summary_request(session, 1)

    expected = [
        WireAttemptEventType.TAB_HIDDEN,
        WireAttemptEventType.COPY_ATTEMPT,
        WireAttemptEventType.TAB_VISIBLE,
    ]
    assert [event.event_type for event in first.events] == expected
    assert first == second


def test_equal_timestamps_produce_a_contract_valid_ascending_payload(session):
    # The wire contract rejects a non-ascending list, so the tie-break must not
    # disturb ascending order.
    _add(session, 1, AttemptEventType.IDLE, BASE)
    _add(session, 1, AttemptEventType.TAB_VISIBLE, BASE)
    session.commit()

    request = load_attempt_event_summary_request(session, 1)

    AttemptEventSummaryRequest.model_validate(request.model_dump(mode="json"))


def test_durations_round_trip_through_the_database(session):
    _add(session, 1, AttemptEventType.RECORDING_GAP, BASE, 15)
    _add(session, 1, AttemptEventType.IDLE, BASE + timedelta(seconds=1), 0)
    _add(session, 1, AttemptEventType.TAB_HIDDEN, BASE + timedelta(seconds=2), None)
    session.commit()

    request = load_attempt_event_summary_request(session, 1)

    assert [event.duration_seconds for event in request.events] == [15, 0, None]


def test_timestamps_survive_the_database_round_trip(session):
    _add(session, 1, AttemptEventType.IDLE, BASE)
    session.commit()

    request = load_attempt_event_summary_request(session, 1)

    assert request.events[0].occurred_at == "2026-11-30T10:00:00+00:00"


def test_attempt_with_no_events_returns_an_explicit_empty_list(session):
    request = load_attempt_event_summary_request(session, 1)

    assert request.events == []
    assert request.model_dump(mode="json") == {"events": []}


def test_unknown_attempt_returns_the_same_empty_outcome(session):
    # Existence and authorization belong to the API layer, not this provider.
    _add(session, 1, AttemptEventType.IDLE, BASE)
    session.commit()

    request = load_attempt_event_summary_request(session, 999)

    assert request.events == []


def test_empty_request_is_valid_for_the_wire_contract(session):
    request = load_attempt_event_summary_request(session, 1)

    AttemptEventSummaryRequest.model_validate(request.model_dump(mode="json"))


def test_persisted_negative_duration_is_rejected_not_clamped(session):
    # The table's check constraint normally prevents this. Disable it to prove
    # the provider is the last line of defense for corrupt data.
    session.execute(text("PRAGMA ignore_check_constraints = ON"))
    session.execute(
        text(
            "INSERT INTO attempt_events (attempt_id, event_type, occurred_at, duration_seconds) "
            "VALUES (1, 'RecordingGap', '2026-11-30 10:00:00.000000', -5)"
        )
    )
    session.commit()

    with pytest.raises(InvalidAttemptEventDurationError):
        load_attempt_event_summary_request(session, 1)


def test_persisted_unknown_event_type_is_rejected(session):
    session.execute(text("PRAGMA ignore_check_constraints = ON"))
    session.execute(
        text(
            "INSERT INTO attempt_events (attempt_id, event_type, occurred_at) "
            "VALUES (1, 'BogusEvent', '2026-11-30 10:00:00.000000')"
        )
    )
    session.commit()

    with pytest.raises(UnknownAttemptEventTypeError):
        load_attempt_event_summary_request(session, 1)


def test_provider_does_not_modify_the_session(session):
    _add(session, 1, AttemptEventType.IDLE, BASE)
    session.commit()

    load_attempt_event_summary_request(session, 1)

    assert len(session.new) == 0
    assert len(session.dirty) == 0
    assert len(session.deleted) == 0


# ---------------------------------------------------------------------------
# Exception narrowing around the query
# ---------------------------------------------------------------------------


class _RaisingResult:
    """Stand-in for a SQLAlchemy Result whose row processing fails."""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    def all(self):
        raise self._error


class _RaisingSession:
    """Stand-in Session that fails while the provider reads result rows."""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    def execute(self, _query):
        return _RaisingResult(self._error)


def test_exact_enum_lookup_error_becomes_the_typed_provider_error():
    # SQLAlchemy's enum result processor raises the built-in LookupError itself.
    session = _RaisingSession(
        LookupError("'BogusEvent' is not among the defined enum values.")
    )

    with pytest.raises(UnknownAttemptEventTypeError) as excinfo:
        load_attempt_event_summary_request(session, 1)

    assert excinfo.value.code == "attempt_event_unknown_type"
    assert "BogusEvent" not in str(excinfo.value)


def test_key_error_propagates_unchanged():
    session = _RaisingSession(KeyError("unrelated lookup failure"))

    with pytest.raises(KeyError):
        load_attempt_event_summary_request(session, 1)


def test_index_error_propagates_unchanged():
    session = _RaisingSession(IndexError("unrelated row index failure"))

    with pytest.raises(IndexError):
        load_attempt_event_summary_request(session, 1)


def test_lookup_error_subclass_propagates_unchanged():
    class CustomLookup(LookupError):
        pass

    session = _RaisingSession(CustomLookup("not the enum lookup error"))

    with pytest.raises(CustomLookup):
        load_attempt_event_summary_request(session, 1)


def test_database_error_propagates_unchanged():
    session = _RaisingSession(
        OperationalError("SELECT 1", {}, Exception("connection refused"))
    )

    with pytest.raises(OperationalError):
        load_attempt_event_summary_request(session, 1)


# ---------------------------------------------------------------------------
# Agent payload boundary
# ---------------------------------------------------------------------------


def test_payload_contains_only_the_approved_event_facts(session):
    _add(
        session,
        1,
        AttemptEventType.RECORDING_GAP,
        BASE,
        15,
        metadata={"recording_path": "/secret/gap.webm", "reason": "network"},
    )
    _add(session, 1, AttemptEventType.TAB_HIDDEN, BASE + timedelta(seconds=1), None)
    session.commit()

    payload = load_attempt_event_summary_request(session, 1).model_dump(mode="json")

    assert set(payload) == {"events"}
    for record in payload["events"]:
        assert set(record) == APPROVED_RECORD_FIELDS
    assert _collect_keys(payload) == APPROVED_RECORD_FIELDS | {"events"}


def test_payload_excludes_identifiers_metadata_and_recording_references(session):
    _add(
        session,
        1,
        AttemptEventType.RECORDING_GAP,
        BASE,
        15,
        metadata={"recording_path": "/secret/gap.webm"},
    )
    session.commit()

    serialized = json.dumps(
        load_attempt_event_summary_request(session, 1).model_dump(mode="json")
    )

    for prohibited in (
        "attempt_id",
        "candidate",
        "email",
        "phone",
        "question",
        "answer_key",
        "event_metadata",
        "recording_path",
        "/secret/gap.webm",
        "id",
    ):
        assert prohibited not in serialized


def test_payload_is_json_serializable_and_contract_valid(session):
    _add(session, 1, AttemptEventType.TAB_HIDDEN, BASE, None)
    _add(session, 1, AttemptEventType.TAB_VISIBLE, BASE + timedelta(seconds=4), 0)
    session.commit()

    payload = load_attempt_event_summary_request(session, 1).model_dump(mode="json")

    json.dumps(payload)
    validated = AttemptEventSummaryRequest.model_validate(payload)
    assert validated.events[0].event_type is WireAttemptEventType.TAB_HIDDEN
    assert validated.events[1].event_type is WireAttemptEventType.TAB_VISIBLE


# ---------------------------------------------------------------------------
# Contract parity with Issue #32
# ---------------------------------------------------------------------------


def _load_issue_32_schema_module():
    """Load the Agent Service Issue #32 schema module by path.

    The Backend must not import across the service boundary, so the module is
    loaded from its file location instead.
    """

    agent_service_root = Path(__file__).resolve().parents[2] / "agents" / "agent_service"
    spec = importlib.util.spec_from_file_location(
        "issue32_attempt_event_summary",
        agent_service_root / "app" / "schemas" / "attempt_event_summary.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _annotation_shape(annotation, metadata=()):
    """Reduce a pydantic field annotation to a comparable semantic shape.

    Pydantic normalizes ``StrictStr``/``StrictInt`` to ``str``/``int`` plus a
    ``Strict`` metadata marker, so strictness is folded into the shape rather
    than compared by the alias name. ``Optional`` wrappers are expanded, and the
    two independently declared enum/model classes are compared by name and
    values instead of object identity.
    """

    import typing

    # Inside a Union, pydantic keeps the alias as ``Annotated[int, Strict(...)]``
    # instead of splitting it into annotation plus field metadata.
    if hasattr(annotation, "__metadata__"):
        return _annotation_shape(
            annotation.__origin__, tuple(annotation.__metadata__) + tuple(metadata)
        )

    strict = any(type(entry).__name__ == "Strict" for entry in metadata)
    origin = typing.get_origin(annotation)
    if origin is typing.Union:
        members = [_annotation_shape(arg) for arg in typing.get_args(annotation)]
        # Order-independent: ``StrictInt | None`` and ``None | StrictInt`` match.
        return frozenset(members)
    if origin is list:
        (inner,) = typing.get_args(annotation)
        return ("list", _annotation_shape(inner))
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return (
            "enum",
            annotation.__name__,
            tuple(member.value for member in annotation),
        )
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return ("model", annotation.__name__)
    return ("strict", annotation) if strict else annotation


def _field_contract(model) -> dict:
    """Describe each field's semantic type and required/optional status."""

    return {
        name: {
            "shape": _annotation_shape(field.annotation, field.metadata),
            "required": field.is_required(),
            "default": field.default,
        }
        for name, field in model.model_fields.items()
    }


def test_backend_contract_matches_the_issue_32_input_schema():
    """Pin the Backend mirror against the Agent Service Issue #32 contract.

    ``contracts.py`` mirrors ``AttemptEventSummaryInput`` because the Backend
    cannot import across the service boundary. This compares field names,
    semantic field types, required/optional status, and the strict-config
    behavior, so the mirror cannot drift silently.
    """

    module = _load_issue_32_schema_module()

    # Request/input wrappers.
    assert set(module.AttemptEventSummaryInput.model_fields) == set(
        AttemptEventSummaryRequest.model_fields
    )
    assert _field_contract(module.AttemptEventSummaryInput) == _field_contract(
        AttemptEventSummaryRequest
    )

    # The event record itself.
    assert set(module.AttemptEventRecord.model_fields) == set(
        AttemptEventRecord.model_fields
    )
    assert _field_contract(module.AttemptEventRecord) == _field_contract(
        AttemptEventRecord
    )

    # Semantic types, stated explicitly so a failure is readable.
    agent_record = module.AttemptEventRecord.model_fields
    backend_record = AttemptEventRecord.model_fields
    for name in ("event_type", "occurred_at", "duration_seconds"):
        assert _annotation_shape(
            agent_record[name].annotation, agent_record[name].metadata
        ) == _annotation_shape(backend_record[name].annotation, backend_record[name].metadata)

    assert _annotation_shape(
        backend_record["occurred_at"].annotation, backend_record["occurred_at"].metadata
    ) == ("strict", str)
    assert _annotation_shape(
        backend_record["duration_seconds"].annotation,
        backend_record["duration_seconds"].metadata,
    ) == frozenset({("strict", int), type(None)})
    assert _annotation_shape(
        backend_record["event_type"].annotation, backend_record["event_type"].metadata
    )[0] == "enum"


def test_contract_enum_values_and_casing_match_exactly():
    module = _load_issue_32_schema_module()

    agent_values = {member.name: member.value for member in module.AttemptEventType}
    backend_values = {member.name: member.value for member in WireAttemptEventType}

    assert agent_values == backend_values
    assert len(backend_values) == 12
    # Casing is significant: the wire contract is case-sensitive.
    assert "TabHidden" in backend_values.values()
    assert "TabVisible" in backend_values.values()
    assert "tabhidden" not in backend_values.values()


def test_both_contracts_reject_extra_fields():
    module = _load_issue_32_schema_module()

    assert module.AttemptEventRecord.model_config.get("extra") == "forbid"
    assert module.AttemptEventSummaryInput.model_config.get("extra") == "forbid"
    assert AttemptEventRecord.model_config.get("extra") == "forbid"
    assert AttemptEventSummaryRequest.model_config.get("extra") == "forbid"

    # Behavior, not just configuration: an extra field must be rejected.
    with pytest.raises(ValueError):
        AttemptEventRecord(
            event_type=WireAttemptEventType.IDLE,
            occurred_at="2026-11-30T10:00:00+00:00",
            duration_seconds=None,
            unexpected="nope",
        )
    with pytest.raises(ValueError):
        AttemptEventSummaryRequest(events=[], unexpected="nope")
