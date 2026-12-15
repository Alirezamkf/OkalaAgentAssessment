# Candidate session ownership and Frontend integration

Current implementation contract (supersedes the historical Issue #144 proposal
below). The original Issue #144 text is retained as design history; its
`session_capability` and `/recording-session` proposal is not the shipped API.

## Current flow

- The candidate verifies identity, then the Frontend calls
  `POST /api/v1/candidates/assessment/re-entry` with the invitation token,
  browser `session_id`, and `session_generation`.
- `Initial` leads to consent; consent acceptance calls `/assessment/prepare`.
  Equipment readiness then calls `/assessment/start` exactly once to create or
  start the attempt. The Backend start operation is idempotent and preserves an
  already-running attempt's deadline.
- `Resumed` restores the existing question, saved answer, and server-derived
  deadline countdown, then returns to Equipment so this browser can create fresh
  recording streams. It does not prepare or start the assessment. Once capture
  recovery succeeds, the Frontend sends a heartbeat and enters the exam only if
  the Backend grants interaction.
- A `Session Active` response keeps the second browser out while the existing
  lease is active. After lease expiry, re-entry locks the attempt, transfers
  ownership, and increments `session_generation`. Requests carrying the old
  session id or generation fail the ownership check.
- The browser stores its UUID session id and generation in `sessionStorage`.
  The Backend stores only the SHA-256 hash of the id plus the generation and
  lease expiry. The lease is 45 seconds; the Frontend sends a heartbeat every
  15 seconds while the candidate is in Consent, Equipment, or Exam. Heartbeat
  extends the lease only for the current owner and does not change exam state.
- Re-entry marks stale recording sources interrupted. The candidate must grant
  fresh capture permissions and recover the sources before exam interaction is
  allowed. The recovery allowance is attempt-wide and enforced by the Backend.
- The timeout worker runs every 60 seconds by default. It records timed-out
  attempts against the persisted Backend deadline; the worker's interval does
  not redefine that deadline. If the recovery Equipment countdown reaches zero,
  the Frontend asks invitation validation for the authoritative Backend state:
  `Expired` or `Terminal Attempt` navigates to Terminal. If Backend still says
  `In Progress`, the countdown is rebased from `attempt_deadline_at` and
  Equipment remains usable; a network failure does not infer a terminal state.

The remainder of this document records the earlier Issue #144 proposal and is
not a description of the current request or response contract.

This document describes the session-ownership behaviour that is **already
implemented in the Backend** on branch
`maedeh/issue-144-candidate-assessment-re-entry-service`. It adds no endpoint. It
exists because the Backend cannot solve the problem it addresses on its own: the
browser has to generate one value and hold it across a retry, and only the
Frontend can do that.

Where this document and the PRD disagree, the PRD wins.

---

## 1. The problem this solves

The first call to the recording-session endpoint claims the attempt for the
calling browser. Ownership is recorded as the SHA-256 digest of a **session
capability** that the browser generated. That capability is a bearer credential:
whoever holds it owns the live attempt.

The handoff is not atomic across the network. The Backend can persist the digest
and then lose the response to a dropped connection, a proxy timeout, or a closed
tab. Before this issue, the retry was refused as a concurrent session, which
locked a legitimate candidate out of a live exam.

The fix is to make the capability **generated and held by the browser**. The
browser generates it once, before its first request, persists it, and sends it on
every request including every retry. The Backend stores only its digest. A retry
therefore presents the same value, and the two possible states both resolve
correctly:

- if the first transaction committed, the presented value matches the persisted
  digest and the retry is idempotent;
- if the first transaction did not commit, the attempt is still unowned and the
  retry claims it with that same value.

The Backend never generates, derives, recovers, or returns the capability. There
is no server-side secret to configure, and no path by which the server could hand
a capability to a browser that did not already hold it.

**The capability is the Frontend's responsibility.** The Backend cannot generate,
store, or recover it for you.

---

## 2. The endpoint

```
POST /api/v1/candidates/recording-session
```

Existing endpoint, unchanged path and method. The invitation bearer token in the
request body is still the only authentication. There is no attempt id in the
request; the server resolves the attempt from the token.

