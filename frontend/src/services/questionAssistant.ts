import { authenticatedApiRequest } from "@/lib/staffAuth";

export type QuestionAssistantErrorKind =
  | "authentication"
  | "invalid-request"
  | "timeout"
  | "network"
  | "service";

/** One conversation turn sent to the Backend. Mirrors the backend schema. */
export interface QuestionAssistantTurn {
  role: "user" | "assistant";
  content: string;
}

export class QuestionAssistantError extends Error {
  constructor(readonly kind: QuestionAssistantErrorKind) {
    super(kind);
    this.name = "QuestionAssistantError";
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

/**
 * Send the full conversation to the Question Assistant and return the latest
 * answer. The conversation is held by the caller (component state only) and is
 * never persisted here.
 */
export async function sendQuestionAssistantMessage(
  messages: QuestionAssistantTurn[],
): Promise<string> {
  let response: Response;
  try {
    response = await authenticatedApiRequest("/api/v1/question-assistant/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ messages }),
      cache: "no-store",
    });
  } catch {
    throw new QuestionAssistantError("network");
  }

  if (!response.ok) {
    if (response.status === 401) throw new QuestionAssistantError("authentication");
    if (response.status === 422) throw new QuestionAssistantError("invalid-request");
    if (response.status === 504) throw new QuestionAssistantError("timeout");
    throw new QuestionAssistantError("service");
  }

  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    throw new QuestionAssistantError("service");
  }

  if (
    !isRecord(payload) ||
    typeof payload.answer !== "string" ||
    !payload.answer.trim() ||
    payload.answer.length > 16000
  ) {
    throw new QuestionAssistantError("service");
  }

  return payload.answer;
}