# Recording Interruption and Recovery Contract (Issue #140, corrected by Issue #313)

## Current candidate re-entry integration

On a `Resumed` re-entry, the Frontend restores the persisted question/answer and
Backend deadline, then asks the candidate to re-establish recording streams.
It does not prepare or start the assessment again. Heartbeat and recording
recovery must grant interaction before the exam resumes. If the Equipment
countdown expires, invitation validation decides whether the attempt is
`Expired`/terminal; if it is still `In Progress`, the countdown is recalculated
from the Backend deadline and recovery remains available. The timeout worker
continues to run at its configured 60-second default. This describes current
integration; the Issue #139 historical scope statement below is unchanged.

Status: implemented by `backend/app/services/recording_interruption.py`.
No schema change. No migration. No new enum value. No API endpoint.

## 1. The budget

The recovery limit is **120 seconds cumulatively across the entire attempt**,
not 120 seconds per incident and not 120 seconds per source.

- Only **webcam** and **screen sharing** consume the budget. They share one
  attempt-wide allowance.
- Internet connectivity outages are **excluded** from the budget entirely. They
  never pause the timer, never extend the deadline, never consume the allowance,
  and cannot cause `Interrupted`.
- All recording outage periods accumulate across the whole attempt, including
  separate incidents, source hand-offs, and after candidate re-entry.
- Overlapping **and touching** recording outages count once: the budget measures
  the **union** of paused intervals, not the sum of per-source durations.
- The attempt becomes `Interrupted` only when the cumulative union **exceeds**
  120 seconds. Exactly 120 seconds is within budget.

`exceeds_budget()` is the single predicate for this rule, and it is strict:
`union > 120`. It is tested from both sides (120 stays `In Progress`, 121
interrupts).

### Source of the 120-second figure

FR-23 (page 8) states the **120-second** recovery allowance. That is the whole
rule: 120 seconds cumulative across the attempt, shared by webcam and
screen-sharing recording interruptions, with Internet outages excluded. No
supplemental figure applies, and no approval status beyond the PRD is asserted
here.

## 2. Representation using existing fields

Only `AttemptEvent` and `RecordingMetadata` are used. The approved event mapping:

| Moment | `event_type` | `duration_seconds` | `event_metadata` |
| --- | --- | --- | --- |
| Internet lost | `NetworkDisconnected` | `NULL` | `{"source": "internet"}` |
| Internet back | `NetworkRestored` | `NULL` | `{"source": "internet"}` |
| Webcam lost | `CameraStopped` | `NULL` | `{"source": "webcam"}` |
| Screen lost | `ScreenShareStopped` | `NULL` | `{"source": "screen"}` |
| Source recovered | `RecordingGap` | measured whole seconds | `{"source": ...}` |

`occurred_at` is always a server instant. The measured gap lives in the typed
`duration_seconds` column, never only in JSON: `NULL` means "not measurable",
`0` is a real measured zero, and a negative value is refused by
`ck_attempt_events_duration_seconds_non_negative`.

Webcam and screen both use `RecordingGap`, so the `source` metadata key is what
distinguishes them. No new event type is invented.

### Internet is connectivity telemetry only

`NetworkDisconnected` / `NetworkRestored` remain recorded because Section 8
(page 11) requires them: network loss preserves saved answers and restoration
permits continuation of the same attempt. They are **not** a timer pause and
**not** a recovery interval.

## 3. Union merge

`_merge_spans()` sorts intervals by `(start, end)` and extends the current span
while `next.start <= current.end`. Webcam and screen outages that overlap or touch
therefore collapse into one span and their shared seconds are counted once.

`cumulative_union_seconds()` filters to recording sources before merging, so an
Internet interval can never enter the budget.

Event pairing is ordered by `occurred_at, id`. The `id` tie-break is required:
`occurred_at` alone is not a total order, so two events sharing a timestamp could
otherwise pair differently between calls.

An open interval (start with no recovery) is closed at "now" for budget purposes
but is never persisted as closed. That is what makes the threshold reachable
while a source is still down: at 121 seconds of a live outage the attempt is
already over budget, without waiting for a recovery event that may never arrive.

## 4. Persistence across re-entry and restart

The cumulative figure is a pure function of the persisted event log, recomputed
on every call. There is no counter to reset and no cache to invalidate. Re-entry,
page reload, a fresh process, or a repeated recovery request all read the same
rows and derive the same total. A reset would require deleting events, and this
service never deletes.

## 5. Recording status coordination (Issue #113 / Issue #116)