### Request body

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `token` | string | yes | Invitation bearer token. Unchanged. |
| `session_id` | UUID string | yes | Client-chosen correlation id. **No authority.** Unchanged. |
| `source` | `"webcam"` \| `"screen"` | yes | Which recording source this call is for. |
| `status` | string \| null | no | Omit to initialize; supply to report a lifecycle change. Unchanged. |
| `media_type` | string \| null | no | Only with `status`. Unchanged. |
| `file_size_bytes` | integer \| null | no | Only with `status`. Unchanged. |
| `session_capability` | string | **see §3** | **New.** 43 URL-safe Base64 characters, generated by the browser. Required to claim an unowned attempt and to keep an owned one. |

Unknown fields are rejected. A smuggled `active_session_id_hash`, `attempt_id`,
`candidate_id`, or `is_owner` cannot enter through this contract. The earlier
`bootstrap_nonce` field **no longer exists**: sending it is an unknown-field
rejection, and it grants nothing.

### Response body

| Field | Type | Notes |
| --- | --- | --- |
| `session_id` | UUID string | Echo of the correlation id. |
| `sources` | array | Per-source recording status. Unchanged. |
| `recovery` | object | Attempt-wide recovery window. Unchanged. |
| `session_capability` | `null` | **Always `null`.** See below. |

`session_capability` is retained as a permanently `null` compatibility slot. The
browser already holds the capability it generated, so there is nothing for the
Backend to hand back, and re-issuing one would recreate exactly the exposure this
design removes. The key stays in the contract so that a client which still reads
it does not break while the value it reads is never a credential. Do not treat a
`null` here as a failure: it is the normal and only response.

The persisted digest is never returned, in any field or any error body.

---

## 3. The capability

### Format

- **43 characters**, URL-safe Base64 without padding (`A-Z`, `a-z`, `0-9`, `-`, `_`).
- Exactly 32 bytes of CSPRNG output (256 bits). In the browser:

```js
const bytes = new Uint8Array(32);
crypto.getRandomValues(bytes);
const capability = btoa(String.fromCharCode(...bytes))
  .replace(/\+/g, "-")
  .replace(/\//g, "_")
  .replace(/=+$/, "");
// capability.length === 43
```

Do not use `Math.random`, a timestamp, a counter, or anything derived from the
invitation token, the candidate, or the attempt. The value must be unguessable,
because holding it is what proves ownership.

### Who generates it

The **Frontend**, in the browser, with a CSPRNG. The Backend never generates it,
never derives it, never returns it, and never stores it in the clear.

### Lifetime and persistence rules

Generate **one** capability per attempt and keep it for the life of the attempt:

1. Generate it immediately before the first recording-session call for that
   attempt, not at page load and not per source.
2. **Persist it before sending the request.** `sessionStorage` is the right
   lifetime: it survives a reload of the same tab and dies with the tab.
   `localStorage` also works but outlives the attempt, so clear it when the
   attempt ends. If you cannot persist it, do not send it: an unpersisted
   capability turns a lost response into a lockout.
3. **Reuse the exact same value** on every retry and every later call. Not a new
   one. Not a regenerated one.
4. Clear it when the attempt ends, is submitted, or is abandoned.

Treat it as a bearer credential. It is visible in DevTools and in network
inspection — that is inherent to any bearer credential sent in a request body.
The design limits the exposure by never returning it and by storing only its
SHA-256 digest server-side.

### Which calls send what

| Situation | `session_capability` |
| --- | --- |
| First call, nothing held yet | send the capability you just generated and persisted |
| Retry after a lost response | send the **same** capability |
| Any call after a successful response | send the **same** capability |
| Webcam call, then screen call | send the **same** capability |

Every call sends it. There is no call that omits it once you hold one.

### Webcam and screen share one capability

Both sources belong to one attempt and therefore to one owner. Whichever source
calls first claims the attempt with the capability the browser generated; the
second source must present that same capability. Neither source can acquire
ownership independently: a second source calling without the capability, or with
a different one, is refused exactly like a second browser.

---

## 4. Expected responses

