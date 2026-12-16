/**
 * Candidate-facing API boundary.
 *
 * A candidate has no staff session. The only credential is the invitation token
 * that arrives in the invitation link (`/exam/inv/<token>`), and it always
 * travels in a JSON body, never in a URL, never as a bearer header.
 *
 * Every refusal from the Backend is deliberately non-disclosing, so this module
 * reports the status it received and nothing more.
 */

export class CandidateApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "CandidateApiError";
  }
}

export interface CandidateSession {
  session_id: string;
  session_generation: number;
}

export interface CandidateRecordingSessionUpdate {
  webcam_ready: boolean;
  screen_ready: boolean;
  recovery: { paused: boolean; remaining_seconds: number; deadline_at: string | null };
}

export type CandidateBrowserEventType = "TabHidden" | "TabVisible" | "CopyAttempt" | "PasteAttempt" | "Idle";

const SESSION_STORAGE_KEY = "okala:candidate-session";

function newUuid(): string {
  if (typeof crypto !== "undefined" && "randomUUID" in crypto) return crypto.randomUUID();
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = Math.random() * 16 | 0;
    const v = c === "x" ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

export function getCandidateSession(token: string): CandidateSession {
  const key = `${SESSION_STORAGE_KEY}:${token}`;
  if (typeof window !== "undefined") {
    try {
      const saved = JSON.parse(window.sessionStorage.getItem(key) ?? "null") as CandidateSession | null;
      if (saved?.session_id && Number.isInteger(saved.session_generation) && saved.session_generation >= 1) return saved;
    } catch { /* start a fresh browser session */ }
  }
  const session = { session_id: newUuid(), session_generation: 1 };
  if (typeof window !== "undefined") window.sessionStorage.setItem(key, JSON.stringify(session));
  return session;
}

export function saveCandidateSession(token: string, session: CandidateSession): void {
  if (typeof window !== "undefined") {
    window.sessionStorage.setItem(`${SESSION_STORAGE_KEY}:${token}`, JSON.stringify(session));
  }
}

async function postCandidate<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), cache: "no-store", signal });
  } catch { throw new CandidateApiError("Ø§Ø±ØªØ¨Ø§Ø· Ø¨Ø§ Ø³Ø±ÙˆÛŒØ³ Ø¢Ø²Ù…ÙˆÙ† Ø¨Ø±Ù‚Ø±Ø§Ø± Ù†Ø´Ø¯.", 0); }
  if (!response.ok) throw new CandidateApiError("Ø¹Ù…Ù„ÛŒØ§Øª Ø¢Ø²Ù…ÙˆÙ† Ù‚Ø§Ø¨Ù„ Ø§Ù†Ø¬Ø§Ù… Ù†ÛŒØ³Øª.", response.status);
  return response.json() as Promise<T>;
}

export interface CandidatePrepareResponse { attempt_id: number; status: "Not Started"; }
export interface CandidateStartResponse { outcome: "Started" | "Resumed"; attempt_id: number; status: "In Progress"; started_at: string; deadline_at: string; }
export interface CandidateReentryResponse {
  outcome: "Initial" | "Resumed" | "Session Active" | "Terminal";
  status: string;
  session_generation: number | null;
  deadline_at: string | null;
  remaining_seconds: number;
  current_question: { id: number; position: number; selected_option_id: number | null; [key: string]: unknown } | null;
  recording: { all_sources_ready: boolean; recovered: boolean; [key: string]: unknown } | null;
  connectivity: { internet_available: boolean; [key: string]: unknown } | null;
  interaction_permitted: boolean;
}

export function prepareCandidateAssessment(token: string, session: CandidateSession, signal?: AbortSignal) {
  return postCandidate<CandidatePrepareResponse>("/api/v1/candidates/assessment/prepare", { token, ...session }, signal);
}

export function startCandidateAssessment(token: string, session: CandidateSession, signal?: AbortSignal) {
  return postCandidate<CandidateStartResponse>("/api/v1/candidates/assessment/start", { token, ...session }, signal);
}

export function heartbeatCandidateAssessment(token: string, session: CandidateSession, signal?: AbortSignal) {
  return postCandidate<{ lease_expires_at: string; interaction_permitted: boolean }>("/api/v1/candidates/assessment/heartbeat", { token, ...session }, signal);
}

export function reenterCandidateAssessment(token: string, session: CandidateSession, signal?: AbortSignal) {
  return postCandidate<CandidateReentryResponse>("/api/v1/candidates/assessment/re-entry", { token, ...session }, signal);
}

export async function initializeCandidateRecording(
  token: string, session: CandidateSession, source: "webcam" | "screen",
) {
  return postCandidate(`/api/v1/candidates/recording-session`, { token, ...session, source }, undefined);
}

export async function startCandidateRecordingSource(
  token: string, session: CandidateSession, source: "webcam" | "screen", recovery = false,
) {
  return postCandidate<CandidateRecordingSessionUpdate>(`/api/v1/candidates/recording-session`, { token, ...session, source, status: recovery ? "Recording" : "Starting" }, undefined);
}

