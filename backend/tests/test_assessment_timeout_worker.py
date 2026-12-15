"""Focused tests for the Issue #139 scheduled assessment timeout worker.

Scope
-----
These tests cover the scheduler only: configuration, the #141-before-#138 order,
batch-size propagation, repeated cycles, transient-failure recovery, advisory
lock acquisition/contention/release, duplicate-processing protection, shutdown,
correlation binding, and privacy-safe logs.

They do **not** re-test timeout eligibility, the recording budget, scoring, or
any state transition. Issue #137, #138, and #141 own those and their own suites
cover them.

PostgreSQL concurrency
----------------------
The advisory-lock tests here use a fake lock object, and the cycle tests use
in-memory SQLite. That proves the worker's *use* of the lock (non-blocking
attempt, held across both service calls, released in ``finally`` on success and
on failure, contention skips the cycle) but it is **not** PostgreSQL concurrency
verification. Real multi-instance behaviour is covered by the opt-in disposable
PostgreSQL test at the end of this module, which skips unless
``ASSESSMENT_TIMEOUT_TEST_POSTGRES_URL`` points at a throwaway database.
"""

from __future__ import annotations

import logging
import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.correlation import bind_correlation_id, get_current_correlation_id
from app.services import assessment_timeout_batch as batch_service
from app.services import expired_recording_interruption as interruption_service
from app.worker import assessment_timeout_worker as worker_module
from app.worker.advisory_lock import (
    ASSESSMENT_TIMEOUT_LOCK_NAME,
    PostgresSessionAdvisoryLock,
    advisory_lock_key,
)
from app.worker.assessment_timeout_config import (
    BATCH_SIZE_ENV,
    POLL_INTERVAL_ENV,
    WORKER_ENABLED_ENV,
    AssessmentTimeoutWorkerConfig,
    load_assessment_timeout_worker_config,
)
from app.worker.assessment_timeout_worker import (
    AssessmentTimeoutWorker,
    CycleOutcome,
)
from app.worker.config import InvalidWorkerConfiguration

PG_URL_ENV = "ASSESSMENT_TIMEOUT_TEST_POSTGRES_URL"
TEST_DB_MARKERS = ("test", "tmp", "temp", "disposable")

CYCLE_ID = "cycle-correlation-id-001"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeLock:
    """A stand-in for the PostgreSQL advisory lock.

    It records the order of acquire/release against a shared event log so a test
    can prove the lock is held across both service calls and released afterwards.
    """

    def __init__(self, *, acquired: bool = True, release_result: bool = True) -> None:
        self._acquired = acquired
        self._release_result = release_result
        self.acquire_calls = 0
        self.release_calls = 0
        self.release_error: Exception | None = None

    def try_acquire(self, db: Session) -> bool:
        self.acquire_calls += 1
        return self._acquired

    def release(self, db: Session) -> bool:
        self.release_calls += 1
        if self.release_error is not None:
            raise self.release_error
        return self._release_result


def make_config(**overrides) -> AssessmentTimeoutWorkerConfig:
    values = {
        "enabled": True,
        "poll_interval_seconds": 1.0,
        "batch_size": 7,
    }
    values.update(overrides)
    return AssessmentTimeoutWorkerConfig(**values)


def make_engine():
    """An in-memory SQLite engine, so the worker's sessions are real sessions."""

    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    return engine


def make_worker(engine, *, config=None, lock=None):
    return AssessmentTimeoutWorker(
        config=config or make_config(),
        session_factory=lambda: Session(engine),
        lock=lock if lock is not None else FakeLock(),
        sleep=lambda _seconds: None,
        correlation_id_factory=lambda: CYCLE_ID,
    )


def _worker_records(caplog):
    """Only this module's own records."""

    return [
        record
        for record in caplog.records
        if record.name == worker_module.__name__
    ]


# ---------------------------------------------------------------------------
# 1. Configuration
# ---------------------------------------------------------------------------


def test_configuration_defaults_are_enabled_with_operational_interval():
    """Enabled by default, 60s interval, and Issue #138's bounded batch."""

    config = load_assessment_timeout_worker_config({})

    assert config.enabled is True
    assert config.poll_interval_seconds == 60.0
    assert config.batch_size == 25


def test_configuration_reads_overrides():
    config = load_assessment_timeout_worker_config(
        {
            WORKER_ENABLED_ENV: "true",
            POLL_INTERVAL_ENV: "15",
            BATCH_SIZE_ENV: "50",
        }
    )

    assert config.enabled is True
    assert config.poll_interval_seconds == 15.0
    assert config.batch_size == 50


@pytest.mark.parametrize("value", ["0", "-1", "not-a-number", "1.5"])
def test_an_invalid_batch_size_is_rejected(value):
    with pytest.raises(InvalidWorkerConfiguration):
        load_assessment_timeout_worker_config({BATCH_SIZE_ENV: value})


@pytest.mark.parametrize("value", ["0", "-5", "abc", "nan", "inf"])
def test_an_invalid_poll_interval_is_rejected(value):
    with pytest.raises(InvalidWorkerConfiguration):
        load_assessment_timeout_worker_config({POLL_INTERVAL_ENV: value})


def test_an_invalid_enable_flag_is_rejected():
    with pytest.raises(InvalidWorkerConfiguration):
        load_assessment_timeout_worker_config({WORKER_ENABLED_ENV: "maybe"})


def test_the_worker_does_not_reuse_the_retention_enable_flag():
    """Its default is independent from the separate retention worker flag."""

    config = load_assessment_timeout_worker_config(
        {"RETENTION_WORKER_ENABLED": "true", "RETENTION_WORKER_BATCH_SIZE": "3"}
    )

    assert config.enabled is True
    assert config.batch_size == 25


# ---------------------------------------------------------------------------
# 2. Disabled worker
# ---------------------------------------------------------------------------


def test_a_disabled_worker_runs_no_cycle(monkeypatch):
    called = []
    monkeypatch.setattr(
        worker_module,
        "process_expired_recording_interruptions",
        lambda *a, **k: called.append("interruptions"),
    )
    monkeypatch.setattr(
        worker_module,
        "process_expired_attempt_timeouts",
        lambda *a, **k: called.append("timeouts"),
    )

    worker = make_worker(make_engine(), config=make_config(enabled=False))
    outcome = worker.poll_once()

    assert outcome.skipped is True
    assert called == []


