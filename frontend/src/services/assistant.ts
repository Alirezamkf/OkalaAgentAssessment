import { authenticatedApiRequest } from "@/lib/staffAuth";

export type AssistantChatErrorKind =
  | "authentication"
  | "invalid-request"
  | "timeout"
  | "network"
  | "service";

export class AssistantChatError extends Error {
  constructor(readonly kind: AssistantChatErrorKind) {
    super(kind);
    this.name = "AssistantChatError";
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

export function resolveAssistantExamId(
  value: string,
  availableExamIds: readonly number[],
): number | null {
  if (!value) return null;
  const examId = Number(value);
  return Number.isSafeInteger(examId) &&
    examId > 0 &&
    availableExamIds.includes(examId)
    ? examId
    : null;
}

export async function sendAssistantChatMessage(
  message: string,
  examId: number,
): Promise<string> {
  if (!Number.isSafeInteger(examId) || examId < 1) {
    throw new AssistantChatError("invalid-request");
  }

  let response: Response;
  try {
    response = await authenticatedApiRequest("/api/v1/assistant/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message, exam_id: examId }),
      cache: "no-store",
    });
  } catch {
    throw new AssistantChatError("network");
  }

  if (!response.ok) {
    if (response.status === 401) throw new AssistantChatError("authentication");
    if (response.status === 422) throw new AssistantChatError("invalid-request");
    if (response.status === 504) throw new AssistantChatError("timeout");
    throw new AssistantChatError("service");
  }

  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    throw new AssistantChatError("service");
  }

  if (
    !isRecord(payload) ||
    typeof payload.answer !== "string" ||
    !payload.answer.trim() ||
    payload.answer.length > 16000
  ) {
    throw new AssistantChatError("service");
  }

  return payload.answer;
}
