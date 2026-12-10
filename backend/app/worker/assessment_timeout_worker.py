"""Standalone scheduled worker for assessment timeout processing (Issue #139).

This process is the scheduler Issue #138 and Issue #141 deliberately did not
build. It owns no timeout, deadline, scoring, interruption, or state-transition
logic of its own; it calls the two existing services in the required order and
does nothing else:

1. :func:`~app.services.expired_recording_interruption.process_expired_recording_interruptions`
   (Issue #141) finalizes attempts whose cumulative recording interruption has
   exceeded the approved budget.
2. :func:`~app.services.assessment_timeout_batch.process_expired_attempt_timeouts`
   (Issue #138) times out attempts whose persisted server deadline has been
   reached.

The order is the whole point of this worker. Running #141 first means an attempt
whose recovery window has already expired becomes ``Interrupted`` before #138
looks at it, so it cannot race into ``Timed Out``. #138 then refuses an already
``Interrupted`` attempt, and #141 refuses one that is no longer ``In Progress``,
so the two cannot overwrite each other in either order. An attempt whose
recording pause is still recoverable is refused by #138 on its own authority;
this worker adds no predicate for that.

Why a standalone process
------------------------
Running this inside FastAPI startup would create one scheduler per API replica,
which is exactly the duplicate-processing problem the lock exists to prevent. The
worker therefore follows the existing retention worker deployment pattern: a
separate Compose service running ``python -m app.worker.assessment_timeout_worker``.

Duplicate-instance protection
-----------------------------
Each cycle takes a PostgreSQL **session-level** advisory lock with a non-blocking
attempt, holds it across both service calls and their independent commits, and
releases it in a ``finally``. A second instance that cannot take the lock skips
the cycle. See :mod:`app.worker.advisory_lock` for why the lock is session-level
rather than transaction-level, and why a crash cannot leave it held.

Correlation
-----------
Issue #139 owns the scheduled-cycle correlation id. One id is minted per cycle
with :func:`app.core.correlation.new_correlation_id` and bound with
:func:`app.core.correlation.bind_correlation_id` for the duration of the cycle,
then reset. Because the standard log format does not include a ``ContextVar``,
every record this module emits carries the id explicitly in its ``extra``
mapping; the binding is what lets any other record emitted inside the cycle
(such as one from a service) be joined to it by a formatter that does read the
context.

Privacy
-------
Logs carry counts, attempt ids, an error type name, and the correlation id. They
never carry exception messages, tracebacks, invitation tokens, answers, question
content, options, scores, or recording data. A failure logs the exception's type
name only: an unexpected error can carry a query fragment or a row value, and
none of that belongs in an operational log.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
import signal
import threading
import time
from typing import Callable, Mapping

from sqlalchemy.orm import Session

from app.core.correlation import bind_correlation_id, new_correlation_id
from app.database.connection import SessionLocal
from app.services.assessment_timeout_batch import (
    ExpiredAttemptBatchResult,
    process_expired_attempt_timeouts,
)
from app.services.expired_recording_interruption import (
    ExpiredInterruptionBatchResult,
    process_expired_recording_interruptions,
)
from app.worker.advisory_lock import (
    AdvisoryLock,
    PostgresSessionAdvisoryLock,
)
from app.worker.assessment_timeout_config import (
    AssessmentTimeoutWorkerConfig,
    load_assessment_timeout_worker_config,
)
from app.worker.config import InvalidWorkerConfiguration

logger = logging.getLogger(__name__)


class ShutdownRequested(Exception):
    """Raised internally to stop a cycle cleanly between the two services."""


class FatalLockCleanupError(RuntimeError):
    """The advisory-lock connection could not be proven closed or discarded."""

    def __init__(
        self,
        *,
        cleanup_error_type: str,
        original_service_error_type: str | None = None,
    ) -> None:
        super().__init__("fatal advisory-lock connection cleanup failure")
        self.cleanup_error_type = cleanup_error_type
        self.original_service_error_type = original_service_error_type


@dataclass(frozen=True)
class CycleOutcome:
    """The safe, non-sensitive result of one scheduled cycle.

    ``skipped`` is the contention case: another instance held the lock, so this
    cycle did no work. ``interruptions`` and ``timeouts`` are the two services'
    own batch results, kept as they are rather than flattened, so a caller can
    see which stage produced which counts.
    """

    skipped: bool
    interruptions: ExpiredInterruptionBatchResult | None = None
    timeouts: ExpiredAttemptBatchResult | None = None

    @property
    def interrupted_count(self) -> int:
        """How many attempts Issue #141 finalized as ``Interrupted``."""

        if self.interruptions is None:
            return 0
        return self.interruptions.transitioned_count

    @property
    def timed_out_count(self) -> int:
        """How many attempts Issue #138 moved to ``Timed Out``."""

        if self.timeouts is None:
            return 0
        return self.timeouts.transitioned_count

    @property
    def failed_count(self) -> int:
        """How many attempts either service could not process."""

        failed = 0
        if self.interruptions is not None:
            failed += len(self.interruptions.failed_attempt_ids)
        if self.timeouts is not None:
            failed += self.timeouts.failed_count
        return failed


