"""PostgreSQL session-level advisory lock for scheduled backend workers.

Why a session-level lock and not a transaction-level one
--------------------------------------------------------
The two services a cycle coordinates (Issue #141's expired recording
interruption batch and Issue #138's assessment timeout batch) each own their own
transaction and commit independently, several times per cycle. A
*transaction-level* advisory lock (``pg_try_advisory_xact_lock``) is released at
the first ``COMMIT``, so the rest of the cycle would run unprotected and a second
instance could interleave with it. A *session-level* lock
(``pg_try_advisory_lock``) is held by the database session, survives those
commits, and is released explicitly at the end of the cycle.

Failure safety
--------------
PostgreSQL releases a session-level advisory lock when the session ends, which
includes the connection dropping or the process dying. A crash therefore cannot
leave a permanent lock behind: the next cycle either acquires it or finds the
previous holder still alive and skips.

No database structure is involved. Advisory locks are a server facility keyed by
an integer; nothing is created, altered, or persisted, so this adds no table,
column, index, or migration.

Contention is non-blocking
--------------------------
Acquisition uses ``pg_try_advisory_lock``, which returns immediately with
``False`` instead of waiting. A cycle that cannot acquire the lock skips its work
rather than queueing behind another instance, so a busy deployment does not
accumulate a backlog of blocked cycles.
"""

from __future__ import annotations

import hashlib
from typing import Protocol

from sqlalchemy import text
from sqlalchemy.orm import Session

# The lock namespace for the assessment timeout cycle. Changing this string
# changes the lock key, so two deployments that must exclude each other have to
# agree on it. It is a name, not a secret.
ASSESSMENT_TIMEOUT_LOCK_NAME = "okala:assessment_timeout_worker"


def advisory_lock_key(name: str) -> int:
    """Derive a stable signed 64-bit advisory-lock key from a name.

    PostgreSQL advisory locks are keyed by ``bigint``. Hashing a readable name
    keeps the key deterministic across processes and deployments without
    inventing a magic number that has to be kept in sync by hand.
    """

    digest = hashlib.sha256(name.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class AdvisoryLock(Protocol):
    """The lock surface a worker depends on, so tests can substitute a fake."""

    def try_acquire(self, db: Session) -> bool:
        """Attempt to take the lock without blocking."""

    def release(self, db: Session) -> bool:
        """Release the lock, reporting whether this session held it."""


class PostgresSessionAdvisoryLock:
    """A session-level PostgreSQL advisory lock held on the session's connection.

    Both calls run on the session's own connection, so acquisition and release
    always target the same physical backend session. That is what makes the
    release correct: ``pg_advisory_unlock`` only succeeds on the session that
    took the lock.
    """

    def __init__(self, name: str = ASSESSMENT_TIMEOUT_LOCK_NAME) -> None:
        self.key = advisory_lock_key(name)

    def try_acquire(self, db: Session) -> bool:
        return bool(
            db.execute(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": self.key}
            ).scalar()
        )

    def release(self, db: Session) -> bool:
        return bool(
            db.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": self.key}
            ).scalar()
        )
