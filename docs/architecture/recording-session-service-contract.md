# Recording Session Management Service Contract

Status: implemented in Issue #116.
Scope: `backend/app/services/recording_session.py`.
Related: Issue #19 (ORM model), Issue #113 (schemas), Issue #112 (startup
orchestration contract), Issue #120 (startup orchestration service).

This document explains the service contract, its transaction behaviour, and its
boundaries. It does not restate the recording lifecycle; the six statuses and
their transitions are fixed by the Recording Status Contract and implemented in
`app.models.recording_metadata.RecordingStatus`. Issue #113's
`docs/architecture/recording-initialization-session-contract.md` already covers
the schema-level reasoning, and it is not duplicated here.

## What the service owns

| Concern | Owner |
| --- | --- |
| Creating `RecordingMetadata` rows for `webcam` and `screen` | This service |
| Validating and applying source status transitions | This service |
| Reusing the existing row on retry and reconnection | This service |
| Persisting the per-source recording clock | This service |
| Concluding whether both sources are ready | Issue #113 schemas (derived) |
| Moving the attempt to `In Progress` | Issue #120 |
| Recording a stop longer than 120 seconds as attempt `Interrupted` | Interruption service (FR-23) |
| Capture, upload, storage, playback, transcoding | Out of scope, undecided by the PRD |

The service never writes `AssessmentAttempt.status`, `started_at`, or
`deadline_at`. Issue #120 is the only owner of activation, and it does so only
after both sources are persisted as `Recording`.

## Operations

`initialize_source(db, request) -> RecordingSourceInitialization`

Creates the row for one source, or reuses the existing one. A new row starts
`Pending`, which is the approved meaning "metadata exists; capture has not
started". The service does not advance it further: `Starting` and `Recording` are
separate validated transitions that the startup gate must observe explicitly.

Returns the row plus a `created` flag, so a caller can distinguish a first
initialization from an idempotent retry without comparing identifiers.

`transition_source(db, attempt_id, source, target, *, media_type=None,
file_size_bytes=None, now_fn=None) -> RecordingMetadata`

Applies one approved transition to an existing row.

- A request for the status the row already holds is a no-op that returns the row
  unchanged. It does not bypass validation: a request for a *different* status
  still has to be an approved transition.
- The row must already exist. Initialization is the only operation that creates
  metadata, so a transition on an absent row raises `SourceNotInitializedError`
  rather than inventing a lifecycle that never started.
- `started_at` is written the first time a source reaches `Recording` and is never
  overwritten, so recovery from `Interrupted` keeps the original start instant.
- `ended_at` is written only on the terminal `Completed` and `Failed` statuses. An
  interruption writes neither, because the source is expected to return.
- `media_type` and `file_size_bytes` are optional and are validated through Issue
  #113's `RecordingSourceResult`, so the media-type pattern, the 100-character
  bound, and the non-negative size rule live in one place.

`get_session(db, attempt_id, session_id) -> RecordingSessionState`