class AssessmentTimeoutWorker:
    """Run one bounded #141-then-#138 cycle per poll, under an advisory lock."""

    def __init__(
        self,
        *,
        config: AssessmentTimeoutWorkerConfig,
        session_factory: Callable[[], Session] = SessionLocal,
        lock: AdvisoryLock | None = None,
        sleep: Callable[[float], None] = time.sleep,
        correlation_id_factory: Callable[[], str] = new_correlation_id,
    ) -> None:
        self.config = config
        self._session_factory = session_factory
        self._lock = lock if lock is not None else PostgresSessionAdvisoryLock()
        self._sleep = sleep
        self._correlation_id_factory = correlation_id_factory
        self._shutdown = threading.Event()

    @property
    def shutting_down(self) -> bool:
        return self._shutdown.is_set()

    def request_shutdown(self) -> None:
        """Ask the worker to stop after the current cycle finishes."""

        self._shutdown.set()

    def _check_shutdown(self) -> None:
        if self._shutdown.is_set():
            raise ShutdownRequested

    def _log(self, level: int, event: str, correlation_id: str, **fields) -> None:
        """Emit one structured record carrying the cycle's correlation id.

        The id is passed explicitly because the standard log format does not
        render a ``ContextVar``; relying on the binding alone would silently drop
        it from the output.
        """

        logger.log(level, event, extra={"correlation_id": correlation_id, **fields})

    def _run_locked_cycle(self, correlation_id: str) -> CycleOutcome:
        """Acquire the lock, run #141 then #138, and release the lock in ``finally``.

        A cycle that cannot acquire the lock returns ``skipped`` and does no work.
        An exception from either service propagates after the lock is released, so
        the caller can log it and continue with the next cycle; the two services
        already isolate per-attempt failures internally, so a raise here means the
        cycle itself could not run.
        """

        if self._shutdown.is_set():
            self._log(
                logging.INFO,
                "assessment_timeout_cycle_skipped",
                correlation_id,
                reason="shutdown requested",
            )
            return CycleOutcome(skipped=True)

        # The lock lives on its own session so its lifetime is independent of the
        # transactions the services open and commit.
        lock_db = self._session_factory()
        lock_connection = None
        fatal_cleanup = False
        try:
            lock_connection = lock_db.connection()
            lock_proxy = lock_connection.connection
            lock_dbapi_connection = lock_proxy.driver_connection
            try:
                acquired = self._lock.try_acquire(lock_db)
            except Exception as acquire_error:
                # The server may have acquired the session lock even if the
                # client failed while receiving the result.
                self._discard_lock_connection(
                    lock_connection,
                    lock_proxy,
                    lock_dbapi_connection,
                    correlation_id,
                    original_service_error_type=type(acquire_error).__name__,
                )
                raise

            if not acquired:
                self._log(
                    logging.INFO,
                    "assessment_timeout_cycle_skipped",
                    correlation_id,
                    reason="advisory lock held by another instance",
                )
                return CycleOutcome(skipped=True)

            self._log(
                logging.INFO,
                "assessment_timeout_cycle_started",
                correlation_id,
                batch_size=self.config.batch_size,
                poll_interval_seconds=self.config.poll_interval_seconds,
            )
            try:
                original_service_error_type = None
                return self._run_services(correlation_id)
            except Exception as service_error:
                original_service_error_type = type(service_error).__name__
                raise
            finally:
                self._release_lock(
                    lock_db,
                    lock_connection,
                    lock_proxy,
                    lock_dbapi_connection,
                    correlation_id,
                    original_service_error_type=original_service_error_type,
                )
        except FatalLockCleanupError:
            fatal_cleanup = True
            raise
        finally:
            if not fatal_cleanup:
                self._close_lock_session(lock_db, correlation_id)
            # On fatal cleanup, leave the uncertain connection untouched for
            # process shutdown; ordinary Session.close() could return it to pool.

    def _close_lock_session(self, lock_db: Session, correlation_id: str) -> None:
        """Close the lock session, invalidating its connection if close fails.

        A failed close leaves it uncertain whether the physical connection was
        returned to the pool. ``Session.invalidate()`` is SQLAlchemy's supported
        way to discard connections held by a session, including a connection
        whose session-level advisory lock may still be active.
        """

        try:
            lock_db.close()
        except Exception as error:
            self._log(
                logging.ERROR,
                "assessment_timeout_lock_session_close_failed",
                correlation_id,
                error_type=type(error).__name__,
            )
            try:
                lock_db.invalidate()
            except Exception as invalidate_error:
                # Do not replace an active cycle exception or successful result
                # with a cleanup exception. The failed invalidation is surfaced
                # by type so the connection cleanup problem remains observable.
                self._log(
                    logging.ERROR,
                    "assessment_timeout_lock_session_invalidation_failed",
                    correlation_id,
                    error_type=type(invalidate_error).__name__,
                )

    def _release_lock(
        self,
        lock_db: Session,
        lock_connection,
        lock_proxy,
        lock_dbapi_connection,
        correlation_id: str,
        *,
        original_service_error_type: str | None = None,
    ) -> None:
        """Release the lock, never letting a release failure mask a cycle error."""

        try:
            released = self._lock.release(lock_db)
        except Exception as error:
            self._log(
                logging.WARNING,
                "assessment_timeout_lock_release_failed",
                correlation_id,
                error_type=type(error).__name__,
            )
            self._discard_lock_connection(
                lock_connection,
                lock_proxy,
                lock_dbapi_connection,
                correlation_id,
                original_service_error_type=original_service_error_type,
            )
            return
        if not released:
            self._log(
                logging.WARNING,
                "assessment_timeout_lock_not_held",
                correlation_id,
                reason="release reported the lock was not held",
            )

    def _discard_lock_connection(
        self,
        lock_connection,
        lock_proxy,
        lock_dbapi_connection,
        correlation_id: str,
        *,
        original_service_error_type: str | None = None,
    ) -> None:
        """Keep an uncertain lock connection out of the pool and close its DBAPI.

        SQLAlchemy 2.1.9 detaches the pool record before dispatching detach
        listeners. If a listener raises, ``is_detached`` still reports the
        completed detach. If detach failed before that point, close the retained
        DBAPI connection before Session cleanup can check it back into the pool.
        """

        cleanup_error_type = None
        try:
            try:
                lock_connection.detach()
            except Exception as error:
                cleanup_error_type = cleanup_error_type or type(error).__name__
                self._log(
                    logging.ERROR,
                    "assessment_timeout_lock_connection_detach_failed",
                    correlation_id,
                    error_type=type(error).__name__,
                )

            detached = lock_proxy.is_detached
            if not detached:
                # Connection.detach() can fail at its precondition before touching
                # the pool proxy. Retry through the retained public proxy so a live
                # connection is not checked in merely because the wrapper failed.
                try:
                    lock_proxy.detach()
                except Exception as error:
                    cleanup_error_type = cleanup_error_type or type(error).__name__
                    self._log(
                        logging.ERROR,
                        "assessment_timeout_lock_proxy_detach_failed",
                        correlation_id,
                        error_type=type(error).__name__,
                    )
                detached = lock_proxy.is_detached

            dbapi_closed = False

            if not detached:
                dbapi_closed, close_error_type = self._close_lock_dbapi_connection(
                    lock_dbapi_connection, correlation_id
                )
                cleanup_error_type = cleanup_error_type or close_error_type
                try:
                    # The driver handle is closed first. Invalidation then marks
                    # its pool record unusable; if an invalidate listener raises,
                    # the retained record still refers only to the closed handle.
                    lock_connection.invalidate()
                except Exception as error:
                    cleanup_error_type = cleanup_error_type or type(error).__name__
                    self._log(
                        logging.ERROR,
                        "assessment_timeout_lock_connection_invalidation_failed",
                        correlation_id,
                        error_type=type(error).__name__,
                    )

            try:
                lock_connection.close()
            except Exception as error:
                cleanup_error_type = cleanup_error_type or type(error).__name__
                self._log(
                    logging.ERROR,
                    "assessment_timeout_lock_connection_close_failed",
                    correlation_id,
                    error_type=type(error).__name__,
                )
            finally:
                # SQLAlchemy's close_detached event runs before the dialect close
                # and an ordinary listener exception is swallowed by the pool.
                # Closing the retained driver handle as well ensures the physical
                # PostgreSQL session ends even in that case.
                if detached:
                    dbapi_closed, close_error_type = (
                        self._close_lock_dbapi_connection(
                            lock_dbapi_connection, correlation_id
                        )
                    )
                    cleanup_error_type = cleanup_error_type or close_error_type

            # Detachment and invalidation keep a connection out of the pool, but
            # neither proves that its physical DBAPI connection has closed. A live
            # PostgreSQL session can continue holding the session-level lock, so
            # only a successful close of the retained DBAPI handle is sufficient.
            if not dbapi_closed:
                raise FatalLockCleanupError(
                    cleanup_error_type=cleanup_error_type or "UnknownError",
                    original_service_error_type=original_service_error_type,
                )
        except FatalLockCleanupError:
            raise
        except BaseException as error:
            # Any unexpected cleanup failure leaves connection ownership unknown;
            # fail-stop instead of letting outer Session.close() return it to pool.
            cleanup_error_type = cleanup_error_type or type(error).__name__
            raise FatalLockCleanupError(
                cleanup_error_type=cleanup_error_type,
                original_service_error_type=original_service_error_type,
            ) from None

    def _close_lock_dbapi_connection(
        self, dbapi_connection, correlation_id: str
    ) -> tuple[bool, str | None]:
        try:
            dbapi_connection.close()
            return True, None
        except Exception as error:
            self._log(
                logging.ERROR,
                "assessment_timeout_lock_dbapi_close_failed",
                correlation_id,
                error_type=type(error).__name__,
            )
            return False, type(error).__name__

    def _run_services(self, correlation_id: str) -> CycleOutcome:
        """Run #141 then #138, in that order, each on its own session.

        The order is not incidental: #141 must finalize an over-budget recording
        interruption before #138 evaluates the same attempt's deadline, or the
        attempt could be timed out instead of interrupted.
        """

        # Stage 1: Issue #141. Its own service owns the budget rule, the
        # Interrupted transition, and the scoring pass.
        with self._session_factory() as db:
            interruptions = process_expired_recording_interruptions(
                db, batch_size=self.config.batch_size
            )
        self._log(
            logging.INFO,
            "assessment_timeout_interruptions_completed",
            correlation_id,
            examined=interruptions.processed_count,
            interrupted=interruptions.transitioned_count,
            failed=len(interruptions.failed_attempt_ids),
        )

        # A shutdown requested during stage 1 stops the cycle here rather than
        # starting stage 2, so a deployment can drain predictably.
        self._check_shutdown()

        # Stage 2: Issue #138. It re-checks the deadline under the row lock and
        # refuses an attempt #141 has already finalized.
        with self._session_factory() as db:
            timeouts = process_expired_attempt_timeouts(
                db, batch_size=self.config.batch_size
            )
        self._log(
            logging.INFO,
            "assessment_timeout_timeouts_completed",
            correlation_id,
            examined=timeouts.processed_count,
            timed_out=timeouts.transitioned_count,
            failed=timeouts.failed_count,
        )

        outcome = CycleOutcome(
            skipped=False,
            interruptions=interruptions,
            timeouts=timeouts,
        )
        self._log(
            logging.INFO,
            "assessment_timeout_cycle_completed",
            correlation_id,
            interrupted=outcome.interrupted_count,
            timed_out=outcome.timed_out_count,
            failed=outcome.failed_count,
        )
        return outcome

    def poll_once(self) -> CycleOutcome:
        """Run one cycle, containing a cycle-level failure instead of raising.

        A transient failure (the database is briefly unreachable, a connection was
        dropped) must not stop future cycles. The failure is logged by type only
        and the next poll runs normally.
        """

        if not self.config.enabled:
            logger.debug(
                "assessment_timeout_poll_skipped", extra={"reason": "worker disabled"}
            )
            return CycleOutcome(skipped=True)

        correlation_id = self._correlation_id_factory()
        try:
            with bind_correlation_id(correlation_id):
                return self._run_locked_cycle(correlation_id)
        except FatalLockCleanupError as error:
            fields = {"cleanup_error_type": error.cleanup_error_type}
            if error.original_service_error_type is not None:
                fields["original_service_error_type"] = (
                    error.original_service_error_type
                )
            self._log(
                logging.CRITICAL,
                "assessment_timeout_fatal_lock_cleanup",
                correlation_id,
                **fields,
            )
            raise
        except ShutdownRequested:
            self._log(
                logging.INFO,
                "assessment_timeout_cycle_stopped",
                correlation_id,
                reason="shutdown requested",
            )
            return CycleOutcome(skipped=True)
        except Exception as error:
            # Type name only: an unexpected error can carry a query fragment or a
            # row value, and neither belongs in an operational log.
            self._log(
                logging.ERROR,
                "assessment_timeout_cycle_error",
                correlation_id,
                error_type=type(error).__name__,
            )
            return CycleOutcome(skipped=True)

    def run(self) -> None:
        """Run the polling loop until shutdown is requested."""

        logger.info(
            "assessment_timeout_worker_started",
            extra={
                "enabled": self.config.enabled,
                "batch_size": self.config.batch_size,
                "poll_interval_seconds": self.config.poll_interval_seconds,
            },
        )
        while not self._shutdown.is_set() and self.config.enabled:
            try:
                self.poll_once()
            except FatalLockCleanupError:
                # This process owns the uncertain PostgreSQL socket. Let the
                # fatal condition reach main() so normal process exit closes it.
                raise
            except Exception as error:
                # Defence in depth: ``poll_once`` already contains a cycle
                # failure, but a failure in that containment must not kill the
                # loop either. Type name only, never the message. No correlation
                # id here: this record is about the loop, not a cycle, and
                # ``poll_once`` has already logged the cycle's own id.
                logger.error(
                    "assessment_timeout_poll_error",
                    extra={"error_type": type(error).__name__},
                )
            if self._shutdown.is_set():
                break
            self._sleep(self.config.poll_interval_seconds)
        logger.info("assessment_timeout_worker_stopped")


def _install_signal_handlers(worker: AssessmentTimeoutWorker) -> None:
    """Map SIGTERM/SIGINT to a cooperative shutdown request where supported."""

    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(signum, lambda _signum, _frame: worker.request_shutdown())
        except (ValueError, OSError, AttributeError):
            # Signals are unavailable on some platforms and in embedded loops.
            continue


def main(environ: Mapping[str, str] | None = None) -> int:
    """Process entry point. Returns a shell-friendly exit code."""

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        config = load_assessment_timeout_worker_config(environ)
    except InvalidWorkerConfiguration as error:
        # The message contains setting names only, never values or secrets.
        logger.error(
            "assessment_timeout_invalid_configuration", extra={"reason": str(error)}
        )
        return 2

    if not config.enabled:
        logger.info(
            "assessment_timeout_disabled", extra={"reason": "worker not enabled"}
        )
        return 0

    worker = AssessmentTimeoutWorker(config=config)
    _install_signal_handlers(worker)
    try:
        worker.run()
    except FatalLockCleanupError:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
