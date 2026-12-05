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
| `status` | `AttemptStatus` | Always — `In Progress` for success; `Not Started` for initial failures; existing terminal status for `Not Startable` |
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
| `Not Startable` | The attempt is in a terminal state from which startup is not possible | Existing terminal status | None | Not available |

Initial prerequisite and recording failure outcomes describe an attempt that
remains `Not Started`; `StartupResult` rejects those outcomes at every other
status. `Not Startable` is the exception: it preserves the terminal status that
made startup impossible — `Submitted`, `Timed Out`, `Interrupted`, or
`Cancelled`. It cannot report `Not Started` or `In Progress`, because
`derive_startup_outcome` returns `Not Startable` only for a terminal attempt.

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
| 2 | Resolve invitation and exam context | Issue #85 shared rules | `evaluate_invitation_eligibility`, applied to rows the orchestration locks |
| 3 | Conclude source readiness from persisted rows | Orchestration (Issue #120) | Reads `RecordingMetadata`; never trusts a client claim |
| 4 | ~~Initialize the webcam source~~ | **Not this issue** | Capture is out of scope; see the correction below |
| 5 | ~~Initialize the screen source~~ | **Not this issue** | Same |
| 6 | Confirm both sources persisted as `Recording` | Orchestration | The startup gate |
| 7 | Produce the server start instant | Orchestration, server clock | Never from the request |
| 8 | Derive the deadline | Orchestration, `derive_deadline` | Server start + exam duration |
| 9 | Transition the attempt to `In Progress` | Orchestration | Coordinated with step 8 |
| 10 | Make the first question available | Question delivery (later issue) | Only after step 9 commits |

Steps 1–2 belong to existing services and are not re-implemented. Steps 3 and
6–9 are Issue #120. Step 10 is a later issue; this contract only fixes that it
cannot happen before step 9.

**Correction (Issue #120 implementation).** Steps 4 and 5 as originally written
were not implementable and are not implemented. Issue #116's
`initialize_source()` creates a `Pending` metadata row and nothing more; only a
capture event can drive a source to `Recording`, and browser capture is
explicitly out of scope for Issue #120. A service that claimed to initialize
would be inventing a state it cannot produce. Issue #120's actual and correct
responsibility is **read persisted readiness → evaluate the gate → activate**,
which satisfies every acceptance criterion in the issue. The overstatement is
recorded here rather than quietly dropped.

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
7. **A failed startup never activates the attempt or releases a question.**
   Initial prerequisite and recording failures leave the attempt `Not Started`;
   `Not Startable` preserves the existing terminal status. Every failure has
   no startup clock and cannot make the first question available.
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
attempt**. The startup orchestration follows it, and the order is verified from
PostgreSQL's own lock table rather than assumed.

#### What Issue #120 actually implements

`backend/app/services/assessment_startup_orchestration.py` takes, in this order:

1. An **unlocked** column-only read of the attempt's `exam_id` and
   `exam_invitation_id`. This is only for discovering which rows to lock; no
   eligibility or timing decision is made from it, and no ORM entity is loaded,
   so nothing stale can enter the identity map.
2. `SELECT ... FOR UPDATE` on **`exams`**, with `populate_existing=True`.
3. `SELECT ... FOR UPDATE` on **`exam_invitations`**, with `populate_existing=True`.
4. `SELECT ... FOR UPDATE` on **`assessment_attempts`**, with `populate_existing=True`.
5. A revalidation that the three locked rows still describe one attempt.
6. Every eligibility and prerequisite decision, from the refreshed rows.
7. The authoritative `duration_minutes`, read from the **locked** exam row.
8. Recording readiness, read from `RecordingMetadata` while the attempt lock is held.
9. The activation, as the last step.

`populate_existing` is required rather than cosmetic. Without it SQLAlchemy
returns the already-loaded object with its stale attributes, so a
`duration_minutes` committed by another transaction would be invisible even
though the row is locked, and the deadline would be derived from the old value.

#### The race this closes: a concurrent duration update

`app.services.exam_update` refuses a duration change only once an attempt has
entered `In Progress`, and Issue #120's own transition is the *last* step of its
transaction. Without the exam lock, an `update_exam` could read "no attempt has
started", commit a new `duration_minutes`, and the orchestration would then
derive a deadline from a duration it read before that commit.

`exam_update`'s own module note asks for exactly this fix: "the attempt-start
operation must acquire the same exam-row lock before it transitions an attempt to
`In Progress`". Taking the exam lock first satisfies it without changing
`exam_update` at all. The regression test is
`test_concurrent_exam_duration_update_and_startup_serialize`, and the held-lock
test is `test_startup_waits_for_a_held_exam_row_lock`.

#### The race this does **not** close: exam cancellation

**No service currently writes `ExamStatus.CANCELLED` or `AttemptStatus.CANCELLED`.**
`exam_publication.publish_exam()` only moves `Created → Published` and explicitly
rejects `Cancelled` as an input, and no code assigns `AttemptStatus` anywhere
except Issue #110's constructor default. The §6.1 behaviour "HR cancels the exam →
open attempts become `Cancelled`" is unimplemented, and there is no cancellation
service.

The cancellation race is therefore **latent, not live**: one of its two
participants does not exist. Issue #120 takes the lock in the approved order so
that a future cancellation writer which does the same will serialize against it,
but it does **not** claim to have closed the race. That remains a documented
limitation until a cancellation service exists and follows this order.

#### Deadlock analysis

- `update_exam` and `publish_exam` hold the exam lock only, and never wait for
  the invitation or the attempt.
- Issue #85's token validation holds the invitation lock only, and never waits
  for the exam or the attempt.
- Issue #116 holds the attempt lock only, and never waits for the exam or the
  invitation.
- Issue #120 is the only transaction holding more than one, and it acquires them
  in the stated order.

No inversion exists **provided** no future service takes attempt-then-exam. That
is a constraint on future work, not a defect in this one.

### Consistency requirements, as implemented

1. **`Not Started` is unchanged until the gate passes.** No write happens before
   the activation step, so every failure path leaves the row untouched.
2. **Activation is atomic with the clock.** `started_at`, `deadline_at`, and
   `status` are assigned in one flush. The database does not enforce the pairing
   (see the risk below), so this is a code invariant asserted directly in tests.
3. **The server clock is authoritative.** `started_at` comes from an injectable
   server clock captured **after** the exam, invitation, and attempt rows are
   locked and revalidated, and one instant drives the invitation window, the
   identity lockout, `started_at`, and the deadline; `deadline_at` is
   `derive_deadline(started_at, duration)`. No request field can supply either,
   and the clock is never read separately per check, so a long lock wait cannot
   make the eligibility decision and the stored clock disagree.
4. **The duration stays in range.** Read from the locked exam row and validated
   by `StartupContext`; `ck_exams_duration_minutes_range` makes anything else
   unrepresentable.
5. **The first question waits for the gate.** `first_question_available` is
   `True` only for `Started` and `Resumed`; question delivery is a later issue.
6. **Duplicate startup does not duplicate a session.** The attempt lock
   serializes callers; the second sees `In Progress` and returns `Resumed` with
   the persisted clock unchanged. `uq_assessment_attempts_invitation_id` blocks a
   second attempt.
7. **A failed startup never activates the attempt or releases a question.** Every
   failure returns before the activation step.
8. **One active session per invitation.** The attempt lock plus the unique
   constraint. The `ConcurrentSessionBlocked` event remains a later issue.
9. **Recording interruption is not an attempt transition.** Issue #120 never
   writes attempt status on the interruption path; it only reads readiness.
10. **A tolerated gap extends the deadline.** `extend_deadline_for_recording_gap`
    exists; wiring it is the interruption service's job, not this one's.

### Recording readiness, as implemented

The two `RecordingMetadata` rows are read **directly** while the attempt lock is
held. Issue #116's `get_session()` is deliberately not used for this: it is
read-only by design and takes no lock, so reading it here would let a source
change status between the readiness decision and the activation — exactly the
window the attempt lock exists to close.

Only `Recording` is ready. `Missing`, `Pending`, `Starting`, `Interrupted`,
`Failed`, and `Completed` all block. `Missing` (no row) is distinguished from
`Pending` (row exists) because only `Missing` means initialization never ran.

The service **does not** create a `Pending` row, advance a status, stop a
source, or fail a source. A source that reached `Recording` is left exactly as it
is even when the other source blocks startup, because the teardown policy is
undecided (see the open decisions below) and acting would decide it.

## Service implementation (Issue #120)

`backend/app/services/assessment_startup_orchestration.py` exposes one function:

```python
start_assessment(db, attempt_id, *, now_fn=None) -> StartupResult
```

### Context resolution and the shared Issue #85 rules

The approved input is `attempt_id` and nothing else. There is no approved service
that resolves an attempt id through the token-based Issue #85 interface, so the
orchestration resolves the identifiers itself and then applies Issue #85's
**eligibility rules** through a shared function rather than a copy.

`app/services/invitation_validation.py` now exposes two additive helpers:

- `evaluate_invitation_eligibility(*, invitation, exam, attempt, now)` — the
  single implementation of the usability rules: cancellation, terminal and
  in-progress attempt handling, the link window, expiry, and publication state.
- `identity_lock_is_active(invitation, now)` — the FR-11 lockout predicate.

`validate_invitation_token()` was refactored to call
`evaluate_invitation_eligibility`, so the token path and the attempt path cannot
drift. Its interface, token hashing, uniform invalid-token behaviour, structural
checks, `for_update` semantics, and public response shape are unchanged; the 172
tests covering #85, #110, #97, and #96 pass unmodified.

The lockout predicate is applied **only** on the `Not Started` path. FR-11 blocks
a new start; it does not invalidate a running attempt, so applying it to an
`In Progress` attempt would contradict §5.3.

`INVALID_TOKEN` is returned by the shared rule for a corrupt lifecycle value and
mapped by the token path to its uniform invalid outcome, preserving the existing
fail-closed convention. The orchestration maps it to
`INVITATION_NOT_USABLE`, the contract's coarse prerequisite.

### Transaction ownership

The service does not own the transaction. It flushes and returns; the caller
commits or rolls back, matching every other service in `app/services/`. The
service never commits, never rolls back, and never begins: it contains no
transaction control of its own, so it cannot discard the caller's unit of work.
A caller rollback discards the activation entirely, which is what makes "a
failed startup leaves the attempt unchanged" true at the database level and not
merely in the returned value. A `SQLAlchemyError` is propagated to the caller
unchanged; the caller owns the rollback of the failed transaction. Domain errors
pass through untouched.

### Domain errors

| Error | Meaning |
| --- | --- |
| `AttemptNotFoundError` | No attempt has that id |
| `InconsistentAttemptRelationshipError` | The attempt, invitation, and exam do not describe one another, or the identifiers changed during startup |
| `InconsistentAttemptTimingError` | The attempt is `In Progress` but is missing its start or its deadline |

A running attempt with an incomplete clock fails closed rather than returning a
`Resumed` result that claims a clock the row does not have.

### Logging

Only safe identifiers and fixed reason categories are logged: `attempt_id`,
`exam_id`, `duration_minutes`, the outcome value, the prerequisite value, and the
unready source names. No token, token digest, candidate contact detail,
`candidate_code`, consent content, storage reference, private path, URL, or
credential is logged (NFR-08).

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

`backend/tests/test_assessment_startup_orchestration_service.py` (Issue #120, 55
tests, SQLite) covers the service logic: successful activation, the server clock,
the deadline for 20/22/25 minutes, atomicity of the three fields, every
prerequisite in the contract's order, the first-unmet-prerequisite rule, every
readiness state for both sources, the partial-failure no-teardown rule, retry and
`Resumed` behaviour, terminal attempts, and transaction ownership.

`backend/tests/test_assessment_startup_orchestration_service_postgres.py`
(Issue #120, 30 tests) covers what SQLite cannot: concurrent startups producing
exactly one activation, the concurrent exam-duration race, held exam and attempt
row locks proved by PostgreSQL's own `lock_timeout` (`55P03`), the lock **order**
proved from `pg_locks` while the service is blocked, caller rollback discarding
the activation, and failure atomicity. The suite is guarded by a disposable-URL
check and deletes only rows carrying its own `ISSUE120_` prefix.

The lock tests were verified to be discriminating rather than decorative: with
the exam `FOR UPDATE` removed they fail, and with the lock order reversed to
attempt → invitation → exam the order test fails.

## Unresolved product decisions

Recorded rather than silently resolved. Each needs an owner decision before the
corresponding implementation. Items 1–3 and 5 remain open after Issue #120; the
implementation takes the non-destructive reading of each and does not decide
them.

1. **What happens to a partially initialized startup.** The PRD makes a start
   without both sources impossible (FR-14, FR-16) but does not say whether the
   source that did reach `Recording` is torn down, left `Recording` for a retry,
   or moved to `Failed`. Issue #120 reports the partial outcome and leaves the
   attempt and every source untouched. The teardown policy is undecided.
2. **Whether a partial failure consumes the invitation's one attempt.** Issue
   #110 creates the attempt at preparation, before recording. A startup that
   fails on recording therefore leaves a `Not Started` attempt behind. Because
   `Failed` is terminal in Issue #116's lifecycle and there is one attempt per
   invitation, a candidate whose screen source fails may be unable to retry.
   That consequence needs a product answer before the frontend is built.
3. **The exact attempt status for a recording failure at startup.** The PRD's
   `Interrupted` is defined for a stop during a running attempt (FR-23). A
   failure *before* activation is not that case, and Issue #120 leaves the
   attempt `Not Started`. Whether a pre-start recording failure should be
   recorded as an `AttemptEvent` at all is undecided — no approved event type
   names a startup recording failure. See the FR-14 gap below.
4. **How long a prepared `Not Started` attempt may wait.** Issue #110 leaves the
   attempt with no clock. The PRD bounds the link window but says nothing about a
   prepared attempt that is never started. Issue #120 does not impose a bound.
5. **Whether `Resumed` re-checks recording readiness.** §5.3 allows re-entry
   while `In Progress`; it does not say whether a re-entering candidate whose
   camera is now unavailable should be blocked or allowed to continue with an
   `Interrupted` source. Issue #120 returns `Resumed` without re-gating, which is
   the literal reading of §5.3 and the approved contract's behaviour, and flags
   it as a decision the product owner may want to revisit.

### FR-14 failure-event gap (unresolved, not implemented)

FR-14 (page 7) requires that a start failing for lack of camera or screen "is
recorded". The approved event vocabulary (§8, page 11) has twelve values —
`TabHidden`, `CameraStopped`, `ScreenShareStopped`, `CopyAttempt`, `PasteAttempt`,
`Reentered`, `ConcurrentSessionBlocked`, `Idle`, `NetworkDisconnected`,
`NetworkRestored`, `RecordingGap`, `TabVisible` — and **none of them names a
pre-start recording failure**. `AttemptEventType` is a PostgreSQL native enum, so
adding a value requires a migration.

Issue #120 therefore:

- does **not** invent an event type;
- does **not** add a migration or alter the native enum;
- does **not** misuse `CameraStopped`, `ScreenShareStopped`, `RecordingGap`, or
  `Interrupted` to represent a pre-start failure, because those are defined by
  FR-23 for a stop *during* a running attempt and reusing them would corrupt the
  interruption logic;
- keeps the attempt `Not Started` and reports the specific internal
  `StartupResult` outcome.

**FR-14 failure-event persistence is not complete.** The failure is recorded at
the `RecordingMetadata.status` level for the source that failed, which is
persisted; the attempt-level event is not. Closing this needs an owner decision
and a migration.

## Technical risks

1. **The `RecordingMetadata.status` database gap.** The migration that creates
   the table declares `status` as `sa.String(length=50)` and creates **no** status
   check constraint and no enum type. The ORM declares
   `ck_recording_metadata_status_allowed`, but that constraint was never
   migrated, so on a real database the column accepts any string up to 50
   characters. The approved six-value contract is enforced **only in Python**.
   Issue #120 does not rely on the database rejecting an invalid status, and does
   not repair the gap.
2. **No database constraint ties `In Progress` to a clock.** Migration
   `20261203_0000` made `deadline_at` nullable so a prepared `Not Started` attempt
   can have no deadline. Nothing requires `started_at` and `deadline_at` to be
   non-null when `status = 'In Progress'`, so an `In Progress` row with a NULL
   deadline is representable. Issue #120 enforces the pairing in code and asserts
   it in tests; the database does not.
3. **The unresolved exam-cancellation race.** No cancellation service exists, so
   the race is latent rather than live. Issue #120 takes the lock in the approved
   order but does not claim to close it.
4. **`Interrupted` is both a source status and an attempt status.** They are
   different columns with different meanings, and the PRD uses the same word for
   both. Issue #120 writes neither on the interruption path.
5. **The 120-second gap tolerance interacts with the deadline.** Extending the
   deadline on every tolerated gap means the deadline is mutable after
   activation, which is in tension with `CandidateAssessmentStartResponse`
   returning a fixed `deadline_at`. The contract allows the extension because
   FR-23 requires it; the public contract has no way to communicate the
   extension yet, which is a gap for the frontend.