A read-only projection. It takes no lock and writes nothing. `session` is present
only when both required rows exist, because Issue #113's
`RecordingSessionResponse` refuses a missing source. An incomplete session is
reported through `missing_sources` instead of a half-built response, which keeps
"one source is not ready" (both rows exist, one is not `Recording`) distinct from
"one source has no row at all" (Issue #112's `StartupSourceReadiness.MISSING`).

## Attempt eligibility

Recording metadata may be created and advanced only while the attempt is
`Not Started` or `In Progress`.

| Attempt status | Recording allowed | Basis |
| --- | --- | --- |
| `Not Started` | Yes | Initialization happens before the start gate (#110 creates the attempt at preparation, #120 activates it) |
| `In Progress` | Yes | A live attempt may have a source interrupted and recovered (FR-23, §5.3) |
| `Submitted` | No | Terminal; the attempt is over |
| `Timed Out` | No | Terminal; the server clock expired (FR-07, FR-22) |
| `Interrupted` | No | Terminal for a stop longer than 120 seconds (FR-23, DD-09) |
| `Cancelled` | No | Terminal; HR cancelled the exam (§6.2) |

Every terminal status is excluded, and the refusal is fail-closed: a missing
attempt and a terminal attempt both raise `AttemptNotEligibleError` rather than
returning a guessed row. Issue #112's `Not Startable` outcome treats the same four
statuses as states from which startup is impossible, so the two agree.

A legitimate source update is never refused merely because the attempt is already
`In Progress`. That is the distinction Issue #116 requires between initial
initialization and later source-status updates.

## Transactions and concurrency

The caller owns the transaction. The service flushes but never commits and never
rolls back the caller's transaction, matching Issue #110's preparation service.

Every mutating operation takes `SELECT ... FOR UPDATE` on the attempt row before
reading or writing source metadata. That lock serializes concurrent
initialization and status updates for one attempt on PostgreSQL, so two callers
cannot both observe "no row" and both insert.

The insert runs inside a SAVEPOINT. If a concurrent caller wins the
`uq_recording_metadata_attempt_source` race, the savepoint is rolled back, the
winner is re-read, and that row is returned. The caller's transaction stays
usable and no partial session state survives.

Lock order: Issue #112 establishes exam -> invitation -> attempt for later
lifecycle work. This service takes only the attempt lock, which is the last step
of that order, so it cannot deadlock against a caller that already holds the
earlier locks.

SQLite ignores `FOR UPDATE` and commits a released SAVEPOINT on its own.
Concurrency and rollback are therefore proved only by
`backend/tests/test_recording_session_service_postgres.py`, which runs the real
Alembic chain against a disposable PostgreSQL database.
`backend/tests/test_recording_session_service.py` proves the logic, the lifecycle,
the idempotency policy, and the eligibility refusals on SQLite and claims no more.

## Failure representation

`RecordingMetadata` has no failure-reason column, and Issue #113 deliberately
declined to add one: a free-text reason would be a second, unapproved failure
vocabulary and a place for internal detail to leak. Source-specific failure is
therefore the terminal `Failed` status on that source's row.

No column, migration, or `AttemptEvent` type was added by this issue. If a later
issue needs a structured failure reason, that is a database design decision
requiring its own review, not something this service can absorb silently.

## Boundaries

- **Issue #112** defines the readiness rule and the startup outcomes. This service
  supplies the persisted per-source status that rule is derived from. It does not
  restate the rule and does not import the startup contract.
- **Issue #120** owns orchestration: it resolves the attempt, concludes readiness,
  calls initialization, and performs the `In Progress` transition. Nothing here
  transitions an attempt.
- **Issue #113** owns the request and response shapes. This service consumes them
  and adds no parallel vocabulary.

## Unresolved product decisions

Recorded rather than silently resolved. These were already open in Issue #112 and
are not decided by this service.

1. **Teardown of a partially initialized startup.** When one source reaches
   `Recording` and the other fails, the PRD makes the start impossible (FR-14,
   FR-16) but does not say whether the working source is torn down, left
   `Recording` for a retry, or moved to `Failed`. This service reports the partial
   state accurately and leaves both rows as they are.
2. **Whether a partial failure consumes the invitation's one attempt.** Issue #110
   creates the attempt at preparation, so a startup that fails on recording leaves
   a `Not Started` attempt behind. Whether repeated recording failures should
   eventually refuse the candidate is not specified.
3. **The attempt status for a recording failure before activation.** The PRD's
   `Interrupted` is defined for a stop during a running attempt (FR-23). A failure
   *before* activation is not that case. This service leaves the attempt untouched,
   and no approved `AttemptEvent` type names a startup recording failure.
4. **Whether `Resumed` re-checks recording readiness.** §5.3 allows re-entry while
   `In Progress` without saying whether a re-entering candidate whose camera is
   now unavailable should be blocked. This service permits source updates on an
   `In Progress` attempt, which is the literal reading, and flags the decision.
