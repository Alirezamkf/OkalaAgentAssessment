# Scheduled assessment timeout worker (Issue #139)

The assessment timeout worker is a standalone process. It does not run in FastAPI
startup, does not add a scheduler platform, and does not duplicate any timeout,
deadline, scoring, interruption, or state-transition rule. It coordinates the two
services that already own those rules.

```bash
cd backend
python -m app.worker.assessment_timeout_worker
```

In Docker Compose the `assessment-timeout-worker` service builds the existing
backend image and runs the same command. It is present in both
`docker-compose.yml` and `docker-compose.prod.yml`, and it is enabled by default.
Set `ASSESSMENT_TIMEOUT_WORKER_ENABLED=false` to disable it explicitly.

When disabled, the worker logs one line and exits with code 0. Both Compose files
configure `restart: "on-failure:5"` for this service. Docker attempts to restart
the container after a nonzero exit, up to the configured retry limit. Docker
resets the retry counter after the container has run successfully for at least
10 seconds. Repeated fast crashes can exhaust the limit and leave the worker
stopped. The worker service has no configured health check or automatic alerting.

## Cycle order

Each cycle runs, in this order and with no other work between them:

1. `app.services.expired_recording_interruption.process_expired_recording_interruptions`
   (Issue #141) finalizes attempts whose cumulative recording interruption has
   exceeded the approved budget.
2. `app.services.assessment_timeout_batch.process_expired_attempt_timeouts`
   (Issue #138) times out attempts whose persisted server deadline has passed.

The order is the requirement, not an implementation detail. #141 must finalize an
over-budget recording interruption before #138 evaluates the same attempt's
deadline, or the attempt could be ended as `Timed Out` instead of `Interrupted`.
The two services also refuse each other's endings: #138 refuses an attempt that is
no longer `In Progress`, and #141 refuses one it did not own. An attempt whose
recording pause is still recoverable is refused by #138 on its own authority, so
the worker adds no predicate for it.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `ASSESSMENT_TIMEOUT_WORKER_ENABLED` | `true` | Master switch. Disabled means no cycle runs and no lock is taken. |
| `ASSESSMENT_TIMEOUT_WORKER_POLL_INTERVAL_SECONDS` | `60` | Delay between cycles. Must be a positive finite number. |
| `ASSESSMENT_TIMEOUT_WORKER_BATCH_SIZE` | `25` | Batch bound passed to both services. Must be a positive integer. |
| `LOG_LEVEL` | `INFO` | Standard Python logging level. |

Invalid values fail at startup with exit code 2. No secret values are logged.

These settings are separate from the retention worker's. `RETENTION_WORKER_ENABLED`
does not enable this worker, and this worker's flag does not enable retention.

### The 60-second default is operational, not a product promise

Neither the approved PRD nor Issue #139 defines a polling interval or a guaranteed
maximum scheduler delay. The default mirrors the existing retention worker
convention and nothing more. The persisted server deadline remains authoritative:
the interval only decides how often it is checked, and no candidate-facing
behaviour depends on a particular delay.

## Duplicate-instance protection

Each cycle takes a PostgreSQL **session-level** advisory lock
(`pg_try_advisory_lock`) on a dedicated session, holds it across both service calls
and their independent commits, and releases it (`pg_advisory_unlock`) in a
`finally`.

- **Non-blocking.** A cycle that cannot take the lock skips its work instead of
  queueing behind another instance, so a busy deployment does not accumulate a
  backlog of blocked cycles.
- **Session-level, not transaction-level.** Both services commit independently
  several times per cycle. A transaction-level lock would be released at the first
  commit and leave the rest of the cycle unprotected.
- **Same connection.** Acquisition and release run on the session's own connection,
  which is what makes the release correct.
- **Crash-safe.** PostgreSQL drops a session-level advisory lock when the session
  ends, so a dropped connection or a dead process cannot leave a permanent lock
  behind.
- **No schema change.** Advisory locks are a server facility keyed by an integer.
  Nothing is created, altered, or persisted.

## Correlation

One correlation id is minted per cycle with
`app.core.correlation.new_correlation_id()` and bound for the cycle with
`app.core.correlation.bind_correlation_id()`, then reset in a `finally`.

The standard log format does not render a `ContextVar`, so every record this worker
emits carries the id explicitly in its `extra` mapping. The binding is what lets a
record emitted from inside a service be joined to the cycle by a formatter that does
read the context.

## Failure handling

- A per-attempt failure is isolated inside the service that owns it (#138 and #141
  both roll back and continue).
- A cycle-level failure is caught, logged by exception type name only, and the next
  poll runs normally. A transient database outage therefore cannot permanently
  disable scheduling.
- A release failure is logged and does not mask a cycle error. If the worker cannot
  confirm physical DBAPI connection closure, it raises a fatal cleanup error and
  exits with code 3 so process shutdown can close the socket. PostgreSQL releases
  the session-level lock after it detects the disconnected client; immediate lock
  release is not guaranteed.
- SIGTERM and SIGINT request a cooperative stop. A shutdown requested between the
  two services stops the cycle before #138 rather than starting it.

## Privacy

Logs carry counts, attempt ids, an exception type name, and the correlation id.
They never carry exception messages, tracebacks, invitation tokens, answers,
question content, options, scores, or recording data. A failure logs the type name
only, because an unexpected error can carry a query fragment or a row value.

## Verification status

The worker's own suite (`backend/tests/test_assessment_timeout_worker.py`) uses a
fake lock and in-memory SQLite. That proves the worker's *use* of the lock and its
cycle behaviour, but it is **not** PostgreSQL concurrency verification.

Real multi-instance behaviour is covered by one opt-in test in that module, which
skips unless `ASSESSMENT_TIMEOUT_TEST_POSTGRES_URL` points at a throwaway
PostgreSQL database whose name contains `test`, `tmp`, `temp`, or `disposable`. It
asserts that a second session cannot take a held lock, that the lock survives a
commit on the holding session, and that it becomes available after release.