def test_a_disabled_worker_does_not_take_the_lock():
    lock = FakeLock()
    worker = make_worker(make_engine(), config=make_config(enabled=False), lock=lock)

    worker.poll_once()

    assert lock.acquire_calls == 0


# ---------------------------------------------------------------------------
# 3. Execution order and batch-size propagation
# ---------------------------------------------------------------------------


class RecordingServices:
    """Record the order and arguments of the two service calls."""

    def __init__(self, *, interruptions=None, timeouts=None) -> None:
        self.calls: list[str] = []
        self.batch_sizes: list[int] = []
        self._interruptions = interruptions
        self._timeouts = timeouts

    def interruptions(self, db, *, batch_size):
        self.calls.append("interruptions")
        self.batch_sizes.append(batch_size)
        if self._interruptions is not None:
            raise self._interruptions
        return interruption_service.ExpiredInterruptionBatchResult(
            results=(), failed_attempt_ids=()
        )

    def timeouts(self, db, *, batch_size):
        self.calls.append("timeouts")
        self.batch_sizes.append(batch_size)
        if self._timeouts is not None:
            raise self._timeouts
        return batch_service.ExpiredAttemptBatchResult(
            results=(), failed_attempt_ids=()
        )


def _install(monkeypatch, services):
    monkeypatch.setattr(
        worker_module,
        "process_expired_recording_interruptions",
        services.interruptions,
    )
    monkeypatch.setattr(
        worker_module,
        "process_expired_attempt_timeouts",
        services.timeouts,
    )


def test_interruptions_run_before_timeouts(monkeypatch):
    """The required order: #141 first, then #138."""

    services = RecordingServices()
    _install(monkeypatch, services)

    worker = make_worker(make_engine())
    worker.poll_once()

    assert services.calls == ["interruptions", "timeouts"]


def test_the_configured_batch_size_reaches_both_services(monkeypatch):
    services = RecordingServices()
    _install(monkeypatch, services)

    worker = make_worker(make_engine(), config=make_config(batch_size=13))
    worker.poll_once()

    assert services.batch_sizes == [13, 13]


def test_a_timeout_failure_does_not_reorder_the_services(monkeypatch):
    """A #138 failure happens after #141 has already run, never before it."""

    services = RecordingServices(timeouts=RuntimeError("boom"))
    _install(monkeypatch, services)

    worker = make_worker(make_engine())
    worker.poll_once()

    assert services.calls == ["interruptions", "timeouts"]


# ---------------------------------------------------------------------------
# 4. Repeated cycles and transient failure recovery
# ---------------------------------------------------------------------------


def test_repeated_cycles_each_run_both_services(monkeypatch):
    services = RecordingServices()
    _install(monkeypatch, services)

    worker = make_worker(make_engine())
    worker.poll_once()
    worker.poll_once()
    worker.poll_once()

    assert services.calls == ["interruptions", "timeouts"] * 3


def test_a_transient_failure_does_not_stop_later_cycles(monkeypatch):
    """One failing cycle is contained; the next cycle runs normally."""

    state = {"fail": True}
    services = RecordingServices()
    _install(monkeypatch, services)

    original = services.interruptions

    def flaky(db, *, batch_size):
        if state["fail"]:
            state["fail"] = False
            raise RuntimeError("transient")
        return original(db, batch_size=batch_size)

    monkeypatch.setattr(
        worker_module, "process_expired_recording_interruptions", flaky
    )

    worker = make_worker(make_engine())
    first = worker.poll_once()
    second = worker.poll_once()

    assert first.skipped is True
    assert second.skipped is False
    # The failed cycle never reached #138; the healthy cycle ran both.
    assert services.calls == ["interruptions", "timeouts"]


