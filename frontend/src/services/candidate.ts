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

/** Outcomes the Backend may report for an invitation token. */
export type InvitationOutcome =
  | "Eligible"
  | "In Progress"
  | "Submitted"
  | "Timed Out"
  | "Interrupted"
  | "Cancelled"
  | "Expired"
  | "Invalid";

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

/** Validate an invitation token. Body is `{"token": ...}` and nothing else. */
export async function validateCandidateInvitation(
  token: string,
  signal?: AbortSignal,
): Promise<InvitationValidation> {
  if (!token.trim()) {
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
