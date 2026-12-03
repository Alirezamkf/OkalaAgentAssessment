# Recording Initialization and Session Contract

Issue #113. Status: contract defined; no service implemented.

This document describes the schemas in
`backend/app/schemas/recording_session.py` and their tests in
`backend/tests/test_recording_session_schemas.py`. It records what the contract
decides, what it deliberately leaves to later issues, and the two discrepancies
found while defining it.

## Purpose and boundaries

The contract defines the shape of two things:

1. **Recording initialization** — the request to initialize one recording source
   within a logical session, and the result of doing so.
2. **The recording session** — the aggregate of the two required sources for one
   assessment attempt, including an explicit partial-initialization state.

It defines shapes only. It performs no capture, opens no transaction, takes no
lock, writes no `RecordingMetadata` row, transitions no status, selects no
storage provider, and exposes no endpoint.

| Concern | Owner |
| --- | --- |
| Recording status vocabulary and transitions | Issue #19, `app/models/recording_metadata.py` |
| Attempt preparation | Issue #110, `app/services/candidate_assessment_attempt_preparation.py` |
| Startup orchestration contract and readiness rule | Issue #112, `app/schemas/assessment_startup_orchestration.py` |
| **Recording initialization and session schemas** | **Issue #113, this contract** |
| Persisting recording rows and advancing status | Later issue (recording initialization service) |
| Interruption and recovery | Later issue |
| Startup orchestration service | Issue #120 |
| Browser capture (`MediaRecorder`), upload, storage | Out of scope, undecided by the PRD |

## The two required sources

Exactly two sources exist: `webcam` and `screen`.

- FR-14 (page 7) makes working camera **and** screen sharing jointly necessary
  for a start; without both, the start is not possible.
- FR-18 (page 8) records the camera stream and the screen stream **separately**,
  from the moment of start until the final state. That is why this contract
  models two independent sources rather than one recording.
- DD-08 (page 16) and FR-14 state that microphone consent and capture are **not**
  requested. `microphone` is not a member of `RecordingSource`, so it cannot be
  represented at all — it is refused as an invalid enum value rather than
  filtered later as an unknown string.

The values match `RecordingMetadata.source` and the
`ck_recording_metadata_source_allowed` constraint exactly; a test asserts that
agreement so a third source would have to be added to the migration first.

## The six approved statuses and their transitions

The status vocabulary is **not** redefined here. `RecordingSourceResult.status`
is typed as the ORM's `RecordingStatus`, so the six approved values are the only
representable ones:

| Status | Meaning |
| --- | --- |
| `Pending` | Metadata exists; capture has not started. |
| `Starting` | Capture startup is in progress. |
| `Recording` | Capture is active. |
| `Interrupted` | This individual source is temporarily unavailable. |
| `Failed` | This source has irrecoverably failed for this recording attempt. |
| `Completed` | Capture for this source ended successfully. |

Allowed transitions, enforced by `RecordingStatus.can_transition_to`:

```
Pending     -> Starting
Starting    -> Recording | Failed
Recording   -> Interrupted | Completed | Failed
Interrupted -> Recording | Completed | Failed
Failed      -> (terminal)
Completed   -> (terminal)
```

Every other transition is rejected. The backend is authoritative for validating
and persisting transitions; this contract only carries the resulting status.

### The three-way outcome is a projection, not a second lifecycle

`RecordingInitializationOutcome` classifies a status as `Pending`, `Initialized`,
or `Failed`. It is **derived** from `status` and is never supplied
independently, so the two cannot contradict each other:

| Status | Outcome |
| --- | --- |
| `Pending` | `Pending` |
| `Starting`, `Recording`, `Interrupted`, `Completed` | `Initialized` |
| `Failed` | `Failed` |

`Interrupted` and `Completed` are *initialized but not ready*. That distinction is
what the startup gate needs: a source that already finished is not capturing, and
an interrupted source must return to `Recording` before startup may proceed.

## Per-source versus aggregate readiness

Readiness is derived, never asserted, at both levels.

**Per source** — `RecordingSourceResult.is_ready` is true only for a persisted
`Recording` status. `Completed` is **not** ready for starting a new assessment,
and neither is `Interrupted`, `Starting`, or `Pending`. A missing row is not
representable in a per-source result at all; Issue #112 models that case as
`StartupSourceReadiness.MISSING`.

**Per session** — `RecordingSessionResponse.ready` is true only when **both**
sources are `Recording`. A session with one `Recording` source is never reported
as ready: FR-14 (page 7) makes both necessary, and reporting a one-source session
as ready would let the startup gate pass on a session the PRD calls impossible.

## Partial initialization

