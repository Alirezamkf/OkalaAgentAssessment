# Assessment Startup Orchestration Contract

## Purpose and scope

This document defines the internal contract for coordinating assessment startup:
the operations, their ownership, their order, and the consistency rules a later
implementation must satisfy.

It defines a contract only. No orchestration service, transaction, lock, recording
provider, or state transition is implemented here. The machine-checkable half of
this contract lives in
`backend/app/schemas/assessment_startup_orchestration.py`; this document is the
half that states intent, sequencing, and the decisions that are still open.

The PRD is authoritative. Where this document and the PRD disagree, the PRD wins
and this document is wrong.

- PRD: `okala-exam.pdf`, version 1.0, 19 pages.
- Verified SHA-256: `0CF3A001D5740BAE44B907027B23122E96E23BF648479F559B4C5A0F1DE02D20`.

## References

- Issue #109: candidate assessment-start schemas,
  `backend/app/schemas/candidate_assessment_start.py`
- Issue #110: attempt preparation service,
  `backend/app/services/candidate_assessment_attempt_preparation.py`
- Issue #113: recording initialization and session schemas (the consumer of the
  recording boundary defined here; not implemented yet)
- Issue #85: invitation validation service,
  `backend/app/services/invitation_validation.py`
- `backend/app/models/assessment_attempt.py`, `backend/app/models/recording_metadata.py`,
  `backend/app/models/attempt_event.py`, `backend/app/models/exam.py`
- `docs/database/erd.md`

## PRD requirements applied

| Requirement | Page | What it fixes for this contract |
| --- | --- | --- |
| §5.2 steps 5–6 | 4 | Camera and screen sharing are granted, then the server timer, both recordings, and the first question become active together |
| §5.2 step 4 | 4 | Consent is given once, before recording; the attempt stays `Not Started` while recording is stopped |
| §5.3 | 5 | `Not Started` → `In Progress` only inside the link window; the per-attempt server deadline is authoritative; the deadline is server start plus duration; re-entry does not reset the remaining time; one active session per link |
| §6.2 | 5 | `In Progress` means started and not yet past the deadline |
| FR-04 | 6 | Duration is 25 minutes by default, changeable only within 20–25 minutes, before publication |
| FR-08 | 7 | The same 20–25 minute bound; publication is refused outside it |
| FR-10 | 7 | Outside the link window no new attempt starts and nothing is sent |
| FR-13 | 7 | No question, option, question image, or answer key before a valid transition to `In Progress` |
| FR-14 | 7 | Without working camera and screen sharing the start is impossible; the failure is recorded; microphone is not requested |
| FR-16 | 8 | The Start button is inactive unless browser, window, identity, consent, camera, and screen sharing are all established |
| FR-17 | 8 | Remaining time comes from the server deadline; the local timer is display-only |
| FR-23 | 8 | A camera or screen stop over 120 seconds marks the attempt `Interrupted` with incomplete recording; a gap of 120 seconds or less is recorded and added to the deadline |
| §8 | 11 | `CameraStopped`, `ScreenShareStopped`, `RecordingGap`, `Reentered`, `ConcurrentSessionBlocked` are the approved event types this contract references |
| §9 | 12 | One uniform message for an invalid link; a start without camera or screen sharing is announced as impossible; a second concurrent session is not allowed |
| DD-05 | 16 | Only entering through the exam link starts an attempt, and the start is server-timed |
| DD-09 | 16 | The 120-second recording-gap tolerance |
| DD-25 | 17 | The server clock is the reference for the deadline |
| NFR-08 | 13 | The full link token never reaches support logs |
| NFR-10 | 13 | English status names live in data and reports only |

## Verified implementation state

Inspected at the branch base commit, not assumed from issue text.

