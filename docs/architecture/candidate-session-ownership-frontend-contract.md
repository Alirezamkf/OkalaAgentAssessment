# Issue #144 — Candidate session ownership: Frontend integration contract

Status: Backend implementation complete. Frontend integration **not** implemented.
Audience: the Frontend developer implementing the candidate recording flow.

This document describes the session-ownership behaviour that is **already
implemented in the Backend** on branch
`maedeh/issue-144-candidate-assessment-re-entry-service`. It adds no endpoint and
changes no existing field. It exists because the Backend cannot solve the problem
it addresses on its own: the browser has to hold one value across a retry, and
only the Frontend can do that.

Where this document and the PRD disagree, the PRD wins.

---

## 1. The problem this solves

The first call to the recording-session endpoint claims the attempt for the
calling browser and returns a **session capability**. That capability is a bearer
credential: whoever holds it owns the live attempt.

The handoff is not atomic across the network. The Backend can persist the
capability's digest and then lose the response to a dropped connection, a proxy
timeout, or a closed tab. The attempt is then owned by a browser that never
learned its capability. Before this issue, the retry was refused as a concurrent
session, which locked a legitimate candidate out of a live exam.

The fix is a **bootstrap nonce**: the browser generates it once, keeps it, and
resends it on every retry. The Backend derives the capability from that nonce and
a server-only secret, so the same nonce reproduces the same capability and the
lost response can be replayed. The nonce is **not** an ownership credential —
any browser can invent one. Only the derived capability, which requires the
server's secret, can match the stored digest.

**The nonce is the Frontend's responsibility.** The Backend cannot generate,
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
| `bootstrap_nonce` | string | **see §3** | **New.** 64 lowercase hex characters. |
| `session_capability` | string | **see §4** | **New.** 43 URL-safe characters. |

Unknown fields are rejected. A smuggled `active_session_id_hash`, `attempt_id`,
`candidate_id`, or `is_owner` cannot enter through this contract.

### Response body

| Field | Type | Notes |
| --- | --- | --- |
| `session_id` | UUID string | Echo of the correlation id. |
| `sources` | array | Per-source recording status. Unchanged. |
| `recovery` | object | Attempt-wide recovery window. Unchanged. |
| `session_capability` | string \| null | **New.** Present **only** on the response that hands ownership over; `null` on every other response. |

The persisted digest is never returned. The nonce is never returned.

---

## 3. The bootstrap nonce

### Format

- **64 characters**, lowercase hexadecimal only (`0-9`, `a-f`).
- Exactly 32 bytes of CSPRNG output, hex-encoded. In the browser:
  `Array.from(crypto.getRandomValues(new Uint8Array(32)), b => b.toString(16).padStart(2, "0")).join("")`

### Who generates it

The **Frontend**, in the browser, with a CSPRNG. The Backend never generates it,
never returns it, and never stores it.

### Lifetime and persistence rules

Generate **one** nonce per attempt, and keep it until the capability arrives:

1. Generate the nonce immediately before the first recording-session call for
   that attempt.
2. Persist it so it survives a reload of the same tab. `sessionStorage` is the
   right lifetime: it survives a reload and dies with the tab. `localStorage`
   also works but outlives the attempt, so clear it when the attempt ends.
3. **Reuse the exact same nonce** on every retry until a response actually
   carries `session_capability`. Not a new one. Not a regenerated one.
4. Once a response carries `session_capability`, store the capability and stop
   needing the nonce for ownership. You may keep it, but it is no longer load-bearing.
5. **Never generate a new nonce in response to a failure** except in the one case
   named in §7 (a `409` on the very first call, before any capability was ever
   received).

The nonce is not a secret in the sense a capability is, but it is one half of the
derivation. Do not put it in a URL, a query string, or an analytics event.

---

## 4. The capability

- **43 characters**, URL-safe base64 without padding (`A-Z`, `a-z`, `0-9`, `-`, `_`).
- Returned in the response field `session_capability`, and **only** on the
  response that establishes ownership.
- Send it back in the **request body** field `session_capability`. There is no
  header for it; do not invent one.
- Treat it as a bearer credential. It is visible in DevTools and in network
  inspection — that is inherent to any bearer token delivered in a response body.
  The design limits the exposure to a single response per issuance and stores only
  its SHA-256 digest server-side.

### Which calls send what

| Situation | `bootstrap_nonce` | `session_capability` |
| --- | --- | --- |
| First call, nothing held yet | send the nonce | omit |
| Retry after a lost response, capability never received | send the **same** nonce | omit |
| Any call after the capability was received | omit (allowed but unnecessary) | send the capability |
| Webcam call, then screen call | omit | send the **same** capability |

### Webcam and screen share one capability

Both sources belong to one attempt and therefore to one owner. The first source
to call claims the attempt and receives the capability; the second source must
present that same capability. Neither source can acquire ownership
independently: a second source calling without the capability is refused exactly
like a second browser.

---

## 5. Expected responses