| Situation | Status | Body | Retryable? |
| --- | --- | --- | --- |
| First call, well-formed capability | `200` | `session_capability: null` | — |
| Retry with the same capability after a committed claim | `200` | `session_capability: null` | — |
| Retry with the same capability after a claim that did not commit | `200` | `session_capability: null`; the attempt is now owned | — |
| Call presenting the correct capability | `200` | `session_capability: null` | — |
| Malformed invitation token (bad shape) | `400` | generic | No |
| Unknown, expired, cancelled, or not-yet-active invitation | `409` | generic refusal | No |
| Attempt terminal, expired, or otherwise ineligible | `409` | generic refusal | No |
| Missing or malformed capability on an **unowned** attempt | `422` | `"A session capability is required to establish a recording session"` | **Yes**, with a well-formed capability |
| Different or missing capability on an **owned** attempt | `409` | generic refusal | No |
| Invalid status transition | `409` | transition refusal | No |
| Malformed request (bad source, bad field pairing) | `400` / `422` | generic | No |
| Server-side failure | `500` | `"Recording session could not be updated"` | **Yes**, with the same capability |

All `409` refusals share one generic detail string,
`"Recording session is not available for this invitation"`. That is deliberate:
the response must not reveal whether a session exists and is held elsewhere. Do
not try to distinguish the cases client-side.

Neither the capability nor the digest appears in any error body, any `422`
validation response, or any log line. Tests assert this.

One detail worth knowing, because it constrains how you send the value: the
Backend strips the submitted value from **every** validation error, whatever its
type, so a capability sent under a mistyped field name or pasted into the wrong
field is never echoed back. The error still reports its `type` and `loc`, which
is what tells you which field was wrong. Send the capability in
`session_capability` and nowhere else.

---

## 5. `422` versus `409` versus `500`

### `422` — the request is wrong (your bug)

A claim on an unowned attempt requires a well-formed `session_capability`. If it
is absent, the wrong length, or not URL-safe Base64, the route answers:

```
422  {"detail": "A session capability is required to establish a recording session"}
```

Nothing was written. The attempt is still unowned. **Fix the request and resend**
with a capability in the documented format (§3). The message is a fixed string
and does not echo the value you sent.

### `409` — the attempt already has an owner

This is the ownership conflict, and it is terminal for the caller. It covers a
wrong capability, a missing capability on an owned attempt, and a second browser
presenting its own value. The existing owner is never replaced. Do not retry, and
do not generate a new capability: see §7.

A wrong, missing, or malformed capability presented against an attempt that
already has an owner is a blocked takeover. It is recorded as a
`ConcurrentSessionBlocked` attempt event and refused. The existing owner is never
replaced. **Do not retry.** This is terminal for that browser.

### `500` — the server failed

```
500  {"detail": "Recording session could not be updated"}
```

There is no longer a secret to configure: the derivation key and its startup
requirement are gone. A `500` here is an infrastructure failure, not a
misconfiguration you can fix by changing the request. Retry with the **same**
capability; do not generate a new one.

---

## 6. Rules the Frontend must not break

1. **Never regenerate the capability after a failure of any kind.** That is the
   exact case the persisted value exists for. Regenerating it turns a recoverable
   lost response into a permanent lockout.
2. **Never regenerate it after a `200`.** You already own the attempt; keep
   presenting the value you hold.
3. **Never send a capability you did not generate and persist yourself.** There
   is no server-issued value to wait for.
4. **Do not retry a `409` automatically at all.** It is a terminal refusal for
   that browser.
5. **A `422` means the capability you sent was unusable.** Send a well-formed one
   once. Do not loop: if a correctly formatted value still returns `422`, the bug
   is in your request.
6. **Do not put the capability in a URL, query string, or header.** Body only.
7. **Do not log it.** Not to the console, not to an error tracker, not to
   analytics.
8. **Clear it when the attempt ends.**

---

## 7. Losing the capability is not recoverable

This is the sharpest consequence of the design, so it is stated plainly rather
than buried.

The browser must keep its generated capability for the **entire lifetime of the
attempt**. There is no server-side copy to fall back on: the Backend stores only
a one-way digest, and by construction it cannot reproduce the value from it.

