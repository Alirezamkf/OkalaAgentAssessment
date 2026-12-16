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

export interface AssistantChatResponse {
  answer: string;
  report_attempt_ids: number[];
  requires_exam_template_selection: boolean;
  agent_unavailable: boolean;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

export function resolveAssistantExamTemplateId(
  value: string,
  availableTemplateIds: readonly number[],
): number | null {
  if (!value) return null;
  const templateId = Number(value);
  return Number.isSafeInteger(templateId) &&
    templateId > 0 &&
    availableTemplateIds.includes(templateId)
    ? templateId
    : null;
}

export async function sendAssistantChatMessage(
  message: string,
  examTemplateId?: number,
): Promise<AssistantChatResponse> {
  if (
    examTemplateId !== undefined &&
    (!Number.isSafeInteger(examTemplateId) || examTemplateId < 1)
  ) {
    throw new AssistantChatError("invalid-request");
  }

  let response: Response;
  try {
    response = await authenticatedApiRequest("/api/v1/assistant/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message,
        ...(examTemplateId === undefined ? {} : { exam_template_id: examTemplateId }),
      }),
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
    payload.answer.length > 16000 ||
    (payload.report_attempt_ids !== undefined &&
      (!Array.isArray(payload.report_attempt_ids) ||
        !payload.report_attempt_ids.every(
          (id) => Number.isSafeInteger(id) && Number(id) > 0,
        ))) ||
    (payload.requires_exam_template_selection !== undefined &&
      typeof payload.requires_exam_template_selection !== "boolean") ||
    (payload.agent_unavailable !== undefined && typeof payload.agent_unavailable !== "boolean")
  ) {
    throw new AssistantChatError("service");
  }

  return {
    answer: payload.answer,
    report_attempt_ids: (payload.report_attempt_ids as number[] | undefined) ?? [],
    requires_exam_template_selection: payload.requires_exam_template_selection === true,
    agent_unavailable: payload.agent_unavailable === true,
  };
}
