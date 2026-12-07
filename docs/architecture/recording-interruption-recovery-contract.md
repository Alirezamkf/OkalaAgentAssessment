# Recording Interruption and Recovery Contract (Issue #140)

Status: implemented by `backend/app/services/recording_interruption.py`.
No schema change. No migration. No new enum value. No API endpoint.

## 1. The budget

The recovery limit is **120 seconds cumulatively across the entire attempt**, not
120 seconds per incident and not 120 seconds per source.

- Elapsed time counts whenever at least one of Internet, webcam, or screen
  sharing is unavailable.
- All outage periods accumulate across the whole attempt, including separate
  incidents and after candidate re-entry.
- Overlapping outages count once: the budget measures the **union** of paused
  intervals, not the sum of per-source durations.
- The attempt becomes `Interrupted` only when the cumulative union **exceeds**
  120 seconds. Exactly 120 seconds is within budget.

`exceeds_budget()` is the single predicate for this rule, and it is strict:
`union > 120`. It is tested from both sides (120 stays `In Progress`, 121
interrupts).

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

## 3. Union merge

`_merge_spans()` sorts intervals by `(start, end)` and extends the current span
while `next.start <= current.end`. Three simultaneous outages therefore collapse
into one span and their shared seconds are counted once.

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
- Recovery-window expiration and final termination are not handled by this
  service, so no other transition is performed. Those belong to Issue #141.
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

## 7. Deadline extension

The deadline is extended by the **union** of the incident that just closed, and
only when that recovery leaves every required signal available (the issue defines
the incident as recovered only then).

Extending by the merged span rather than by the individual source's duration is
what prevents a duplicate extension when two sources overlapped. Sequential
incidents each extend once; overlapping ones extend once in total.

### Incident boundary: strict overlap

Two intervals belong to the same incident when they **strictly overlap**:
`start < other_end and end > other_start`. Touching intervals, where one ends at
exactly the instant the next begins, are **two incidents**, not one. No instant is
covered twice at a touch, so each pause owes its own extension.

The budget uses the opposite boundary on purpose. `cumulative_union_seconds()`
merges touching spans, because the budget measures wall time during which at least
one signal was down, and a hand-off from one outage to the next is continuous
downtime. The two boundaries answer different questions and must not be unified.

Worked example: webcam down 60 s and recovers, then screen down at that same
instant for 30 s. The budget is 90 s (one continuous span). The extension is
60 + 30 = 90 s, not 150 s.

`extend_deadline_for_recording_gap()` from the startup-orchestration schema is
deliberately not reused: it refuses a gap over 120 seconds, which is precisely
the case this service must handle.

## 8. Concurrency

Every mutating operation takes `SELECT ... FOR UPDATE` on the `AssessmentAttempt`
row before reading or writing, matching `recording_session.py`. The attempt row
is the last step of Issue #112's exam -> invitation -> attempt lock order, so this
cannot deadlock against a caller holding the earlier locks.

The lock is what makes a repeated recovery request safe: the second caller
blocks, then re-reads the event log and sees the recovery already recorded.

SQLite ignores `FOR UPDATE`, so the SQLite suite proves the logic and the
idempotency rules. True concurrent serialization would need a PostgreSQL suite,
which is out of scope for this issue.

## 9. Transaction ownership

The caller owns the transaction. The service flushes but never commits and never
rolls back, matching Issue #110 and Issue #116.

## 10. Answers

Candidate answers are never read and never written. The service touches only
`assessment_attempts`, `attempt_events`, and `recording_metadata`. The SQLite
suite asserts that a saved answer is byte-identical after an interruption that
crosses the budget, and that no answer row is created or deleted.

## 11. Out of scope (Issue #141 and others)

- Periodic/background detection of an expired budget.
- The final expired-interruption batch transition.
- Any API endpoint, including the heartbeat endpoint from Issue #247.
- Frontend recovery UI and candidate notification delivery.
- Browser recording capture and media-segment assembly.