If the capability is lost, the attempt is **not** recoverable through the current
candidate flow. Specifically:

- **Another browser cannot take over by presenting the invitation token.** The
  token resolves the attempt; it does not grant ownership of it. A request
  carrying a valid token but a different capability is refused with `409`.
- **A newly generated capability cannot take over either.** It will not match the
  persisted digest, so it is refused with `409` exactly like a second browser.
- **The attempt stays owned by a browser that can no longer prove it is the
  owner.** Every subsequent recording-session call from any browser is refused.
- **There is no automatic reset, regeneration, or nonce-based recovery.** The
  earlier nonce-derivation design existed to make a lost response recoverable and
  was removed deliberately: any browser that learned the nonce could recompute
  the owner's capability and take over a live assessment. That trade was made in
  favour of security, and it is not reversible without reopening the hole.
- **No operational recovery process exists today.** Any future process for
  releasing an attempt (an HR/Admin action, a support runbook, a timed expiry)
  would be a separate product and security decision requiring explicit approval.
  None is implemented, and nothing in this contract should be read as implying
  one is available.

What this means for the Frontend, concretely. The capability must survive a
reload of the same tab, which `sessionStorage` gives you. It does **not** survive
a browser restart, a closed private window, cleared site data, or a storage write
that was denied or silently failed. A duplicated tab inherits `sessionStorage`
and keeps working; a genuinely new tab does not. Before sending the first
request, confirm the value was actually written, and treat a failed write as a
reason not to start the attempt rather than a detail to ignore.

## 8. What the Backend guarantees

- The attempt row is locked with `SELECT ... FOR UPDATE` before any ownership
  decision, so read-decide-write is atomic across Backend workers. No
  process-local lock and no session-level database lock is used.
- The lock is taken after the existing invitation lock, preserving the
  established lock ordering.
- Only the SHA-256 hex digest is persisted, in the single authorized nullable
  column `assessment_attempts.active_session_id_hash`. The raw capability is
  never stored.
- A claim is never made without a well-formed presented capability, and it is
  refused before anything is written when the value is missing or malformed, so
  the attempt stays unowned and claimable by a corrected request.
- An owned attempt accepts **only** a capability whose digest matches the
  persisted one, compared in constant time. No other client-chosen value —
  `session_id`, a nonce, an attempt id — participates in the decision.
- A legitimate retry writes no second digest and appends no
  `ConcurrentSessionBlocked` event. Only a genuine takeover attempt is recorded.
- The existing attempt lifecycle and the 120-second cumulative recording
  interruption budget are untouched by this issue. Exactly 120 seconds is
  allowed; strictly more than 120 seconds results in `Interrupted`. Internet
  outages consume no budget and extend no deadline.
- No new event types were introduced, and no event type is repurposed.
  `ConcurrentSessionBlocked` is the only event this issue records, because a
  refused takeover is something the Backend observes directly.
- `Reentered` is **not** recorded by the Backend. It is a client-reported event
  and no client event ingestion path exists yet; see §9.

## 9. What the Backend does not do

- It does not generate, derive, recover, or return the capability.
- It does not store the raw capability, and it does not return the digest.
- It does not persist a session entity. `session_id` remains a non-persisted
  correlation id with no authority.
- It does not implement any candidate page, browser storage, or recording
  integration. That is the Frontend's work under this issue.
- **It does not ingest client-reported events, and it does not record
  `Reentered`.** Ownership and re-entry are enforced entirely through the
  browser-generated capability described in §3; the `Reentered` event is not
  part of that enforcement and its absence changes no ownership decision.
- **Recording initialization does not generate `Reentered`.** Neither the first
  source, the second source, a repeated capability, nor a retried request
  produces that event.
- **No automatic recovery or capability regeneration is introduced.** Nothing in
  this issue re-issues, derives, or restores a capability, and no HR/Admin or
  support path can release an owned attempt.
- **Client event reporting is deferred to a separate issue.** Until that lands,
  the Backend records only events it observes itself: `ConcurrentSessionBlocked`
  from this issue, and the recording-interruption events owned by Issue #140.
- It adds no database structure beyond the already-approved nullable
  `active_session_id_hash` column.