| Situation | Status | Body | Retryable? |
| --- | --- | --- | --- |
| First call, valid nonce, secret configured | `200` | `session_capability` populated | — |
| Same nonce retried after a lost response | `200` | **identical** `session_capability` | — |
| Call presenting the correct capability | `200` | `session_capability: null` | — |
| Malformed invitation token (bad shape) | `400` | generic | No |
| Unknown, expired, cancelled, or not-yet-active invitation | `409` | generic refusal | No |
| Attempt terminal, expired, or otherwise ineligible | `409` | generic refusal | No |
| Different nonce on an owned attempt | `409` | generic refusal | No |
| Wrong or malformed capability on an owned attempt | `409` | generic refusal | No |
| Invalid status transition | `409` | transition refusal | No |
| Malformed request (bad source, bad field pairing) | `400` / `422` | generic | No |
| Missing or malformed `bootstrap_nonce` on a **claim** | `422` | `"A bootstrap nonce is required to establish a recording session"` | **Yes**, with a corrected nonce |
| Secret missing or shorter than 32 characters | `500` | `"Recording session could not be updated"` | **Yes**, after the deployment is fixed |

All `409` refusals share one generic detail string,
`"Recording session is not available for this invitation"`. That is deliberate:
the response must not reveal whether a session exists and is held elsewhere. Do
not try to distinguish the cases client-side.

Neither the capability nor the nonce appears in any error body, any `422`
validation response, or any log line. Tests assert this.

---

## 6. `422` versus `500`: whose fault is it?

The two failures look similar and are deliberately not the same code.

### `422` — the request is wrong (your bug)

A new ownership claim requires a well-formed `bootstrap_nonce`. If it is absent,
the wrong length, or not lowercase hexadecimal, the route answers:

```
422  {"detail": "A bootstrap nonce is required to establish a recording session"}
```

Nothing was written. The attempt is still unowned. **Fix the request and resend** —
generate a nonce in the documented format (§3) and retry. This is the only case
where the nonce itself was the problem.

### `500` — the server is not configured (not your bug)

If `SESSION_CAPABILITY_DERIVATION_SECRET` is missing or shorter than 32
characters, a claim is **refused before anything is written**. The attempt stays
unowned and remains claimable once the deployment is fixed.

The candidate sees a server error, not a lost session. Retrying with the **same**
nonce after the secret is configured succeeds and returns the capability. Do not
generate a new nonce for this case, and do not retry in a tight loop: the request
will keep failing until the deployment changes.

This is a deployment requirement, not a Frontend one: the environment must set
`SESSION_CAPABILITY_DERIVATION_SECRET` to at least 32 characters before this
feature ships. The value is a dedicated secret — not the invitation token, not a
database credential, not the Agent Service shared secret — and must never be
committed, logged, or exposed to the browser.

### Why the order matters

The secret is checked **before** the nonce. A deployment that is simply not
configured therefore reports `500`, rather than blaming the browser for a nonce
it may well have sent correctly.

---

## 7. Rules the Frontend must not break

1. **Never regenerate the nonce after a `500` or a network failure.** That is the
   exact case the nonce exists for. Regenerating it turns a recoverable lost
   response into a permanent lockout.
2. **Never regenerate the nonce after a `200` that returned no capability.** If
   you already hold the capability, keep using it.
3. **A `409` on the very first call, before any capability was ever received**, is
   the one legitimate case for a fresh nonce: it means someone else already owns
   the attempt. Regenerating the nonce will not help either, so surface the
   refusal to the candidate rather than looping.
4. **Do not retry a `409` automatically at all.** It is a terminal refusal for
   that browser.
5. **A `422` means the nonce you sent was unusable.** Generate a correct one and
   resend once. Do not loop: if a correctly formatted nonce still returns `422`,
   the bug is in your request, not in the nonce's randomness.
6. **Do not put the capability or the nonce in a URL, query string, or header.**
   Body only.
7. **Do not log either value.** Not to the console, not to an error tracker, not
   to analytics.

---

## 8. What the Backend guarantees

- The attempt row is locked with `SELECT ... FOR UPDATE` before any ownership
  decision, so read-decide-write is atomic across Backend workers. No
  process-local lock and no session-level database lock is used.
- The lock is taken after the existing invitation lock, preserving the
  established lock ordering.
- Only the SHA-256 hex digest is persisted, in the single authorized nullable
  column `assessment_attempts.active_session_id_hash`. The raw capability is
  never stored.
- A claim is never made unless it can be recovered: a usable derivation secret
  and a well-formed nonce are both required, and there is no random fallback.
- A legitimate retry writes no second digest and appends no
  `ConcurrentSessionBlocked` event. Only a genuine takeover attempt is recorded.
- The existing attempt lifecycle and the 120-second cumulative recording
  interruption budget are untouched by this issue. Exactly 120 seconds is
  allowed; strictly more than 120 seconds results in `Interrupted`. Internet
  outages consume no budget and extend no deadline.
- No new event types were introduced. Only the existing `Reentered` and
  `ConcurrentSessionBlocked` are used.

## 9. What the Backend does not do

- It does not generate, store, or return the nonce.
- It does not persist a session entity. `session_id` remains a non-persisted
  correlation id.
- It does not implement any candidate page, browser storage, or recording
  integration. That is the Frontend's work under this issue.
