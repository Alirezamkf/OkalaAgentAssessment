/**
 * Candidate-facing question image retrieval.
 *
 * The only route a candidate has is:
 *
 *   POST /api/v1/candidates/question-images/{image_reference}
 *   body: { "token": "<invitation bearer token>" }
 *
 * The token travels in the JSON body, never in the URL, because a bearer
 * credential in a path lands in browser history, proxy logs, and `Referer`
 * headers. The image reference stays in the path: it is not a credential, and
 * it is worthless without the token.
 *
 * Authorization is entirely the Backend's. The route resolves the token to its
 * invitation, requires an attempt that validly started (or already ran and
 * ended), and binds the reference to a snapshot question in that attempt's own
 * persisted order. Every refusal is an indistinguishable `404`, so this client
 * cannot and must not try to tell "missing" from "not yours" apart.
 *
 * This module deliberately does not use `authenticatedApiRequest`: a candidate
 * has no staff session, and sending a staff token on a candidate route would be
 * wrong. It also never falls back to a public storage URL or a data URL.
 */

export class CandidateQuestionImageError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "CandidateQuestionImageError";
  }
}

/**
 * Fetch one question image for the holder of an invitation token.
 *
 * Returns a Blob suitable for `URL.createObjectURL`. A `404` is reported as
 * "not available" without further detail, matching the Backend's single
 * non-disclosing refusal.
 */
export async function fetchCandidateQuestionImage(
  invitationToken: string,
  imageReference: string,
  session: { session_id: string; session_generation: number },
  signal?: AbortSignal,
): Promise<Blob> {
  if (!invitationToken.trim()) {
    throw new CandidateQuestionImageError("توکن دعوت‌نامه در دسترس نیست.", 401);
  }

  let response: Response;
  try {
    response = await fetch(
      `/api/v1/candidates/question-images/${encodeURIComponent(imageReference)}`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: invitationToken, ...session }),
        cache: "no-store",
        signal,
      },
    );
  } catch {
    throw new CandidateQuestionImageError("ارتباط با سرویس تصویر سؤال برقرار نشد.", 0);
  }

  if (!response.ok) {
    throw new CandidateQuestionImageError(
      response.status === 404
        ? "تصویر این سؤال در دسترس نیست."
        : `دریافت تصویر با خطای ${response.status} مواجه شد.`,
      response.status,
    );
  }

  const contentType = response.headers.get("content-type");
  if (contentType !== "image/png" && contentType !== "image/jpeg") {
    throw new CandidateQuestionImageError("نوع تصویر دریافتی معتبر نیست.", 502);
  }
  return response.blob();
}