Interruption is represented in the recording status exactly once, using the
approved six values and approved transitions:

| Event | Transition |
| --- | --- |
| Source becomes unavailable | `Recording -> Interrupted` |
| Successful recovery | `Interrupted -> Recording` |
| Repeated loss report | none (already `Interrupted`) |
| Repeated recovery report | none (already `Recording`) |

- No additional status value is introduced.
- There is no second status dimension: the budget lives in the event log, not on
  `RecordingMetadata`.
- Recovery-window expiration detection and the final termination batch are not
  handled by this service, so no other transition is performed. Those belong to
  Issue #141. The attempt-level `Interrupted` transition for an exceeded budget is
  separate from these per-source transitions and is described in section 9.
- A repeated loss report cannot open a second interval, and a repeated recovery
  report cannot write a second `RecordingGap`, so neither can produce an invalid
  or duplicate transition.

Internet is a required readiness signal but is **not** a recording source. It is
tracked in the event log only. `RecordingMetadata` keeps exactly the two sources
`webcam` and `screen`, and `microphone` is not representable (DD-08).

## 6. One metadata row per source

The existing row is updated in place. No interruption, reconnection, or recovery
creates a second row, so `uq_recording_metadata_attempt_source` is never
approached. Media-segment handling is explicitly outside this service.

## 7. Timer pause and deadline extension

The assessment timer is paused while **at least one recording source** is
unavailable. Recovery of one source closes only that source's outage; the attempt
stays paused until both required recording sources are healthy. An open Internet
outage does not hold the pause or the extension back.

When the pause ends, the deadline is extended by the **union of the whole
recording pause**, with overlapping and touching intervals merged, applied so the
deadline equals the base deadline plus that union **exactly once**.

### Why the deadline is recomputed, not incremented

Incrementing at each "all sources healthy" recovery cannot deliver "exactly once"
for every ordering:

- **Hand-off, no healthy instant.** Webcam recovers at the same instant screen
  drops. No source is healthy, so nothing is paid then; when screen later
  recovers the union already contains both intervals, so one increment is correct.
- **Hand-off with a healthy instant.** Webcam recovers first and screen drops a
  moment later. The first recovery sees a healthy pair and pays the webcam
  interval; the second recovery pays a union that still contains that same
  interval, extending it twice.

The extension is therefore expressed as an absolute value derived from persisted
state. The base deadline is derived from `started_at` plus the exam duration, and
only falls back to removing the pause already reflected in the current deadline
when that derivation is unavailable. Because the target is absolute either way,
the operation is idempotent: repeating it, or running it after any ordering of
recoveries, converges on the same instant rather than compounding.

`started_at` plus the exam duration is Section 5.3's definition of the initial
deadline, and this service is the only writer of `deadline_at` after the attempt
starts. The arithmetic is **not** delegated: `_base_deadline()` computes
`started_at + timedelta(minutes=exam.duration_minutes)` inline, restating the
startup contract's `derive_deadline()` instead of importing it. The two are
independent copies of one rule, so they must be kept aligned with the startup
orchestration contract by hand; nothing in the code enforces the agreement.

**Overwrite risk, and why it is bounded.** The base is derived rather than read, so
a persisted deadline that disagrees with `started_at + exam.duration_minutes` is
replaced by the derived value plus the pause. That is safe today because the
derivation is the only rule that ever writes the initial deadline: Issue #120
activation sets it with `derive_deadline()`, and no service sets a
non-derived deadline for an `In Progress` attempt. The one place a deadline is
cleared is Issue #85's `INCONSISTENT_ATTEMPT` path, which clears it on a
`Not Started` attempt and never reaches this service.

Two guards keep it from ever shortening an attempt: the recompute is skipped when
`deadline_at` is `None`, and it returns without writing when the target is not
later than the current deadline. So the only reachable effect is moving the
deadline out, by the pause union, at most once per convergence.

If a future issue introduces a manually overridden or extended deadline, this
derivation must be revisited: it would re-base that override. That is recorded
here as the condition under which this reasoning expires.

Worked example: webcam down 60 s and recovers, then screen down at that same
instant for 30 s. The budget is 90 s (one continuous span) and the extension is
90 s, not 150 s.

`extend_deadline_for_recording_gap()` from the startup-orchestration schema is
deliberately not reused: it refuses a gap over 120 seconds, which is precisely the
case this service must handle. `derive_deadline()` has no such limit, so its rule
is the one restated inline here rather than called.

## 8. Consumers and write gating