export async function reportCandidateRecordingInterruption(
  token: string, session: CandidateSession, source: "webcam" | "screen",
) {
  return postCandidate<CandidateRecordingSessionUpdate>(`/api/v1/candidates/recording-session`, { token, ...session, source, status: "Interrupted" }, undefined);
}

export async function saveCandidateAttemptEvent(
  token: string,
  session: CandidateSession,
  eventId: string,
  eventType: CandidateBrowserEventType,
  idleEnded = false,
) {
  return postCandidate<{ accepted: boolean; event_id: string; event_type: CandidateBrowserEventType; occurred_at: string | null; duration_seconds: number | null }>(
    "/api/v1/candidates/attempt-events",
    { token, ...session, event_id: eventId, event_type: eventType, idle_ended: idleEnded },
  );
}

export async function uploadCandidateRecordingChunk(
  token: string, session: CandidateSession, source: "webcam" | "screen", chunkIndex: number, blob: Blob,
) {
  const form = new FormData();
  form.append("token", token); form.append("session_id", session.session_id);
  form.append("session_generation", String(session.session_generation));
  form.append("source", source); form.append("chunk_index", String(chunkIndex));
  form.append("media", blob, `${source}-${chunkIndex}.webm`);
  const response = await fetch("/api/v1/candidates/recording-chunk", { method: "POST", body: form, cache: "no-store" });
  if (!response.ok) throw new CandidateApiError("Ù…Ø´Ú©Ù„ Ø¯Ø± Ø°Ø®ÛŒØ±Ù‡ Ø±Ú©ÙˆØ±Ø¯", response.status);
  return response.json() as Promise<{ accepted: boolean; status: string }>;
}

export async function finalizeCandidateRecording(
  token: string, session: CandidateSession, source: "webcam" | "screen",
) {
  const form = new FormData();
  form.append("token", token); form.append("session_id", session.session_id);
  form.append("session_generation", String(session.session_generation)); form.append("source", source);
  const response = await fetch("/api/v1/candidates/recording-finalize", { method: "POST", body: form, cache: "no-store" });
  if (!response.ok) throw new CandidateApiError("Ø±Ú©ÙˆØ±Ø¯ Ø°Ø®ÛŒØ±Ù‡ Ù†Ø´Ø¯", response.status);
  return response.json() as Promise<{ completed: boolean; status: string }>;
}

export interface CandidateSavedAnswer { selected_option_id: number | null; saved_at: string; }
export interface CandidateReview { total_questions: number; answered_questions: number; unanswered_questions: number; }
export interface CandidateSubmission { status: "Submitted"; submitted_at: string; unanswered_question_count: number; }

export function saveCandidateAnswer(token: string, session: CandidateSession, answer: { selected_option_id: number } | { clear: true }, signal?: AbortSignal) {
  return postCandidate<CandidateSavedAnswer>("/api/v1/candidates/answer", { token, ...session, answer }, signal);
}

export function nextCandidateQuestion(token: string, session: CandidateSession, signal?: AbortSignal) {
  return postCandidate<{ position: number; is_final: boolean; question: unknown }>("/api/v1/candidates/next-question", { token, ...session }, signal);
}

export function getCandidateReview(token: string, session: CandidateSession, signal?: AbortSignal) {
  return postCandidate<CandidateReview>("/api/v1/candidates/pre-submission-review", { token, ...session }, signal);
}

export function submitCandidateAssessment(token: string, session: CandidateSession, signal?: AbortSignal) {
  return postCandidate<CandidateSubmission>("/api/v1/candidates/submission", { token, ...session }, signal);
}

/**
 * Outcomes the Backend may report for an invitation token.
 *
 * Mirrors `InvitationValidationOutcome` in
 * `backend/app/schemas/invitation_validation.py`. The Backend answers 200 for
 * every one of these, including an invalid token, so the outcome — not the HTTP
 * status — is what decides whether the invitation is usable.
 */
export type InvitationOutcome =
  | "Invalid Token"
  | "Not Yet Active"
  | "Expired"
  | "Cancelled"
  | "Eligible"
  | "In Progress"
  | "Terminal Attempt";
/** Only `Eligible` means the candidate may start the assessment. */
export const USABLE_INVITATION_OUTCOME: InvitationOutcome = "Eligible";

const OUTCOME_MESSAGES: Record<Exclude<InvitationOutcome, "Eligible">, string> = {
  "Invalid Token": "دعوت‌نامه معتبر نیست.",
  "Not Yet Active": "زمان شروع این آزمون هنوز فرا نرسیده است.",
  Expired: "مهلت این دعوت‌نامه به پایان رسیده است.",
  Cancelled: "این دعوت‌نامه لغو شده است.",
  "In Progress": "این آزمون در حال انجام است و ورود مجدد امکان‌پذیر نیست.",
  "Terminal Attempt": "این آزمون قبلاً به پایان رسیده و ورود مجدد امکان‌پذیر نیست.",
};

