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
}

export type CandidateIdentityVerificationOutcome = "Verified" | "Mismatch";

export interface CandidateIdentityVerificationResponse {
  outcome: CandidateIdentityVerificationOutcome;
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

/** Verify the contact identifiers registered for the invitation. */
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
    throw new CandidateApiError("ØªÙˆÚ©Ù† Ø¯Ø¹ÙˆØªâ€ŒÙ†Ø§Ù…Ù‡ Ø¯Ø± Ø¯Ø³ØªØ±Ø³ Ù†ÛŒØ³Øª.", 401);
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
    throw new CandidateApiError("Ø§Ø±ØªØ¨Ø§Ø· Ø¨Ø§ Ø³Ø±ÙˆÛŒØ³ Ø¢Ø²Ù…ÙˆÙ† Ø¨Ø±Ù‚Ø±Ø§Ø± Ù†Ø´Ø¯.", 0);
  }

  if (!response.ok) {
    throw new CandidateApiError(
      response.status === 422
        ? "Ø§Ø·Ù„Ø§Ø¹Ø§Øª Ø§Ø­Ø±Ø§Ø² Ù‡ÙˆÛŒØª Ù†Ø§Ù…Ø¹ØªØ¨Ø± Ø§Ø³Øª."
        : "Ø§Ø­Ø±Ø§Ø² Ù‡ÙˆÛŒØª Ø§Ù…Ú©Ø§Ù†â€ŒÙ¾Ø°ÛŒØ± Ù†ÛŒØ³Øª.",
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