`InterruptionState.open_sources` and `InterruptionState.recording_paused` report
**recording** outages only. `open_connectivity_sources` reports an open Internet
outage separately, for observability.

Candidate answer auto-save (Issue #128) and next-question navigation (Issue #130)
gate on `recording_paused`, never on an open Internet event. A request that has
reached the backend proves the client is currently connected, so a still-open
historical `NetworkDisconnected` event must not block that request after
reconnection. While the client is genuinely offline it cannot deliver a request at
all, and already server-persisted answers remain preserved (FR-19, FR-23,
Section 8).

The candidate API refusal paths (`backend/app/api/v1/candidates.py`) describe the
pause as a webcam or screen-sharing interruption and keep the existing generic,
privacy-safe response contract.

## 9. Timeout coordination (Issue #137 / #141)

A paused attempt must not be timed out against a deadline that has not yet been
credited. `process_attempt_timeout` therefore refuses to time out an attempt whose
recording sources are currently unavailable, reporting it as not reached and
leaving it untouched. Ordinary timeout processing resumes against the corrected
deadline once recording recovers.

The transition to `Interrupted` for an attempt-wide recording budget that has been
exceeded is owned by this service's synchronous reports, through one predicate
(`_apply_budget`), and by the expired-recording processor (Issue #141) for the
crossing that no request observes. The timeout service never performs it.

There is one writer of the status and no competing path. A crossing caused by
elapsed time has no event of its own, so the loss report evaluated the budget
while the union was still within it; the next report to arrive observes the
crossing and applies the transition. That is why a recovery report received after
the budget was exceeded is the first observer rather than a second authority: it
applies `_apply_budget` and returns `Budget Exhausted`, resuming nothing and
extending nothing.

Such a report must not return the attempt to `In Progress` or make it resumable.
Once the status is terminal, `_lock_running_attempt` refuses every further report,
so the terminal state is preserved and no deadline is extended for time after the
attempt became terminal.

## 9a. The terminal timestamp (FR-26, Section 6.2)

FR-26 (page 9) requires server-side start and end timestamps, and Section 6.2
(page 6) makes `Interrupted` a terminal status. `_apply_budget` therefore stamps
the existing `assessment_attempts.completed_at` column with the same server
instant the budget decision was made with. No column, table, index, constraint, or
migration is added, and no client-supplied time is ever used.

The stamp is written on the transition itself and nowhere else:

- only an `In Progress` attempt is transitioned, so `Interrupted` is the
  idempotent repeat and every other status is a different ending this rule must
  not overwrite;
- a retry -- a repeated batch, a late report, or a concurrent duplicate -- cannot
  move an ending that has already been recorded;
- a terminal row whose `completed_at` is `NULL` is not backfilled, because
  inventing an instant would fabricate a time the record never held. That matches
  the timeout service's refusal for the same shape.

Because `_apply_budget` is the single transition authority, both the synchronous
reports and the Issue #141 batch get the stamp from one place. Issue #141 adds no
timestamp writer of its own, and the batch commits the transition before scoring
is invoked, so scoring can only ever run against a durable ending.

## 10. Concurrency

Every mutating operation takes `SELECT ... FOR UPDATE` on the `AssessmentAttempt`
row before reading or writing, matching `recording_session.py`. The attempt row
is the last step of Issue #112's exam -> invitation -> attempt lock order, so this
cannot deadlock against a caller holding the earlier locks.

The lock is what makes a repeated recovery request safe: the second caller
blocks, then re-reads the event log and sees the recovery already recorded.

SQLite ignores `FOR UPDATE`, so the SQLite suite proves the logic and the
idempotency rules. True concurrent serialization would need a PostgreSQL suite,
which is out of scope for this issue.

## 11. Transaction ownership

The caller owns the transaction. The service flushes but never commits and never
rolls back, matching Issue #110 and Issue #116.

## 12. Answers

Candidate answers are never read and never written. The service touches only
`assessment_attempts`, `attempt_events`, and `recording_metadata`. The SQLite
suite asserts that a saved answer is byte-identical after an interruption that
crosses the budget, and that no answer row is created or deleted.

## 13. Out of scope (Issue #139 and others)

- Scheduling, lifecycle integration, and polling configuration for the expired
  interruption batch. Issue #139 owns those, and the required order is #141 first,
  then #138. `expired_recording_interruption.py` is a callable bounded batch and
  starts no loop of its own.
- Any API endpoint, including the heartbeat endpoint from Issue #247.
- Frontend recovery UI and candidate notification delivery.
- Browser recording capture and media-segment assembly.