`RecordingSessionResponse.partially_initialized` is true when **exactly one**
source is ready and the other is not. That is the explicit partial state Issue
#113 requires: one source succeeded, the other did not, and the session must not
be presented as complete.

| Webcam | Screen | `ready` | `partially_initialized` | `failed_sources` |
| --- | --- | --- | --- | --- |
| `Recording` | `Recording` | true | false | — |
| `Recording` | `Failed` | false | true | `screen` |
| `Failed` | `Recording` | false | true | `webcam` |
| `Pending` | `Pending` | false | false | — |
| `Failed` | `Failed` | false | false | `webcam`, `screen` |
| `Interrupted` | `Recording` | false | true | — |
| `Completed` | `Completed` | false | false | — |

A session where neither source is ready is not partial — it is simply not
initialized. `failed_sources` and `not_ready_sources` are ordered by the approved
source order (`webcam`, then `screen`) rather than by the order the caller
supplied, so the values are stable and directly comparable with Issue #112's
`StartupInput.not_ready_sources`.

## The logical session identifier

`session_id` is a UUID that correlates the two per-source results of one
initialization exchange. **It is not persisted.**

The existing ORM has no recording-session table and no session column. One attempt
has at most one `RecordingMetadata` row per source, keyed by
`uq_recording_metadata_attempt_source`. Adding a table or column would be a
migration, and this issue is schema work, so none was added.

Consequences, all deliberate:

- `session_id` is not a foreign key and nothing in the contract asserts that a
  session row exists.
- It is not looked up, joined, or validated against the database.
- Two initialization calls for the same attempt may carry different session ids;
  the attempt id, not the session id, is the durable link.
- A test asserts that `RecordingMetadata` has no `session_id` column and that no
  `recording_session` table exists, so the non-persistence is checked rather than
  assumed.

If a later issue decides a persisted session entity is required, that decision
needs its own migration and review, and this identifier can be promoted to it
without changing the shape of these results.

## Privacy and storage-provider restrictions

`RecordingMetadata` carries `storage_reference`, and that column is exactly what
must not cross this boundary: it is the private location of a candidate's
recording. The contract therefore exposes only operational metadata — status,
timestamps, media type, and size — and never:

- the storage reference, a provider name, a bucket, or a credential;
- a private path or URL of any kind;
- the invitation token or its digest;
- the candidate id, `candidate_code`, or any contact value;
- the media bytes;
- a free-text failure reason.

The PRD leaves the storage provider undecided, so no provider detail may be baked
into a contract. `RecordingInitializationRequest` and `RecordingSourceResult` both
reject unknown fields, which refuses a smuggled `storage_reference`,
`storage_provider`, `bucket`, `credential`, or `token` without naming any of them
in the contract.

`media_type` is the only free-text field, and it is validated as a media type
(`type/subtype`, optionally with `;` parameters such as
`video/webm;codecs=vp9`) rather than accepted as an arbitrary string. That is what
keeps a storage path out of it: `/var/recordings/17/webcam.webm`,
`C:\recordings\17.webm`, and `s3://bucket/key` all fail validation. The value is
also bounded to the column's 100 characters.

There is no free-text failure message. A failure is expressed by the approved
`Failed` status, which is the vocabulary the Recording Status Contract fixes; a
free-text reason would be a second, unapproved failure vocabulary and a place for
internal detail to leak.

## Boundary with Issue #112 and Issue #120

Issue #112 defines the startup orchestration contract and its readiness rule:
both required sources must independently be persisted as `Recording` before the
attempt may move to `In Progress`. This contract supplies the per-source status
that rule is derived from and does **not** restate the rule.

The two modules stay decoupled on purpose. `recording_session` does not import
`assessment_startup_orchestration`, because the recording domain does not depend
on the startup contract. The mapping is total in the other direction —
`StartupSourceReadiness.from_recording_status` accepts a `RecordingStatus` or its
absence — and the agreement is proven by test:

- for every one of the six statuses, `RecordingSourceResult.is_ready` equals
  `StartupSourceReadiness.from_recording_status(status).is_ready`;
- for a set of source pairs, `RecordingSessionResponse.ready` equals
  `StartupInput.all_sources_ready`, and `not_ready_sources` matches;
- a test asserts the module does not import the startup contract, so the
  decoupling cannot be undone silently.

Issue #120 owns the orchestration service: it resolves the attempt, concludes
readiness from persisted rows, calls initialization, and performs the transition.
Nothing here transitions an attempt, and no readiness value here is accepted from
a client — FR-16 (page 8) makes readiness a server-side conclusion.

The startup contract's boundary section already specifies what #113 must supply:
an initialization operation per source producing a persisted row, a
representation that can express partial initialization, no microphone, and no
storage credentials or private paths. This contract supplies the schemas for all
four; the persisting operation itself remains a later issue.