def test_a_cycle_failure_is_logged_by_type_only(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    secret = "token=issue139-secret answer=option-2"
    services = RecordingServices(interruptions=RuntimeError(secret))
    _install(monkeypatch, services)

    worker = make_worker(make_engine())
    worker.poll_once()

    records = _worker_records(caplog)
    types = " ".join(str(getattr(record, "error_type", "")) for record in records)
    text = " ".join(record.getMessage() for record in records)
    assert "RuntimeError" in types
    assert "issue139-secret" not in text
    assert "option-2" not in text
    assert "issue139-secret" not in types


def test_the_run_loop_keeps_going_after_a_failed_cycle(monkeypatch):
    """``run`` must survive a failing cycle and stop only on shutdown."""

    cycles = []

    def failing_poll_once():
        cycles.append(1)
        raise RuntimeError("boom")

    worker = make_worker(make_engine())
    monkeypatch.setattr(worker, "poll_once", failing_poll_once)

    def stop_after_two(_seconds):
        if len(cycles) >= 2:
            worker.request_shutdown()

    worker._sleep = stop_after_two
    worker.run()

    assert len(cycles) == 2


# ---------------------------------------------------------------------------
# 5. Advisory lock
# ---------------------------------------------------------------------------


def test_the_lock_is_acquired_and_released_around_the_cycle(monkeypatch):
    services = RecordingServices()
    _install(monkeypatch, services)
    lock = FakeLock()

    worker = make_worker(make_engine(), lock=lock)
    outcome = worker.poll_once()

    assert outcome.skipped is False
    assert lock.acquire_calls == 1
    assert lock.release_calls == 1


def test_the_lock_is_held_across_both_service_calls(monkeypatch):
    """Release must happen after #138, not between the two services."""

    held = {"value": False}
    order: list[str] = []

    class OrderLock(FakeLock):
        def try_acquire(self, db):
            held["value"] = True
            order.append("acquire")
            return True

        def release(self, db):
            order.append("release")
            held["value"] = False
            return True

    services = RecordingServices()

    def interruptions(db, *, batch_size):
        assert held["value"] is True, "lock must be held during #141"
        order.append("interruptions")
        return services.interruptions(db, batch_size=batch_size)

    def timeouts(db, *, batch_size):
        assert held["value"] is True, "lock must be held during #138"
        order.append("timeouts")
        return services.timeouts(db, batch_size=batch_size)

    monkeypatch.setattr(
        worker_module, "process_expired_recording_interruptions", interruptions
    )
    monkeypatch.setattr(
        worker_module, "process_expired_attempt_timeouts", timeouts
    )

    worker = make_worker(make_engine(), lock=OrderLock())
    worker.poll_once()

    assert order == ["acquire", "interruptions", "timeouts", "release"]


def test_contention_skips_the_cycle_without_running_services(monkeypatch):
    services = RecordingServices()
    _install(monkeypatch, services)
    lock = FakeLock(acquired=False)

    worker = make_worker(make_engine(), lock=lock)
    outcome = worker.poll_once()

    assert outcome.skipped is True
    assert services.calls == []
    # A lock that was never taken is never released.
    assert lock.release_calls == 0


def test_the_lock_is_released_when_a_service_raises(monkeypatch):
    services = RecordingServices(timeouts=RuntimeError("boom"))
    _install(monkeypatch, services)
    lock = FakeLock()

    worker = make_worker(make_engine(), lock=lock)
    worker.poll_once()

    assert lock.acquire_calls == 1
    assert lock.release_calls == 1


def _worker_with_tracking_lock_session(
    monkeypatch,
    *,
    lock,
    services,
    raise_from_detach_listener=False,
    on_lock_connection=None,
):
    """Record SQLAlchemy lifecycle events and retain physical DBAPI handles."""

    _install(monkeypatch, services)
    sessions = []
    connection_events = []
    dbapi_handles = []
    connection_lookups = []
    sqlalchemy_connections = []

    class TrackingSession(Session):
        def connection(self, *args, **kwargs):
            connection_lookups.append(self)
            if getattr(self, "reject_connection_lookup", False):
                raise RuntimeError("connection lookup unavailable")
            connection = super().connection(*args, **kwargs)
            if self is sessions[0]:
                sqlalchemy_connections.append(connection)
                if on_lock_connection is not None and len(sqlalchemy_connections) == 1:
                    on_lock_connection(connection)
            return connection

    def factory():
        engine = make_engine()
        from sqlalchemy import event

        event.listen(
            engine,
            "connect",
            lambda dbapi_connection, _record: dbapi_handles.append(
                dbapi_connection
            ),
        )
        def on_detach(dbapi_connection, _record):
            connection_events.append(("detach", dbapi_connection))
            if raise_from_detach_listener:
                raise RuntimeError("detach event failure")

        event.listen(engine, "detach", on_detach)
        event.listen(
            engine,
            "close_detached",
            lambda dbapi_connection: connection_events.append(
                ("close", dbapi_connection)
            ),
        )
        session = TrackingSession(bind=engine)
        sessions.append(session)
        return session

    worker = AssessmentTimeoutWorker(
        config=make_config(),
        session_factory=factory,
        lock=lock,
        sleep=lambda _seconds: None,
        correlation_id_factory=lambda: CYCLE_ID,
    )
    return (
        worker,
        sessions,
        connection_events,
        dbapi_handles,
        connection_lookups,
        sqlalchemy_connections,
    )


def _assert_sqlite_dbapi_connection_closed(dbapi_connection):
    """Check actual DBAPI usability, not just SQLAlchemy close events."""

    import sqlite3

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        dbapi_connection.execute("SELECT 1")


def _worker_with_unrecoverable_lock_cleanup(
    monkeypatch,
    services,
    *,
    lock=None,
    on_lock_session=None,
    detachment_state_failure_at=None,
):
    """Use fakes whose every connection disposal strategy fails."""

    _install(monkeypatch, services)

    class FailingDBAPIConnection:
        def close(self):
            raise OSError("private dbapi close detail")

    class FailingPoolProxy:
        def __init__(self):
            self._detachment_state_reads = 0
            self.driver_connection = FailingDBAPIConnection()

        @property
        def is_detached(self):
            self._detachment_state_reads += 1
            if self._detachment_state_reads == detachment_state_failure_at:
                raise LookupError("private detachment state detail")
            return False

        def detach(self):
            raise RuntimeError("private proxy detach detail")

    class FailingConnection:
        def __init__(self):
            self.connection = FailingPoolProxy()

        def detach(self):
            raise RuntimeError("private connection detach detail")

        def invalidate(self):
            raise RuntimeError("private invalidate detail")

        def close(self):
            raise RuntimeError("private connection close detail")

    class FailingSession:
        def __init__(self):
            self._connection = FailingConnection()
            self.close_calls = 0

        def connection(self):
            return self._connection

        def close(self):
            self.close_calls += 1
            raise RuntimeError("private session close detail")

        def invalidate(self):
            raise RuntimeError("private session invalidate detail")

    sessions_created = 0

    def session_factory():
        nonlocal sessions_created
        sessions_created += 1
        if sessions_created == 1:
            session = FailingSession()
            if on_lock_session is not None:
                on_lock_session(session)
            return session
        return Session(make_engine())

    if lock is None:
        lock = FakeLock()
        lock.release_error = RuntimeError("private advisory release detail")
    worker = AssessmentTimeoutWorker(
        config=make_config(),
        session_factory=session_factory,
        lock=lock,
        sleep=lambda _seconds: None,
        correlation_id_factory=lambda: CYCLE_ID,
    )
    return worker


def test_catastrophic_lock_cleanup_raises_fatal_and_logs_only_safe_types(
    monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    worker = _worker_with_unrecoverable_lock_cleanup(
        monkeypatch, RecordingServices()
    )

    with pytest.raises(worker_module.FatalLockCleanupError) as exc_info:
        worker.poll_once()

    assert exc_info.value.cleanup_error_type == "RuntimeError"
    assert exc_info.value.original_service_error_type is None
    fatal_records = [
        record
        for record in _worker_records(caplog)
        if record.getMessage() == "assessment_timeout_fatal_lock_cleanup"
    ]
    assert len(fatal_records) == 1
    assert fatal_records[0].correlation_id == CYCLE_ID
    assert fatal_records[0].cleanup_error_type == "RuntimeError"
    assert not hasattr(fatal_records[0], "original_service_error_type")
    log_data = " ".join(repr(record.__dict__) for record in _worker_records(caplog))
    for private_detail in (
        "private dbapi close detail",
        "private proxy detach detail",
        "private connection detach detail",
        "private invalidate detail",
        "private connection close detail",
        "private session close detail",
        "private session invalidate detail",
        "private advisory release detail",
    ):
        assert private_detail not in log_data


def test_fatal_lock_cleanup_preserves_original_service_error_type(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    services = RecordingServices(interruptions=ValueError("private service detail"))
    worker = _worker_with_unrecoverable_lock_cleanup(monkeypatch, services)

    with pytest.raises(worker_module.FatalLockCleanupError) as exc_info:
        worker.poll_once()

    assert exc_info.value.original_service_error_type == "ValueError"
    fatal_records = [
        record
        for record in _worker_records(caplog)
        if record.getMessage() == "assessment_timeout_fatal_lock_cleanup"
    ]
    assert len(fatal_records) == 1
    assert fatal_records[0].correlation_id == CYCLE_ID
    assert fatal_records[0].cleanup_error_type == "RuntimeError"
    assert fatal_records[0].original_service_error_type == "ValueError"
    log_data = " ".join(repr(record.__dict__) for record in _worker_records(caplog))
    assert "private service detail" not in log_data
    assert "private connection close detail" not in log_data


def test_fatal_acquire_cleanup_preserves_acquire_error_type(monkeypatch):
    class AcquireFailureLock(FakeLock):
        def try_acquire(self, db):
            self.acquire_calls += 1
            raise LookupError("private acquire detail")

    worker = _worker_with_unrecoverable_lock_cleanup(
        monkeypatch, RecordingServices(), lock=AcquireFailureLock()
    )

    with pytest.raises(worker_module.FatalLockCleanupError) as exc_info:
        worker.poll_once()

    assert exc_info.value.original_service_error_type == "LookupError"


def test_fatal_discard_skips_ordinary_lock_session_close(monkeypatch):
    lock_sessions = []
    worker = _worker_with_unrecoverable_lock_cleanup(
        monkeypatch,
        RecordingServices(),
        on_lock_session=lock_sessions.append,
    )

    with pytest.raises(worker_module.FatalLockCleanupError):
        worker.poll_once()

    assert len(lock_sessions) == 1
    assert lock_sessions[0].close_calls == 0


@pytest.mark.parametrize("failing_read", [1, 2], ids=["first-read", "later-read"])
def test_detachment_state_inspection_failure_is_fatal_and_stops_worker(
    monkeypatch, failing_read
):
    lock_sessions = []
    services = RecordingServices()
    worker = _worker_with_unrecoverable_lock_cleanup(
        monkeypatch,
        services,
        on_lock_session=lock_sessions.append,
        detachment_state_failure_at=failing_read,
    )
    sleeps = []
    worker._sleep = lambda seconds: sleeps.append(seconds)

    with pytest.raises(worker_module.FatalLockCleanupError) as exc_info:
        worker.run()

    # The earlier detach failure remains the first cleanup error, even when
    # inspection of detachment state itself also fails.
    assert exc_info.value.cleanup_error_type == "RuntimeError"
    assert len(lock_sessions) == 1
    assert lock_sessions[0].close_calls == 0
    assert services.calls == ["interruptions", "timeouts"]
    assert sleeps == []


def test_run_does_not_start_another_poll_after_fatal_cleanup(monkeypatch):
    worker = make_worker(make_engine())
    calls = []

    def fatal_poll():
        calls.append("poll")
        raise worker_module.FatalLockCleanupError(cleanup_error_type="OSError")

    def unexpected_sleep(_seconds):
        calls.append("sleep")

    monkeypatch.setattr(worker, "poll_once", fatal_poll)
    worker._sleep = unexpected_sleep

    with pytest.raises(worker_module.FatalLockCleanupError):
        worker.run()

    assert calls == ["poll"]


def test_main_returns_nonzero_after_fatal_worker_exit(monkeypatch):
    class FatalWorker:
        def __init__(self, *, config):
            pass

        def run(self):
            raise worker_module.FatalLockCleanupError(cleanup_error_type="OSError")

    monkeypatch.setattr(
        worker_module,
        "load_assessment_timeout_worker_config",
        lambda _environ: make_config(enabled=True),
    )
    monkeypatch.setattr(worker_module, "_install_signal_handlers", lambda _worker: None)
    monkeypatch.setattr(worker_module, "AssessmentTimeoutWorker", FatalWorker)

    assert worker_module.main({}) == 3


def test_detached_connection_close_failure_is_recoverable_if_dbapi_closes(
    monkeypatch,
):
    from sqlalchemy.engine import Connection

    lock = FakeLock()
    lock.release_error = RuntimeError("release error")
    services = RecordingServices()
    worker, _, _, dbapi_handles, _, connections = _worker_with_tracking_lock_session(
        monkeypatch, lock=lock, services=services
    )
    original_close = Connection.close

    def fail_wrapper_close(connection):
        if connection is connections[0]:
            raise RuntimeError("wrapper close error")
        return original_close(connection)

    monkeypatch.setattr(Connection, "close", fail_wrapper_close)

    outcome = worker.poll_once()

    assert outcome.skipped is False
    _assert_sqlite_dbapi_connection_closed(dbapi_handles[0])


def test_detached_connection_close_and_dbapi_close_failures_are_fatal(
    monkeypatch,
):
    from sqlalchemy.engine import Connection

    lock = FakeLock()
    lock.release_error = RuntimeError("private release detail")
    services = RecordingServices()
    worker, _, _, _, _, connections = _worker_with_tracking_lock_session(
        monkeypatch, lock=lock, services=services
    )
    original_close = Connection.close

    def fail_lock_connection_close(connection):
        if connection is connections[0]:
            raise OSError("private SQLAlchemy close detail")
        return original_close(connection)

    monkeypatch.setattr(Connection, "close", fail_lock_connection_close)
    monkeypatch.setattr(
        worker,
        "_close_lock_dbapi_connection",
        lambda _dbapi, _correlation_id: (False, "RuntimeError"),
    )

    with pytest.raises(worker_module.FatalLockCleanupError) as exc_info:
        worker.run()

    assert exc_info.value.cleanup_error_type == "OSError"
    assert services.calls == ["interruptions", "timeouts"]


def test_invalidation_without_confirmed_dbapi_close_is_fatal(monkeypatch):
    from sqlalchemy.engine import Connection

    lock = FakeLock()
    lock.release_error = RuntimeError("private release detail")
    services = RecordingServices()
    connections = []
    invalidation_calls = []

    def install_failure_behavior(lock_connection):
        connections.append(lock_connection)
        proxy_type = type(lock_connection.connection)
        original_close = Connection.close
        original_detach = Connection.detach
        original_proxy_detach = proxy_type.detach

        def fail_lock_connection_close(connection):
            if connection is lock_connection:
                raise OSError("private SQLAlchemy close detail")
            return original_close(connection)

        def fail_detach_before_detaching(connection):
            if connection is lock_connection:
                raise OSError("private detach detail")
            return original_detach(connection)

        def fail_proxy_detach_before_detaching(proxy):
            if proxy is lock_connection.connection:
                raise OSError("private proxy detach detail")
            return original_proxy_detach(proxy)

        def invalidate_without_closing(connection, *_args, **_kwargs):
            if connection is lock_connection:
                invalidation_calls.append(connection)
                return None
            return None

        monkeypatch.setattr(Connection, "close", fail_lock_connection_close)
        monkeypatch.setattr(Connection, "detach", fail_detach_before_detaching)
        monkeypatch.setattr(proxy_type, "detach", fail_proxy_detach_before_detaching)
        monkeypatch.setattr(Connection, "invalidate", invalidate_without_closing)

    worker, _, _, _, _, tracked_connections = _worker_with_tracking_lock_session(
        monkeypatch,
        lock=lock,
        services=services,
        on_lock_connection=install_failure_behavior,
    )
    dbapi_close_attempts = []

    def fail_dbapi_close(dbapi_connection, _correlation_id):
        dbapi_close_attempts.append(dbapi_connection)
        return False, "RuntimeError"

    monkeypatch.setattr(worker, "_close_lock_dbapi_connection", fail_dbapi_close)

    with pytest.raises(worker_module.FatalLockCleanupError) as exc_info:
        worker.poll_once()

    assert exc_info.value.cleanup_error_type == "OSError"
    assert services.calls == ["interruptions", "timeouts"]
    assert len(connections) == 1
    assert tracked_connections[0] is connections[0]
    assert len(dbapi_close_attempts) == 1
    assert dbapi_close_attempts[0] is connections[0].connection.driver_connection
    assert invalidation_calls
    assert all(connection is connections[0] for connection in invalidation_calls)


def test_release_failure_discards_lock_connection_and_preserves_success(
    monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    lock = FakeLock()
    lock.release_error = RuntimeError("sensitive release details")
    services = RecordingServices()
    worker, _, connection_events, dbapi_handles, _, _ = (
        _worker_with_tracking_lock_session(monkeypatch, lock=lock, services=services)
    )

    outcome = worker.poll_once()

    assert outcome.skipped is False
    assert services.calls == ["interruptions", "timeouts"]
    assert [name for name, _ in connection_events] == ["detach", "close"]
    _assert_sqlite_dbapi_connection_closed(dbapi_handles[0])
    records = _worker_records(caplog)
    release_errors = [
        record
        for record in records
        if record.getMessage() == "assessment_timeout_lock_release_failed"
    ]
    assert len(release_errors) == 1
    assert release_errors[0].error_type == "RuntimeError"
    assert release_errors[0].correlation_id == CYCLE_ID
    assert "sensitive release details" not in " ".join(
        record.getMessage() for record in records
    )


def test_a_release_failure_does_not_mask_the_cycle_error(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    services = RecordingServices(timeouts=ValueError("sensitive service details"))
    lock = FakeLock()
    lock.release_error = RuntimeError("sensitive release details")

    worker, _, connection_events, dbapi_handles, _, _ = (
        _worker_with_tracking_lock_session(monkeypatch, lock=lock, services=services)
    )
    outcome = worker.poll_once()

    assert outcome.skipped is True
    assert services.calls == ["interruptions", "timeouts"]
    assert [name for name, _ in connection_events] == ["detach", "close"]
    _assert_sqlite_dbapi_connection_closed(dbapi_handles[0])
    records = _worker_records(caplog)
    release_errors = [
        record
        for record in records
        if record.getMessage() == "assessment_timeout_lock_release_failed"
    ]
    cycle_errors = [
        record
        for record in records
        if record.getMessage() == "assessment_timeout_cycle_error"
    ]
    assert len(release_errors) == 1
    assert release_errors[0].correlation_id == CYCLE_ID
    assert len(cycle_errors) == 1
    assert cycle_errors[0].error_type == "ValueError"
    assert cycle_errors[0].correlation_id == CYCLE_ID
    messages = " ".join(record.getMessage() for record in records)
    assert "sensitive service details" not in messages
    assert "sensitive release details" not in messages


def test_release_failure_cleanup_uses_connection_captured_before_release(
    monkeypatch,
):
    services = RecordingServices()

    class LookupFailingReleaseLock(FakeLock):
        def release(self, db):
            self.release_calls += 1
            db.reject_connection_lookup = True
            raise RuntimeError("release failed")

    lock = LookupFailingReleaseLock()
    worker, sessions, connection_events, dbapi_handles, lookups, _ = (
        _worker_with_tracking_lock_session(monkeypatch, lock=lock, services=services)
    )

    outcome = worker.poll_once()

    assert outcome.skipped is False
    assert services.calls == ["interruptions", "timeouts"]
    assert lookups.count(sessions[0]) == 1
    assert [name for name, _ in connection_events] == ["detach", "close"]
    _assert_sqlite_dbapi_connection_closed(dbapi_handles[0])


def test_detach_failure_before_detachment_retries_proxy_and_closes_dbapi(
    monkeypatch, caplog
):
    from sqlalchemy.engine import Connection

    caplog.set_level(logging.DEBUG)
    lock = FakeLock()
    lock.release_error = RuntimeError("release failure")
    worker, _, events, dbapi_handles, _, connections = (
        _worker_with_tracking_lock_session(
            monkeypatch, lock=lock, services=RecordingServices()
        )
    )
    original_detach = Connection.detach

    def fail_before_detach(connection):
        if connection is connections[0]:
            raise RuntimeError("detach before state change")
        return original_detach(connection)

    monkeypatch.setattr(Connection, "detach", fail_before_detach)

    outcome = worker.poll_once()

    assert outcome.skipped is False
    assert [name for name, _ in events] == ["detach", "close"]
    _assert_sqlite_dbapi_connection_closed(dbapi_handles[0])
    assert "assessment_timeout_lock_connection_detach_failed" in " ".join(
        record.getMessage() for record in _worker_records(caplog)
    )


def test_detach_listener_failure_after_detachment_still_closes_dbapi(
    monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    lock = FakeLock()
    lock.release_error = RuntimeError("release failure")
    worker, _, events, dbapi_handles, _, _ = _worker_with_tracking_lock_session(
        monkeypatch,
        lock=lock,
        services=RecordingServices(),
        raise_from_detach_listener=True,
    )

    outcome = worker.poll_once()

    assert outcome.skipped is False
    assert [name for name, _ in events] == ["detach", "close"]
    _assert_sqlite_dbapi_connection_closed(dbapi_handles[0])
    assert "assessment_timeout_lock_connection_detach_failed" in " ".join(
        record.getMessage() for record in _worker_records(caplog)
    )


def test_close_failure_after_detachment_still_closes_dbapi(monkeypatch, caplog):
    from sqlalchemy.engine import Connection

    caplog.set_level(logging.DEBUG)
    lock = FakeLock()
    lock.release_error = RuntimeError("release failure")
    worker, _, events, dbapi_handles, _, connections = _worker_with_tracking_lock_session(
        monkeypatch, lock=lock, services=RecordingServices()
    )
    original_close = Connection.close

    def fail_close(connection):
        if connection is connections[0]:
            raise RuntimeError("close before driver close")
        return original_close(connection)

    monkeypatch.setattr(Connection, "close", fail_close)

    outcome = worker.poll_once()

    assert outcome.skipped is False
    assert [name for name, _ in events] == ["detach"]
    _assert_sqlite_dbapi_connection_closed(dbapi_handles[0])
    assert "assessment_timeout_lock_connection_close_failed" in " ".join(
        record.getMessage() for record in _worker_records(caplog)
    )


def test_release_failure_with_session_invalidation_failure_preserves_service_error(
    monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    services = RecordingServices(timeouts=ValueError("service failure"))
    lock = FakeLock()
    lock.release_error = RuntimeError("release failure")
    _install(monkeypatch, services)
    sessions = []
    connection_events = []

    class CleanupFailingSession(Session):
        def close(self):
            if self is sessions[0]:
                raise OSError("close failure")
            super().close()

        def invalidate(self):
            if self is sessions[0]:
                raise RuntimeError("invalidate failure")
            super().invalidate()

    def factory():
        engine = make_engine()
        from sqlalchemy import event

        event.listen(
            engine,
            "detach",
            lambda dbapi_connection, _record: connection_events.append(
                ("detach", dbapi_connection)
            ),
        )
        event.listen(
            engine,
            "close_detached",
            lambda dbapi_connection: connection_events.append(
                ("close", dbapi_connection)
            ),
        )
        session = CleanupFailingSession(bind=engine)
        sessions.append(session)
        return session

    worker = AssessmentTimeoutWorker(
        config=make_config(),
        session_factory=factory,
        lock=lock,
        sleep=lambda _seconds: None,
        correlation_id_factory=lambda: CYCLE_ID,
    )

    outcome = worker.poll_once()

    assert outcome.skipped is True
    assert services.calls == ["interruptions", "timeouts"]
    # Detach plus close physically discarded the lock connection before the
    # later Session.close()/invalidate() failures.
    assert [name for name, _ in connection_events] == ["detach", "close"]
    records = _worker_records(caplog)
    cycle_errors = [
        record
        for record in records
        if record.getMessage() == "assessment_timeout_cycle_error"
    ]
    assert len(cycle_errors) == 1
    assert cycle_errors[0].error_type == "ValueError"
    assert cycle_errors[0].correlation_id == CYCLE_ID
    assert "release failure" not in " ".join(
        record.getMessage() for record in records
    )
    assert "close failure" not in " ".join(
        record.getMessage() for record in records
    )
    assert "invalidate failure" not in " ".join(
        record.getMessage() for record in records
    )


def test_the_lock_session_is_closed_after_the_cycle(monkeypatch):
    """The dedicated lock session must not leak."""

    services = RecordingServices()
    _install(monkeypatch, services)

    closed = []

    class RecordingSession(Session):
        def close(self):
            closed.append(self)
            super().close()

    sessions = []

    def factory():
        session = RecordingSession(bind=make_engine())
        sessions.append(session)
        return session

    worker = AssessmentTimeoutWorker(
        config=make_config(),
        session_factory=factory,
        lock=FakeLock(),
        sleep=lambda _seconds: None,
        correlation_id_factory=lambda: CYCLE_ID,
    )
    worker.poll_once()

    # One lock session plus one session per service call, all closed.
    assert len(sessions) == 3
    assert len(closed) == 3
    assert all(not session.in_transaction() for session in sessions)


def _worker_with_failing_lock_session_close(monkeypatch, *, lock, services):
    """Fail close only for the dedicated lock session; record invalidation."""

    _install(monkeypatch, services)
    sessions = []
    invalidated = []

    class FailingCloseSession(Session):
        def close(self):
            if self is sessions[0]:
                raise RuntimeError("sensitive close failure details")
            super().close()

        def invalidate(self):
            invalidated.append(self)
            super().invalidate()

    def factory():
        session = FailingCloseSession(bind=make_engine())
        sessions.append(session)
        return session

    worker = AssessmentTimeoutWorker(
        config=make_config(),
        session_factory=factory,
        lock=lock,
        sleep=lambda _seconds: None,
        correlation_id_factory=lambda: CYCLE_ID,
    )
    return worker, sessions, invalidated


def test_lock_session_close_failure_after_success_preserves_cycle_result(
    monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    worker, sessions, invalidated = _worker_with_failing_lock_session_close(
        monkeypatch, lock=FakeLock(), services=RecordingServices()
    )

    outcome = worker.poll_once()

    assert outcome.skipped is False
    assert invalidated == [sessions[0]]
    records = _worker_records(caplog)
    cleanup = [
        record
        for record in records
        if record.getMessage() == "assessment_timeout_lock_session_close_failed"
    ]
    assert len(cleanup) == 1
    assert cleanup[0].error_type == "RuntimeError"
    assert cleanup[0].correlation_id == CYCLE_ID
    assert "sensitive close failure details" not in " ".join(
        record.getMessage() for record in records
    )


def test_lock_session_close_failure_after_service_error_preserves_cycle_handling(
    monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    services = RecordingServices(interruptions=ValueError("service failure"))
    worker, sessions, invalidated = _worker_with_failing_lock_session_close(
        monkeypatch, lock=FakeLock(), services=services
    )

    outcome = worker.poll_once()

    assert outcome.skipped is True
    assert services.calls == ["interruptions"]
    assert invalidated == [sessions[0]]
    records = _worker_records(caplog)
    cycle_errors = [
        record
        for record in records
        if record.getMessage() == "assessment_timeout_cycle_error"
    ]
    assert len(cycle_errors) == 1
    assert cycle_errors[0].error_type == "ValueError"
    assert cycle_errors[0].correlation_id == CYCLE_ID
    assert "service failure" not in " ".join(
        record.getMessage() for record in records
    )


def test_lock_session_close_failure_after_contention_invalidates_without_work(
    monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    lock = FakeLock(acquired=False)
    services = RecordingServices()
    worker, sessions, invalidated = _worker_with_failing_lock_session_close(
        monkeypatch, lock=lock, services=services
    )

    outcome = worker.poll_once()

    assert outcome.skipped is True
    assert lock.release_calls == 0
    assert services.calls == []
    assert invalidated == [sessions[0]]
    cleanup = [
        record
        for record in _worker_records(caplog)
        if record.getMessage() == "assessment_timeout_lock_session_close_failed"
    ]
    assert len(cleanup) == 1
    assert cleanup[0].error_type == "RuntimeError"
    assert cleanup[0].correlation_id == CYCLE_ID


def test_the_advisory_lock_key_is_stable_and_signed_64_bit():
    key = advisory_lock_key(ASSESSMENT_TIMEOUT_LOCK_NAME)

    assert key == advisory_lock_key(ASSESSMENT_TIMEOUT_LOCK_NAME)
    assert -(2**63) <= key < 2**63


def test_the_advisory_lock_uses_a_non_blocking_session_level_call():
    """The SQL must be ``pg_try_advisory_lock``, never the blocking variant."""

    import inspect

    source = inspect.getsource(PostgresSessionAdvisoryLock)

    assert "pg_try_advisory_lock" in source
    assert "pg_advisory_unlock" in source
    assert "pg_advisory_xact_lock" not in source


# ---------------------------------------------------------------------------
# 6. Shutdown
# ---------------------------------------------------------------------------


def test_a_shutdown_requested_before_a_cycle_runs_nothing(monkeypatch):
    services = RecordingServices()
    _install(monkeypatch, services)
    lock = FakeLock()

    worker = make_worker(make_engine(), lock=lock)
    worker.request_shutdown()
    outcome = worker.poll_once()

    assert outcome.skipped is True
    assert services.calls == []
    assert lock.acquire_calls == 0


def test_a_shutdown_between_the_services_stops_before_timeouts(monkeypatch):
    """A drain stops after #141 rather than starting #138."""

    services = RecordingServices()
    worker_holder = {}

    def interruptions(db, *, batch_size):
        result = services.interruptions(db, batch_size=batch_size)
        worker_holder["worker"].request_shutdown()
        return result

    _install(monkeypatch, services)
    monkeypatch.setattr(
        worker_module, "process_expired_recording_interruptions", interruptions
    )

    worker = make_worker(make_engine())
    worker_holder["worker"] = worker
    outcome = worker.poll_once()

    assert services.calls == ["interruptions"]
    assert outcome.skipped is True


def test_the_run_loop_stops_when_shutdown_is_requested(monkeypatch):
    services = RecordingServices()
    _install(monkeypatch, services)

    worker = make_worker(make_engine())
    calls = {"n": 0}

    def stop_after_first(_seconds):
        calls["n"] += 1
        worker.request_shutdown()

    worker._sleep = stop_after_first
    worker.run()

    assert calls["n"] == 1
    assert worker.shutting_down is True


# ---------------------------------------------------------------------------
# 7. Correlation id
# ---------------------------------------------------------------------------


def test_one_correlation_id_is_bound_for_the_cycle_and_reset_after(monkeypatch):
    services = RecordingServices()
    _install(monkeypatch, services)

    seen: list[str | None] = []

    def interruptions(db, *, batch_size):
        seen.append(get_current_correlation_id())
        return services.interruptions(db, batch_size=batch_size)

    def timeouts(db, *, batch_size):
        seen.append(get_current_correlation_id())
        return services.timeouts(db, batch_size=batch_size)

    monkeypatch.setattr(
        worker_module, "process_expired_recording_interruptions", interruptions
    )
    monkeypatch.setattr(worker_module, "process_expired_attempt_timeouts", timeouts)

    worker = make_worker(make_engine())
    worker.poll_once()

    # Both services saw the same bound id, and it is gone afterwards.
    assert seen == [CYCLE_ID, CYCLE_ID]
    assert get_current_correlation_id() is None


def test_the_correlation_id_is_reset_after_a_failed_cycle(monkeypatch):
    services = RecordingServices(interruptions=RuntimeError("boom"))
    _install(monkeypatch, services)

    worker = make_worker(make_engine())
    worker.poll_once()

    assert get_current_correlation_id() is None


def test_every_worker_log_record_carries_the_correlation_id(monkeypatch, caplog):
    """The id is explicit in ``extra``, not assumed from the ContextVar."""

    caplog.set_level(logging.DEBUG)
    services = RecordingServices()
    _install(monkeypatch, services)

    worker = make_worker(make_engine())
    worker.poll_once()

    records = _worker_records(caplog)
    assert records, "the cycle must log something"
    for record in records:
        assert getattr(record, "correlation_id", None) == CYCLE_ID


def test_a_skipped_cycle_logs_the_correlation_id(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    services = RecordingServices()
    _install(monkeypatch, services)

    worker = make_worker(make_engine(), lock=FakeLock(acquired=False))
    worker.poll_once()

    records = _worker_records(caplog)
    skipped = [r for r in records if r.getMessage() == "assessment_timeout_cycle_skipped"]
    assert skipped
    assert skipped[0].correlation_id == CYCLE_ID


def test_bind_correlation_id_resets_nested_bindings():
    assert get_current_correlation_id() is None

    with bind_correlation_id("outer"):
        assert get_current_correlation_id() == "outer"
        with bind_correlation_id("inner"):
            assert get_current_correlation_id() == "inner"
        assert get_current_correlation_id() == "outer"

    assert get_current_correlation_id() is None


def test_bind_correlation_id_resets_after_an_exception():
    with pytest.raises(RuntimeError):
        with bind_correlation_id("exploding"):
            raise RuntimeError("boom")

    assert get_current_correlation_id() is None


# ---------------------------------------------------------------------------
# 8. Cycle outcome counts and privacy
# ---------------------------------------------------------------------------


def test_the_cycle_reports_counts_from_both_services(monkeypatch):
    class FakeInterruptionResult:
        transitioned = True

    class FakeTimeoutResult:
        transitioned = True

    interruptions = interruption_service.ExpiredInterruptionBatchResult(
        results=(FakeInterruptionResult(),), failed_attempt_ids=(9,)
    )
    timeouts = batch_service.ExpiredAttemptBatchResult(
        results=(FakeTimeoutResult(),), failed_attempt_ids=(11, 12)
    )

    monkeypatch.setattr(
        worker_module,
        "process_expired_recording_interruptions",
        lambda db, *, batch_size: interruptions,
    )
    monkeypatch.setattr(
        worker_module,
        "process_expired_attempt_timeouts",
        lambda db, *, batch_size: timeouts,
    )

    worker = make_worker(make_engine())
    outcome = worker.poll_once()

    assert outcome.interrupted_count == 1
    assert outcome.timed_out_count == 1
    assert outcome.failed_count == 3


def test_a_skipped_cycle_reports_zero_counts():
    outcome = CycleOutcome(skipped=True)

    assert outcome.interrupted_count == 0
    assert outcome.timed_out_count == 0
    assert outcome.failed_count == 0


def test_the_cycle_logs_contain_no_restricted_payload(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    services = RecordingServices()
    _install(monkeypatch, services)

    worker = make_worker(make_engine())
    worker.poll_once()

    text = " ".join(record.getMessage() for record in _worker_records(caplog))
    for forbidden in ("token", "answer", "question", "option", "score", "webcam"):
        assert forbidden not in text.lower()


def test_no_worker_log_record_captures_a_traceback(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    services = RecordingServices(interruptions=RuntimeError("boom"))
    _install(monkeypatch, services)

    worker = make_worker(make_engine())
    worker.poll_once()

    records = _worker_records(caplog)
    assert all(record.exc_info is None for record in records)
    assert all(record.exc_text is None for record in records)
    assert all(record.stack_info is None for record in records)


# ---------------------------------------------------------------------------
# 9. Scope boundary
# ---------------------------------------------------------------------------


def test_the_worker_owns_no_transition_or_scoring_logic():
    """It calls the two services; it does not restate their rules."""

    import inspect

    source = inspect.getsource(worker_module)

    for marker in (
        "AttemptStatus",
        "INTERRUPTION_BUDGET_SECONDS",
        "cumulative_union_seconds",
        "exceeds_budget",
        "process_attempt_timeout(",
        "process_expired_recording_interruption(",
        "official_score",
    ):
        assert marker not in source, marker


def test_the_worker_is_not_wired_into_the_fastapi_application():
    """No route or lifespan hook imports it; it is a separate process."""

    import pathlib

    app_root = pathlib.Path(worker_module.__file__).resolve().parents[1]
    offenders = []

    for path in app_root.rglob("*.py"):
        if path.resolve() == pathlib.Path(worker_module.__file__).resolve():
            continue
        # The package docstring names both workers; that is documentation, not a
        # wiring. The two sibling modules are this worker's own package.
        if path.name in {
            "assessment_timeout_config.py",
            "advisory_lock.py",
            "__init__.py",
        }:
            continue
        if "app.worker.assessment_timeout_worker" in path.read_text(encoding="utf-8"):
            offenders.append(str(path))

    assert offenders == []


def test_main_returns_zero_when_the_worker_is_disabled():
    assert worker_module.main({WORKER_ENABLED_ENV: "false"}) == 0


def test_main_returns_two_on_invalid_configuration():
    assert worker_module.main({BATCH_SIZE_ENV: "0"}) == 2


# ---------------------------------------------------------------------------
# 10. Opt-in PostgreSQL concurrency verification
# ---------------------------------------------------------------------------


def _disposable_postgres_url() -> str | None:
    """Return the operator-supplied disposable URL, or None.

    A name check is a safety gate, not proof of disposability. The operator is
    responsible for pointing this variable at a throwaway database; the suite
    never falls back to a development or production connection.
    """

    raw = os.environ.get(PG_URL_ENV)
    if not raw:
        return None
    if not raw.lower().startswith(("postgresql://", "postgresql+psycopg://")):
        pytest.skip(f"{PG_URL_ENV} must be a PostgreSQL URL; refusing to connect")
    database = raw.rsplit("/", 1)[-1].split("?", 1)[0].lower()
    if not any(marker in database for marker in TEST_DB_MARKERS):
        pytest.skip(
            f"{PG_URL_ENV} database name does not identify a disposable test "
            "database; refusing to connect"
        )
    return raw


def test_postgres_advisory_lock_excludes_a_second_session():
    """Real PostgreSQL: a second session cannot take a held session-level lock."""

    url = _disposable_postgres_url()
    if not url:
        pytest.skip(f"{PG_URL_ENV} is not set; PostgreSQL lock test was not run")

    engine = create_engine(url, pool_pre_ping=True)
    lock = PostgresSessionAdvisoryLock()
    try:
        with engine.begin() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as exc:  # pragma: no cover - environment dependent
        engine.dispose()
        pytest.skip(f"PostgreSQL test database unreachable: {type(exc).__name__}")

    first = Session(engine)
    second = Session(engine)
    try:
        assert lock.try_acquire(first) is True
        # A different session must not get the lock while the first holds it.
        assert lock.try_acquire(second) is False

        # The lock survives a commit on the holding session: that is what makes
        # it usable across the two services' independent commits.
        first.commit()
        assert lock.try_acquire(second) is False

        assert lock.release(first) is True
        # Once released, the second session can take it.
        assert lock.try_acquire(second) is True
        assert lock.release(second) is True
    finally:
        first.close()
        second.close()
        engine.dispose()
