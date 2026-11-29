"""Standalone scheduled worker for assessment retention processing (Issue #193).

This process orchestrates the existing services without duplicating them:

* Issue #190 discovers eligible exams from ``Exam.available_until``.
* Issue #192 owns claims, leases, ownership fences, and stage progression.
* Issue #191 performs every deletion through the canonical purge stages.

The worker never runs inside FastAPI startup. It polls on a configurable
interval, processes a bounded batch, isolates per-exam failures, and supports
graceful shutdown. Logs carry only numeric identifiers and safe failure
categories, in line with PRD NFR-08.

DD-14 policy note: the 90-day retention period is an assumption requiring
business approval. The worker is disabled by default and refuses to start in an
enabled state unless the fail-closed purge policy flags are also set. Those
flags are a technical precondition, not recorded business approval; deployment
governance must record that approval separately.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
import os
import signal
import threading
import time
from typing import Callable, Mapping, Sequence

from sqlalchemy.orm import Session

from app.database.connection import SessionLocal
from app.services.retention_eligibility import (
    ExamEligibility,
    find_eligible_exams,
)
from app.services.retention_processing import (
    ClaimNotOwnedError,
    FailureCategory,
    ProcessingClaim,
    claim_exam,
    complete_processing,
    ensure_processing_record,
    execute_next_stage,
    fail_processing,
    next_stage,
    release_claim,
)
from app.services.retention_purge import PURGE_STAGES, PurgeResult, PurgeStatus
from app.storage.storage_interface import ObjectStorage
from app.worker.config import (
    InvalidWorkerConfiguration,
    RetentionWorkerConfig,
    load_worker_config,
)

logger = logging.getLogger(__name__)


class ShutdownRequested(Exception):
    """Raised internally to stop a poll cleanly without corrupting state."""


@dataclass(frozen=True)
class ExamOutcome:
    """Safe, non-sensitive result of processing one exam."""

    exam_id: int
    status: str
    stages_completed: int = 0


class RetentionWorker:
    """Poll for eligible exams and process them through the existing services."""

    def __init__(
        self,
        *,
        config: RetentionWorkerConfig,
        storage: ObjectStorage,
        session_factory: Callable[[], Session] = SessionLocal,
        environ: Mapping[str, str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self._session_factory = session_factory
        self._environ = environ
        self._sleep = sleep
        self._now = now
        self._shutdown = threading.Event()

    @property
    def shutting_down(self) -> bool:
        return self._shutdown.is_set()

    def request_shutdown(self) -> None:
        """Ask the worker to stop after the current exam finishes."""

        self._shutdown.set()

    def _check_shutdown(self) -> None:
        if self._shutdown.is_set():
            raise ShutdownRequested

    def _discover(self, db: Session) -> list[ExamEligibility]:
        return find_eligible_exams(
            db,
            batch_size=self.config.batch_size,
        )

    def _claim(self, db: Session, exam_id: int) -> ProcessingClaim | None:
        ensure_processing_record(db, exam_id)
        db.commit()
        claim = claim_exam(
            db,
            exam_id,
            lease_seconds=self.config.lease_seconds,
        )
        db.commit()
        return claim

    def _process_claim(self, db: Session, claim: ProcessingClaim) -> ExamOutcome:
        """Run pending stages one transaction at a time, then mark Completed."""

        completed = 0
        while True:
            self._check_shutdown()
            result = execute_next_stage(
                db,
                claim,
                storage=self.storage,
                lease_seconds=self.config.lease_seconds,
                environ=self._environ,
            )
            db.commit()

            if not result.succeeded:
                self._record_failure(db, claim, result)
                return ExamOutcome(
                    exam_id=claim.exam_id,
                    status=result.status.value,
                    stages_completed=completed,
                )

            if not result.stages_completed:
                # No pending stage means every stage was already recorded.
                return ExamOutcome(
                    exam_id=claim.exam_id,
                    status=self._complete(db, claim),
                    stages_completed=completed,
                )

            completed += len(result.stages_completed)
            if next_stage(result.stages_completed[-1]) is None:
                return ExamOutcome(
                    exam_id=claim.exam_id,
                    status=self._complete(db, claim),
                    stages_completed=completed,
                )

    def _complete(self, db: Session, claim: ProcessingClaim) -> str:
        if not complete_processing(db, claim):
            logger.warning(
                "retention.complete_rejected",
                extra={"exam_id": claim.exam_id, "reason": "claim no longer owned"},
            )
            db.rollback()
            return "Ownership Lost"
        db.commit()
        logger.info(
            "retention.exam_completed",
            extra={
                "exam_id": claim.exam_id,
                "stages": len(PURGE_STAGES),
            },
        )
        return "Completed"

    def _record_failure(
        self, db: Session, claim: ProcessingClaim, result: PurgeResult
    ) -> None:
        category = (
            FailureCategory.STORAGE_UNAVAILABLE
            if result.status is PurgeStatus.STORAGE_FAILED
            else FailureCategory.DATABASE_ERROR
            if result.status is PurgeStatus.REJECTED
            else FailureCategory.UNEXPECTED_ERROR
        )
        diagnostics = {
            "worker": "retention",
            "purge_status": result.status.value,
            "stage_count": len(result.stages_completed),
        }
        marked = fail_processing(db, claim, category=category, diagnostics=diagnostics)
        db.commit()
        logger.warning(
            "retention.exam_failed",
            extra={
                "exam_id": claim.exam_id,
                "status": result.status.value,
                "category": category.value,
                "marked": marked,
            },
        )

    def _handle_unexpected(self, db: Session, claim: ProcessingClaim, error: Exception) -> None:
        """Release a claim after an unexpected error so the exam stays retryable."""

        try:
            db.rollback()
            released = release_claim(db, claim)
            db.commit()
        except Exception:
            db.rollback()
            released = False
        logger.error(
            "retention.exam_error",
            extra={
                "exam_id": claim.exam_id,
                "error_type": type(error).__name__,
                "released": released,
            },
        )

    def process_exam(self, exam_id: int) -> ExamOutcome | None:
        """Claim and process one exam; return ``None`` when it was not claimable."""

        with self._session_factory() as db:
            claim = self._claim(db, exam_id)
            if claim is None:
                logger.info(
                    "retention.claim_rejected",
                    extra={"exam_id": exam_id, "reason": "not claimable"},
                )
                return None
            logger.info(
                "retention.claim_acquired",
                extra={"exam_id": exam_id, "attempt": claim.attempt_count},
            )
            try:
                return self._process_claim(db, claim)
            except ShutdownRequested:
                db.rollback()
                released = release_claim(db, claim)
                db.commit()
                logger.info(
                    "retention.shutdown_release",
                    extra={"exam_id": exam_id, "released": released},
                )
                return ExamOutcome(exam_id=exam_id, status="Released")
            except ClaimNotOwnedError as error:
                db.rollback()
                logger.warning(
                    "retention.ownership_lost",
                    extra={"exam_id": exam_id, "error_type": type(error).__name__},
                )
                return ExamOutcome(exam_id=exam_id, status="Ownership Lost")
            except Exception as error:
                self._handle_unexpected(db, claim, error)
                return ExamOutcome(exam_id=exam_id, status="Error")

    def poll_once(self) -> tuple[ExamOutcome | None, ...]:
        """Discover and process one bounded batch.

        A fresh session is used for discovery so a long-running exam transaction
        cannot hold the eligibility query open. Each exam gets its own session
        and exceptions are contained to that exam.
        """

        if not self.config.enabled:
            logger.debug("retention.poll_skipped", extra={"reason": "worker disabled"})
            return ()

        self._check_shutdown()
        with self._session_factory() as discovery_db:
            eligible = self._discover(discovery_db)
        logger.info(
            "retention.discovery",
            extra={
                "eligible_count": len(eligible),
                "batch_limit": self.config.batch_size,
            },
        )

        outcomes: list[ExamOutcome | None] = []
        for item in eligible[: self.config.batch_size]:
            self._check_shutdown()
            try:
                outcomes.append(self.process_exam(item.exam_id))
            except Exception as error:
                # Discovery or session failures must not stop the batch.
                logger.error(
                    "retention.exam_error",
                    extra={"exam_id": item.exam_id, "error_type": type(error).__name__},
                )
                outcomes.append(ExamOutcome(exam_id=item.exam_id, status="Error"))
        return tuple(outcomes)

    def run(self) -> None:
        """Run the polling loop until shutdown is requested."""

        logger.info(
            "retention.worker_started",
            extra={
                "enabled": self.config.enabled,
                "batch_size": self.config.batch_size,
                "poll_interval_seconds": self.config.poll_interval_seconds,
                "lease_seconds": self.config.lease_seconds,
            },
        )
        while not self._shutdown.is_set() and self.config.enabled:
            try:
                self.poll_once()
            except ShutdownRequested:
                break
            except Exception as error:
                logger.error(
                    "retention.poll_error",
                    extra={"error_type": type(error).__name__},
                )
            if self._shutdown.is_set():
                break
            self._sleep(self.config.poll_interval_seconds)
        logger.info("retention.worker_stopped")


def _install_signal_handlers(worker: RetentionWorker) -> None:
    """Map SIGTERM/SIGINT to a cooperative shutdown request where supported."""

    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(signum, lambda _signum, _frame: worker.request_shutdown())
        except (ValueError, OSError, AttributeError):
            # Signals are unavailable on some platforms and in embedded loops.
            continue


def build_storage(environ: Mapping[str, str] | None = None) -> ObjectStorage:
    """Return the configured recording storage implementation.

    The project has not selected a recording-storage provider, so no concrete
    implementation is invented here. A deployment must supply one through the
    ``RETENTION_STORAGE_FACTORY`` setting as a dotted import path resolving to a
    zero-argument callable returning an ``ObjectStorage``. Enabled workers fail
    visibly at startup when no implementation is configured.

    ``environ`` is the same mapping supplied to ``main``, so embedded callers and
    tests evaluate the same configuration the process does.
    """

    from importlib import import_module

    source = os.environ if environ is None else environ
    factory_path = str(source.get("RETENTION_STORAGE_FACTORY", "")).strip()
    if not factory_path:
        raise RuntimeError(
            "RETENTION_STORAGE_FACTORY is required to run the retention worker; "
            "no recording storage provider is selected by this project"
        )
    module_name, _, attribute = factory_path.rpartition(".")
    if not module_name or not attribute:
        raise RuntimeError("RETENTION_STORAGE_FACTORY must be a dotted import path")
    factory = getattr(import_module(module_name), attribute)
    storage = factory()
    if not callable(getattr(storage, "delete_object", None)):
        raise RuntimeError("RETENTION_STORAGE_FACTORY did not return an ObjectStorage")
    return storage


def main(environ: Mapping[str, str] | None = None) -> int:
    """Process entry point. Returns a shell-friendly exit code."""

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        config = load_worker_config(environ)
    except InvalidWorkerConfiguration as error:
        # The message contains setting names only, never values or secrets.
        logger.error("retention.invalid_configuration", extra={"reason": str(error)})
        return 2

    if not config.enabled:
        logger.info("retention.disabled", extra={"reason": "worker not enabled"})
        return 0

    try:
        storage = build_storage(environ)
    except Exception as error:
        logger.error(
            "retention.storage_unavailable",
            extra={"error_type": type(error).__name__},
        )
        return 2

    worker = RetentionWorker(config=config, storage=storage, environ=environ)
    _install_signal_handlers(worker)
    worker.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