## Interruption does not change the attempt status

A source interruption is recorded on that source's `RecordingMetadata.status` as
`Interrupted`, and where the PRD requires it as an `AttemptEvent`
(`CameraStopped`, `ScreenShareStopped`, `RecordingGap`). It does **not**
automatically change `AssessmentAttempt.status`.

Only a stop longer than 120 seconds marks the attempt `Interrupted` (FR-23,
page 8; DD-09, page 16). A shorter stop is recorded as a gap and added to the
deadline. This contract introduces no recording-specific attempt status, and a
test asserts that `AttemptStatus` still has exactly its six approved values.

## What this issue deliberately does not implement

- Browser `MediaRecorder`, camera or screen capture.
- Recording upload, streaming, or storage provider selection.
- Storage credentials or storage infrastructure.
- The recording initialization service (persisting rows, advancing status).
- The recording lifecycle management service.
- The interruption or recovery service.
- Assessment startup orchestration (Issue #120).
- Candidate-facing API endpoints or any frontend change.
- Database migrations, ORM changes, or a recording-session table.
- Microphone capture or consent.

## Discrepancies found and reported, not repaired

### 1. The ORM declares a status check constraint the migration never creates

`RecordingMetadata` declares `status` as `SAEnum(RecordingStatus,
native_enum=False, validate_strings=True, ...)` plus a
`ck_recording_metadata_status_allowed` check constraint listing the six approved
values. The migration that creates the table,
`20261120_0710_replace_question_bank_with_templates.py` (lines 274–291), creates
`status` as a plain `sa.String(length=50)` and creates **no** status check
constraint and **no** `recording_status` enum type.

This was first reported under Issue #112 and is still open. It now matters more
than it did: the ORM and the database disagree outright, so a PostgreSQL
deployment accepts any string up to 50 characters in `recording_metadata.status`
while the ORM believes the six values are enforced. SQLite tests pass because
`RecordingMetadata.__table__.create()` builds the table from the ORM, which
includes the constraint.

This contract does not depend on the database constraint for its own guarantees —
the schema types the field as the enum, so an unapproved value cannot enter
through this boundary. But the database is the last line of defence and it is
missing. **This needs its own issue and its own migration.** It was not fixed
here: adding the constraint is a migration, and this issue is explicitly schema
work with no migrations.

### 2. `RecordingMetadata.source` is an unconstrained `String(50)` in the ORM

`source` is declared `Mapped[str] = mapped_column(String(50), nullable=False)`
rather than an enum, so the ORM does not restrict it; only the
`ck_recording_metadata_source_allowed` check constraint does, and that constraint
*is* created by the migration. The schema therefore types `source` as
`RecordingSource` to close the gap at the boundary. No ORM change was made.

## Product decisions left open

These are recorded, not resolved. None of them blocks this contract, and none
was decided unilaterally.

1. **Teardown of the successful source on partial failure.** When the webcam
   reaches `Recording` and the screen fails, this contract reports the partial
   state faithfully but does not say whether the webcam capture must be stopped,
   left running, or finalized as `Completed`. The PRD does not say, and the
   decision belongs to the initialization service.
2. **Whether a partial failure consumes the invitation's single attempt.** One
   attempt per invitation is enforced by
   `uq_assessment_attempts_invitation_id`. If initialization fails after the
   attempt row exists, the PRD does not say whether the candidate may retry on
   the same attempt or has lost it.
3. **Attempt status for a pre-activation recording failure.** A failure before
   the attempt reaches `In Progress` leaves it `Not Started`, which this contract
   supports. Whether an `AttemptEvent` should be recorded for it is undecided:
   the approved event list has no event type for "recording initialization
   failed", and inventing one is not this issue's call.
4. **Retry semantics for a `Failed` source.** `Failed` is terminal in the
   approved contract, so a failed source cannot return to `Recording`. Whether a
   candidate may start a new recording for the same source, and under what status,
   is undecided.
5. **Whether the session id should eventually be persisted.** See the section
   above; this contract treats it as a logical correlation identifier only.

## Tests

`backend/tests/test_recording_session_schemas.py` covers the contract without a
database: valid and invalid sources, identifier rules, all six statuses, the
derived outcome and readiness for every status, the explicit partial state in both
directions, duplicate and missing sources, unknown and sensitive fields, media
type and path rejection, serialization privacy, the ORM as the single source of
truth, and agreement with Issue #112's readiness gate.

`backend/tests/test_recording_metadata.py` and
`backend/tests/test_assessment_startup_orchestration_contract.py` are run
unchanged to detect regressions. No existing test was weakened.