/** A candidate-facing message for an outcome that does not permit entry. */
export function describeUnusableOutcome(outcome: InvitationOutcome): string {
  if (outcome === "Eligible") return "";
  return OUTCOME_MESSAGES[outcome] ?? "دعوت‌نامه معتبر نیست.";
}

/**
 * What the Backend will tell a candidate about their own invitation.
 *
 * Mirrors `InvitationValidationResponse` in
 * `backend/app/schemas/candidate_invitation.py`: exam name and duration come
 * from the exam, not from the template, and no candidate, template, or answer
 * data is included.
 */
export interface InvitationValidation {
  outcome: InvitationOutcome;
  exam_name: string | null;
  exam_duration_minutes: number | null;
  exam_available_from: string | null;
  exam_available_until: string | null;
  invitation_expires_at: string | null;
  attempt_deadline_at: string | null;
  /**
   * Availability flags, never values. Present only for `Eligible` and
   * `In Progress`; absent for every refusal so a dead link cannot be used to
   * learn which contact details HR recorded.
   */
  has_phone?: boolean | null;
  has_email?: boolean | null;
}

export type CandidateIdentityVerificationOutcome = "Verified" | "Mismatch" | "Locked";

export interface CandidateIdentityVerificationResponse {
  outcome: CandidateIdentityVerificationOutcome;
  /** Present only with `Locked`: remaining lockout seconds from the server. */
  retry_after_seconds?: number | null;
}

export interface CandidateConsentSubmissionResponse {
  accepted: true;
  accepted_at: string;
}

/** Validate an invitation token. Body is `{"token": ...}` and nothing else. */
export async function validateCandidateInvitation(
  token: string,
  signal?: AbortSignal,
): Promise<InvitationValidation> {
  if (token.length === 0) {
    throw new CandidateApiError("توکن دعوت‌نامه در دسترس نیست.", 401);
  }

  let response: Response;
  try {
    response = await fetch("/api/v1/candidates/invitations/validate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token }),
      cache: "no-store",
      signal,
    });
  } catch {
    throw new CandidateApiError("ارتباط با سرویس آزمون برقرار نشد.", 0);
  }

  if (!response.ok) {
    throw new CandidateApiError(
      response.status === 404
        ? "دعوت‌نامه معتبر نیست."
        : `بررسی دعوت‌نامه با خطای ${response.status} مواجه شد.`,
      response.status,
    );
  }

  return (await response.json()) as InvitationValidation;
}

/**
 * Verify the contact identifiers registered for the invitation.
 *
 * The Backend answers 200 for every identity outcome, including `Mismatch` and
 * `Locked`, so a non-2xx response means the request itself was not usable:
 * 400 for structurally unusable input (for example a national-format phone
 * with no region) and 422 for a body that failed schema validation. Both are
 * reported with the same generic message, which never says which field was
 * wrong, and neither is presented as a network failure.
 */
export async function verifyCandidateIdentity(
  payload: {
    token: string;
    email?: string;
    phone?: string;
    phone_region?: string;
  },
  signal?: AbortSignal,
): Promise<CandidateIdentityVerificationResponse> {
  if (payload.token.length === 0) {
    throw new CandidateApiError("توکن دعوت‌نامه در دسترس نیست.", 401);
  }

  let response: Response;
  try {
    response = await fetch("/api/v1/candidates/identity-verification", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      cache: "no-store",
      signal,
    });
  } catch {
    throw new CandidateApiError("ارتباط با سرویس آزمون برقرار نشد.", 0);
  }

  if (!response.ok) {
    throw new CandidateApiError(
      response.status === 400 || response.status === 422
        ? "اطلاعات واردشده برای احراز هویت معتبر نیست."
        : "احراز هویت امکان‌پذیر نیست.",
      response.status,
    );
  }

  return (await response.json()) as CandidateIdentityVerificationResponse;
}

/** Record the candidate's affirmative consent for the invitation. */
export async function submitCandidateConsent(
  token: string,
  signal?: AbortSignal,
): Promise<CandidateConsentSubmissionResponse> {
  if (token.length === 0) {
    throw new CandidateApiError("توکن دعوت‌نامه در دسترس نیست.", 401);
  }

  let response: Response;
  try {
    response = await fetch("/api/v1/candidates/consent", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token, accepted: true }),
      cache: "no-store",
      signal,
    });
  } catch {
    throw new CandidateApiError("ارتباط با سرویس آزمون برقرار نشد.", 0);
  }

  if (!response.ok) {
    throw new CandidateApiError(
      response.status === 422
        ? "درخواست رضایت‌نامه معتبر نیست."
        : "رضایت‌نامه برای این دعوت‌نامه قابل ثبت نیست.",
      response.status,
    );
  }

  return (await response.json()) as CandidateConsentSubmissionResponse;
}
