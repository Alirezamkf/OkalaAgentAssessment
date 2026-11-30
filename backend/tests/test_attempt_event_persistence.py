"""Persistence tests for the real AttemptEvent ORM mapping (Issue #18).

The production table uses PostgreSQL JSONB with a ``'{}'::jsonb`` server
default, which SQLite cannot parse. These tests create a SQLite-compatible
physical table that mirrors the real model's columns, check constraint, and
event-type allow-list, then exercise the actual ``AttemptEvent`` ORM mapping
through a SQLAlchemy Session. PostgreSQL-native enum behavior is verified
separately in ``test_attempt_event_postgres.py``; SQLite does not prove native
enum semantics.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session

from app.models.attempt_event import AttemptEvent, AttemptEventType

APPROVED_VALUES = [member.value for member in AttemptEventType]

# Mirrors attempt_events columns and constraints, with a SQLite-compatible
# JSON column and an event-type CHECK standing in for the native PG enum.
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


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(DDL)
    with Session(engine) as db:
        yield db
    engine.dispose()


def test_null_duration_is_accepted(session):
    event = AttemptEvent(attempt_id=1, event_type=AttemptEventType.TAB_HIDDEN, duration_seconds=None)
    session.add(event)
    session.commit()
    session.refresh(event)
    assert event.duration_seconds is None


def test_zero_duration_is_accepted_and_remains_zero(session):
    event = AttemptEvent(attempt_id=1, event_type=AttemptEventType.IDLE, duration_seconds=0)
    session.add(event)
    session.commit()
    session.refresh(event)
    assert event.duration_seconds == 0


def test_positive_duration_is_persisted_exactly(session):
    event = AttemptEvent(attempt_id=1, event_type=AttemptEventType.RECORDING_GAP, duration_seconds=15)
    session.add(event)
    session.commit()
    session.refresh(event)
    assert event.duration_seconds == 15


def test_recording_gap_duration_is_stored_in_typed_column(session):
    event = AttemptEvent(
        attempt_id=1,
        event_type=AttemptEventType.RECORDING_GAP,
        duration_seconds=42,
        event_metadata={"reason": "network"},
    )
    session.add(event)
    session.commit()
    session.refresh(event)
    assert event.event_type is AttemptEventType.RECORDING_GAP
    assert event.duration_seconds == 42
    assert event.event_metadata == {"reason": "network"}


def test_negative_duration_is_rejected_by_database_constraint(session):
    session.add(AttemptEvent(attempt_id=1, event_type=AttemptEventType.RECORDING_GAP, duration_seconds=-1))
    with pytest.raises(IntegrityError):
        session.commit()


def test_events_for_one_attempt_are_retrieved_chronologically(session):
    base = datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc)
    # Insert out of order to prove explicit ordering, not insertion order.
    events = [
        AttemptEvent(attempt_id=1, event_type=AttemptEventType.NETWORK_RESTORED, occurred_at=base + timedelta(minutes=3)),
        AttemptEvent(attempt_id=1, event_type=AttemptEventType.TAB_HIDDEN, occurred_at=base + timedelta(minutes=1)),
        AttemptEvent(attempt_id=2, event_type=AttemptEventType.TAB_VISIBLE, occurred_at=base),
        AttemptEvent(attempt_id=1, event_type=AttemptEventType.RECORDING_GAP, occurred_at=base + timedelta(minutes=2), duration_seconds=5),
    ]
    session.add_all(events)
    session.commit()

    ordered = (
        session.query(AttemptEvent)
        .filter(AttemptEvent.attempt_id == 1)
        .order_by(AttemptEvent.occurred_at)
        .all()
    )
    assert [event.event_type for event in ordered] == [
        AttemptEventType.TAB_HIDDEN,
        AttemptEventType.RECORDING_GAP,
        AttemptEventType.NETWORK_RESTORED,
    ]


def test_arbitrary_event_string_is_rejected_by_enum_mapping(session):
    # validate_strings=True makes SQLAlchemy reject unknown strings before the
    # DB call. This does NOT prove PostgreSQL native enum behavior; the PG test
    # module inserts an arbitrary value through raw SQL to exercise the type.
    session.add(AttemptEvent(attempt_id=1, event_type="BogusEvent"))
    with pytest.raises(StatementError, match="not among the defined enum values"):
        session.commit()


def test_tab_visible_persists_distinctly_from_tab_hidden_and_reentered(session):
    session.add_all([
        AttemptEvent(attempt_id=1, event_type=AttemptEventType.TAB_HIDDEN),
        AttemptEvent(attempt_id=1, event_type=AttemptEventType.TAB_VISIBLE),
        AttemptEvent(attempt_id=1, event_type=AttemptEventType.REENTERED),
    ])
    session.commit()
    values = {row.event_type for row in session.query(AttemptEvent).all()}
    assert values == {
        AttemptEventType.TAB_HIDDEN,
        AttemptEventType.TAB_VISIBLE,
        AttemptEventType.REENTERED,
    }