| Item | Verified state |
| --- | --- |
| `AttemptStatus` | Six values: `Not Started`, `In Progress`, `Submitted`, `Timed Out`, `Interrupted`, `Cancelled` |
| `AssessmentAttempt.started_at`, `deadline_at` | Both nullable; a `Not Started` attempt legitimately has neither |
| `AssessmentAttempt` uniqueness | `uq_assessment_attempts_invitation_id` — at most one attempt per invitation |
| `RecordingStatus` | Six values: `Pending`, `Starting`, `Recording`, `Interrupted`, `Failed`, `Completed`, with `can_transition_to` matching the approved transitions exactly |
| `RecordingMetadata` uniqueness | `uq_recording_metadata_attempt_source` — at most one row per attempt per source |
| `RecordingMetadata.source` | `ck_recording_metadata_source_allowed` permits only `webcam` and `screen` |
| `AttemptEventType` | 12 values: the 11 PRD types plus `TabVisible` (Issue #18) |
| `Exam.duration_minutes` | `ck_exams_duration_minutes_range` enforces 20–25, default 25 |
| Issue #109 | `CandidateAssessmentStartResponse` is `In Progress`-only, with `started_at` and `deadline_at` both required and timezone-aware |
| Issue #110 | Prepares or reuses one `Not Started` attempt with no clock; never transitions, never initializes recording, never commits |
| Alembic | Single head `20261203_0000` |

### ORM / migration discrepancy (reported, not repaired)

`RecordingMetadata` declares `status` as an `SAEnum(RecordingStatus, native_enum=False)`
plus a `ck_recording_metadata_status_allowed` check constraint. The migration that
creates the table, `20261120_0710_replace_question_bank_with_templates.py` (lines
274–291), creates `status` as a plain `sa.String(length=50)` and creates **no**
status check constraint and **no** `recording_status` enum type.

So on a migrated database the column accepts any string up to 50 characters, while
the ORM and the approved contract permit only the six values. This is a real gap:
the approved status contract is currently enforced only in Python.

Per the issue instruction, this is **not** repaired here. It needs its own
migration that adds the missing check constraint (and decides whether to keep the
`native_enum=False` string column or introduce a real enum type). Until that
lands, any later recording implementation must not rely on the database to reject
an invalid status.

## The contract

### Input

`StartupInput` — everything the orchestration may receive.

| Field | Type | Meaning |
| --- | --- | --- |
| `attempt_id` | strict positive int | The prepared attempt from Issue #110; the only identifier accepted |
| `webcam_readiness` | `StartupSourceReadiness` | Backend-concluded readiness of the webcam source |
| `screen_readiness` | `StartupSourceReadiness` | Backend-concluded readiness of the screen source |

`StartupContext` — the invitation and exam context, resolved by backend services.

| Field | Type | Meaning |
| --- | --- | --- |
| `exam_id` | strict positive int | The exam the attempt belongs to |
| `exam_duration_minutes` | strict int, 20–25 | The configured duration the deadline derives from |
| `exam_published` | bool | Whether the exam is `Published` |
| `invitation_usable` | bool | Whether the invitation is usable now (Issue #85's conclusion) |
| `identity_verified` | bool | Whether identity is a persisted success |
| `consent_accepted` | bool | Whether one positive consent row exists |

`StartupSourceReadiness` is `Missing`, `Pending`, `Starting`, `Recording`,
`Interrupted`, `Failed`, or `Completed`. Only `Recording` is ready.
`Missing` (no metadata row) is distinct from `Pending` (row exists, capture not
started) because only `Missing` requires Issue #113's initialization operation
rather than a transition on an existing row.

Deliberately absent from the input: the invitation token or its digest, the
candidate id, `candidate_code`, the exam id inside `StartupInput`, any
client-supplied timestamp, any client-asserted readiness flag, and any storage
reference, media type, provider name, or bucket. FR-16 makes readiness a
server-side conclusion; NFR-08 keeps the credential out of anything loggable.

### Output

`StartupResult` — the internal result.

| Field | Type | Present when |
| --- | --- | --- |
| `outcome` | `StartupOutcome` | Always |
| `attempt_id` | strict positive int | Always, including failures |
| `status` | `AttemptStatus` | Always — `In Progress` for a success, `Not Started` for every failure |
| `started_at` | aware datetime | `Started`, `Resumed` only |
| `deadline_at` | aware datetime | `Started`, `Resumed` only |
| `prerequisite` | `StartupPrerequisite` | `Prerequisite Not Met` only |
| `not_ready_sources` | tuple of source names | Partial and not-ready outcomes only |
| `first_question_available` | bool | `True` only for `Started`, `Resumed` |

The result is validated so that an incoherent result cannot be constructed: a
success without both timestamps, a success with an unready source, a failure
reporting `In Progress`, a failure carrying a clock, or a failure releasing the
first question are all rejected at construction.

### Outcomes

| Outcome | Meaning | Attempt status after | Clock | First question |
| --- | --- | --- | --- | --- |
| `Started` | Both sources `Recording`; attempt activated | `In Progress` | Set by the server | Available |
| `Resumed` | Attempt already `In Progress`; the existing clock is returned unchanged | `In Progress` | Unchanged | Available |
| `Webcam Not Ready` | Webcam not `Recording`, screen is | `Not Started` | None | Not available |
| `Screen Not Ready` | Screen not `Recording`, webcam is | `Not Started` | None | Not available |
| `Recording Not Ready` | Neither source `Recording` | `Not Started` | None | Not available |
| `Prerequisite Not Met` | A non-recording precondition failed; `prerequisite` names it | `Not Started` | None | Not available |
| `Not Startable` | The attempt is in a state from which startup is not possible | `Not Started` | None | Not available |

Every failure outcome describes an attempt that is still `Not Started`, and
`StartupResult` refuses to construct a failure at any other status. A failure
cannot describe an attempt that is already `In Progress`, `Submitted`,
`Timed Out`, `Interrupted`, or `Cancelled`.

For `Not Startable` this is worth stating plainly: the terminal or inconsistent
status that made startup impossible is the caller's *input* to
`derive_startup_outcome`, not part of the result. The result reports the attempt
as it still is, which is `Not Started`. The failure changes nothing.

`StartupPrerequisite` values: `Exam Not Published`, `Invitation Not Usable`,
`Identity Not Verified`, `Consent Not Accepted`.

`Invitation Not Usable` is deliberately coarse. It covers a cancelled exam, a
cancelled invitation, a link window that has not opened, an expired link, and an
active identity lockout, because the orchestration receives one resolved
usability flag. The finer reason is already owned by Issue #85's
`InvitationValidationOutcome` and is not re-modelled here.

A partial startup is never a successful start. There is no outcome that reports
one source ready and the attempt `In Progress`.

`Resumed` is derived from the attempt's status alone. `derive_startup_outcome`
takes no clock and performs no time comparison, so an `In Progress` attempt whose
deadline has already passed still derives `Resumed`. The deadline check is the
caller's, and Issue #110's validation service already implements it. An
implementation that treated `Resumed` as "resumable right now" without that check
would be wrong.

`Resumed` also does not mean the initial-startup readiness gate was re-evaluated.
Recording readiness and the prerequisite flags are consulted only on the
`Not Started` path. An `In Progress` attempt short-circuits to `Resumed` before
any of those checks run, so a re-entering candidate whose sources are now
`Failed` still derives `Resumed`. Whether re-entry *should* re-gate on recording
is the open decision recorded below, not a rule this contract enforces.

### Operation ownership and sequencing

| # | Operation | Owner | Notes |
| --- | --- | --- | --- |
| 1 | Resolve the prepared attempt | Issue #110 service | Already exists; returns `Prepared`, `Already Prepared`, or `Resumed` |
| 2 | Resolve invitation and exam context | Issue #85 service | Already exists; the invitation row is locked and refreshed |
| 3 | Conclude source readiness from persisted rows | Orchestration (Issue #120) | Reads `RecordingMetadata`; never trusts a client claim |
| 4 | Initialize the webcam source | Issue #113 operation, called by orchestration | `Pending` → `Starting` → `Recording` |
| 5 | Initialize the screen source | Issue #113 operation, called by orchestration | Same lifecycle, independent row |
| 6 | Confirm both sources persisted as `Recording` | Orchestration | The startup gate |
| 7 | Produce the server start instant | Orchestration, server clock | Never from the request |
| 8 | Derive the deadline | Orchestration, `derive_deadline` | Server start + exam duration |
| 9 | Transition the attempt to `In Progress` | Orchestration | Coordinated with step 8 |
| 10 | Make the first question available | Question delivery (later issue) | Only after step 9 commits |

Steps 1–2 belong to existing services and are not re-implemented. Steps 3–9 are
Issue #120. Step 10 is a later issue; this contract only fixes that it cannot
happen before step 9.

The frontend performs browser media preflight — camera permission, screen-share
selection, device presence. Those checks are **not** proof that recording has
started, and they are not an input to this contract. FR-14 and FR-16 make the
backend authoritative: a source is ready when its `RecordingMetadata.status` is
persisted as `Recording`, not when the browser reports a stream.

### Consistency requirements for the later implementation

These are expectations the implementation must satisfy. None is implemented here.

1. **`Not Started` is unchanged until the gate passes.** No write to
   `started_at`, `deadline_at`, or `status` before both sources are persisted as
   `Recording` and every prerequisite holds.
2. **Activation is atomic with the clock.** The transition to `In Progress` and
   the writes of `started_at` and `deadline_at` happen in one transaction. An
   attempt must never be observable as `In Progress` without both timestamps, and
   the timestamps must never be observable without the transition.
3. **The server clock is authoritative.** `started_at` comes from the server;
   `deadline_at` is `started_at + exam_duration_minutes`. No client timestamp is
   accepted. The local timer is display-only (FR-17).
4. **The duration stays in range.** 20–25 minutes, default 25 (FR-04, FR-08,
   DD-01). `StartupContext` refuses anything else, and
   `ck_exams_duration_minutes_range` already makes it unrepresentable.
5. **The first question waits for the gate.** No question, option, image, or
   answer key before the activation commits (FR-13).
6. **Duplicate startup does not duplicate a session.** A repeated startup for an
   attempt already `In Progress` returns `Resumed` with the original
   `started_at` and `deadline_at` unchanged. It never creates a second attempt
   and never resets the deadline (§5.3, `uq_assessment_attempts_invitation_id`).
7. **A failed startup never leaves `In Progress`.** Every failure outcome leaves
   the attempt `Not Started`, with no clock. `StartupResult` enforces this at
   construction, so a failure cannot be reported against an attempt that is
   already running or already finished.
8. **One active session per invitation.** A second concurrent session is refused
   and recorded as `ConcurrentSessionBlocked` (§5.3, §9).
9. **Recording interruption is not an attempt transition.** A source moving to
   `Interrupted` is recorded on that source's `RecordingMetadata` and, where the
   PRD requires it, as an `AttemptEvent`. It does not change
   `AssessmentAttempt.status`; only a stop longer than 120 seconds marks the
   attempt `Interrupted` (FR-23).
10. **A tolerated gap extends the deadline.** A stop of 120 seconds or less is
    recorded as `RecordingGap` and added to the deadline
    (`extend_deadline_for_recording_gap`). A longer stop is the interruption
    service's decision, not a deadline adjustment.

### Concurrency expectations

The lock order established for later lifecycle work is **exam → invitation →
attempt**. The startup orchestration must follow it. The invitation lock taken by
Issue #85's validation service already serializes preparation for one invitation
on PostgreSQL; startup must take the same lock so that a preparation, a startup,
and an exam cancellation cannot interleave into an inconsistent state.

The known, unresolved race from the Issue #97 audit still applies: exam
cancellation and attempt transition take no invitation lock, so a live race
exists under `READ COMMITTED`. This contract does not claim to solve it. Any
implementation of steps 7–9 must either take the invitation lock in the required
order or document why it is safe not to.

## Boundary with Issue #113

Issue #113 defines the recording initialization and session schemas. This contract
deliberately does not duplicate them; it defines only what #113 must supply:

- an initialization operation per source, producing a persisted
  `RecordingMetadata` row for `webcam` and for `screen`, associated with the
  attempt;
- a representation that can express partial initialization — one source
  `Recording`, the other `Failed` — without presenting it as complete;
- no microphone source;
- no storage credentials, provider secrets, private storage paths, or raw
  tokens in anything the orchestration consumes or returns.

The readiness conclusion in this contract is derived from the persisted status, so
#113's schemas and this contract agree by construction rather than by convention.

## Public boundary

This contract is internal. The candidate-facing start exchange remains Issue
#109's `CandidateAssessmentStartRequest` → `CandidateAssessmentStartResponse`,
which models only `Started` and `Resumed` and leaves every refusal to the
transport layer's single generic error.

The mapping from an internal outcome to the public behaviour is:

| Internal outcome | Public behaviour |
| --- | --- |
| `Started` | `200` with `outcome: Started` and the server clock |
| `Resumed` | `200` with `outcome: Resumed` and the unchanged clock |
| Every failure | One uniform generic refusal, with no indication of which check failed |

That mapping is stated here for Issue #120 to implement. It is not implemented in
this issue, and no public schema was added or changed.

## Tests

`backend/tests/test_assessment_startup_orchestration_contract.py` covers the
contract's shape and rules without a database: valid input, valid complete
startup, partial initialization in both directions, webcam-only and screen-only
readiness, both sources ready, duplicate-startup representation, invalid source
and status values, the absence of a microphone source, the absence of sensitive
storage or token fields, and the deadline and recording-gap arithmetic.

These tests do not prove orchestration, recording capture, database concurrency,
or transaction atomicity. Those are out of scope for this issue and are not
claimed.

## Unresolved product decisions

Recorded rather than silently resolved. Each needs an owner decision before the
corresponding implementation.

1. **What happens to a partially initialized startup.** The PRD makes a start
   without both sources impossible (FR-14, FR-16) but does not say whether the
   source that did reach `Recording` is torn down, left `Recording` for a retry,
   or moved to `Failed`. This contract reports the partial outcome and leaves the
   attempt untouched; the teardown policy is undecided.
2. **Whether a partial failure consumes the invitation's one attempt.** Issue
   #110 creates the attempt at preparation, before recording. A startup that
   fails on recording therefore leaves a `Not Started` attempt behind. Whether
   that is acceptable, or whether repeated recording failures should eventually
   refuse the candidate, is not specified.
3. **The exact attempt status for a recording failure at startup.** The PRD's
   `Interrupted` is defined for a stop during a running attempt (FR-23). A
   failure *before* activation is not that case, and this contract leaves the
   attempt `Not Started`. Whether a pre-start recording failure should be
   recorded as an `AttemptEvent` at all is undecided — no approved event type
   names a startup recording failure.
4. **How long a prepared `Not Started` attempt may wait.** Issue #110 leaves the
   attempt with no clock. The PRD bounds the link window but says nothing about a
   prepared attempt that is never started.
5. **Whether `Resumed` re-checks recording readiness.** §5.3 allows re-entry
   while `In Progress`; it does not say whether a re-entering candidate whose
   camera is now unavailable should be blocked or allowed to continue with an
   `Interrupted` source. This contract returns `Resumed` without re-gating on
   recording, which is the literal reading of §5.3, and flags it as a decision
   the product owner may want to revisit.

## Technical risks

1. **The `RecordingMetadata.status` database gap** described above. Until a
   migration adds the check constraint, an invalid status can be persisted.
2. **The unresolved exam-cancellation race** from the Issue #97 audit. Startup
   must not assume the invitation lock alone makes activation safe.
3. **`Interrupted` is both a source status and an attempt status.** They are
   different columns with different meanings, and the PRD uses the same word for
   both. Any implementation must be explicit about which one it is writing.
4. **The 120-second gap tolerance interacts with the deadline.** Extending the
   deadline on every tolerated gap means the deadline is mutable after
   activation, which is in tension with `CandidateAssessmentStartResponse`
   returning a fixed `deadline_at`. The contract allows the extension because
   FR-23 requires it; the public contract has no way to communicate the
   extension yet, which is a gap for the frontend.
