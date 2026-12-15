/**
 * Exam template, template question, and question image API client.
 *
 * Every function here talks to the Backend routes that already exist:
 *
 *   GET    /api/v1/exam-templates
 *   POST   /api/v1/exam-templates
 *   GET    /api/v1/exam-templates/{template_id}
 *   PATCH  /api/v1/exam-templates/{template_id}
 *   DELETE /api/v1/exam-templates/{template_id}
 *   GET    /api/v1/exam-templates/{template_id}/questions
 *   POST   /api/v1/exam-templates/{template_id}/questions
 *   PATCH  /api/v1/exam-templates/{template_id}/questions/{question_id}
 *   DELETE /api/v1/exam-templates/{template_id}/questions/{question_id}
 *   POST   /api/v1/question-images
 *   GET    /api/v1/question-images/{image_reference}
 *
 * Requests go through `authenticatedApiRequest`, which attaches the staff
 * bearer token and refuses any target outside the same-origin `/api/v1/`
 * surface. Nothing here persists business data locally: the Backend is the
 * only source of truth for templates and questions.
 *
 * Response parsing is strict. A payload that does not match the declared
 * contract raises instead of being coerced, so a contract drift surfaces as a
 * visible error rather than as silently wrong UI state.
 */

import { authenticatedApiRequest } from "@/lib/staffAuth";
import type { ExamTemplate, TemplateQuestion, TemplateQuestionOption } from "@/types";

/** Backend caps `page_size` at 100 (`MAX_PAGE_SIZE` in the listing service). */
export const TEMPLATE_PAGE_SIZE = 20;

/** Backend `ExamTemplate.name` is `String(200)`. */
export const TEMPLATE_NAME_MAX_LENGTH = 200;

/** Backend `question_text` is capped at 10000 characters. */
export const QUESTION_TEXT_MAX_LENGTH = 10000;

/** Backend `option_text` is capped at 4000 characters. */
export const OPTION_TEXT_MAX_LENGTH = 4000;

/** Backend enforces 2 to 6 options inclusive. */
export const MIN_OPTIONS = 2;
export const MAX_OPTIONS = 6;

/**
 * Backend default `QUESTION_IMAGE_MAX_BYTES` (5 MB). Used only to reject an
 * obviously oversized file before it is uploaded; the Backend still validates
 * the real content, format, and pixel count.
 */
export const QUESTION_IMAGE_MAX_BYTES = 5 * 1024 * 1024;

export const QUESTION_IMAGE_ACCEPTED_TYPES = ["image/png", "image/jpeg"] as const;

export interface ExamTemplateListResponse {
  items: ExamTemplate[];
  total: number;
  page: number;
  page_size: number;
}

export interface ExamTemplateCreateRequest {
  name: string;
  description?: string | null;
}

export interface ExamTemplateUpdateRequest {
  name?: string;
  description?: string | null;
}

export interface TemplateQuestionOptionInput {
  option_text: string;
  position: number;
  is_correct: boolean;
}

export interface TemplateQuestionCreateRequest {
  question_text: string;
  score: number;
  image_reference?: string | null;
  position: number;
  options: TemplateQuestionOptionInput[];
}

/**
 * PATCH body for a question.
 *
 * The Backend distinguishes three states per field: omitted leaves the
 * persisted value untouched, an explicit `null` clears a nullable column
 * (`image_reference` only), and a supplied value replaces it. `options` is a
 * complete replacement when supplied, never an option-level patch.
 */
export interface TemplateQuestionUpdateRequest {
  question_text?: string;
  score?: number;
  image_reference?: string | null;
  position?: number;
  options?: TemplateQuestionOptionInput[];
}

export interface QuestionImageUploadResponse {
  image_reference: string;
  image_url: string;
}

export class ExamTemplateApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "ExamTemplateApiError";
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isSafePositiveInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

function isNonNegativeInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

const TEMPLATE_FAILURE_MESSAGES: Record<string, string> = {
  Forbidden: "شما مجوز انجام این عملیات را ندارید.",
  "Exam template not found": "قالب آزمون موردنظر پیدا نشد.",
  "Exam template is invalid": "اطلاعات قالب آزمون معتبر نیست.",
  "Exam template is still in use": "این قالب در یک آزمون استفاده شده و قابل حذف نیست.",
  "Exam template could not be created": "ایجاد قالب آزمون انجام نشد.",
  "Exam templates could not be listed": "دریافت فهرست قالب‌های آزمون انجام نشد.",
  "Exam template could not be read": "دریافت اطلاعات قالب آزمون انجام نشد.",
  "Exam template could not be updated": "به‌روزرسانی قالب آزمون انجام نشد.",
  "Exam template could not be deleted": "حذف قالب آزمون انجام نشد.",
  "Question image storage is unavailable": "فضای ذخیره‌سازی تصویر در دسترس نیست.",
  "Question image not found": "تصویر سؤال پیدا نشد.",
  "Image upload must not be empty": "فایل تصویر انتخاب نشده است.",
  "Only PNG and JPEG images are supported": "فقط تصویرهای PNG یا JPEG مجاز هستند.",
  "Image dimensions are invalid": "ابعاد تصویر معتبر نیست.",
  "Image dimensions exceed the allowed limit": "ابعاد تصویر از حد مجاز بیشتر است.",
  "Image content is invalid or unsupported": "محتوای تصویر معتبر نیست یا پشتیبانی نمی‌شود.",
  "Image upload exceeds the size limit": "حجم تصویر از حد مجاز بیشتر است.",
};

const TEMPLATE_VALIDATION_MESSAGES: Record<string, string> = {
  "Field required": "تکمیل این فیلد الزامی است.",
  "Value error, Template name must not be blank": "نام قالب آزمون را وارد کنید.",
  "Value error, name must not be null": "نام قالب آزمون را وارد کنید.",
  "Value error, Question text must not be blank": "متن سؤال را وارد کنید.",
  "Value error, Option text must not be blank": "متن گزینه را وارد کنید.",
  "Value error, Question image reference must not be blank": "تصویر انتخاب‌شده معتبر نیست.",
  "Value error, Exactly one option must be correct": "برای هر سؤال دقیقاً یک گزینه‌ی صحیح انتخاب کنید.",
};

/**
 * Turn a failed response into a message the UI can show.
 *
 * FastAPI reports its own validation failures as `detail: [{loc, msg, type}]`
 * and the template/question routes report domain failures as a fixed
 * `detail: "..."` string. Both shapes are surfaced, because a validation error
 * the Backend produced is more useful than a generic status message.
 */
function describeFailure(payload: unknown, status: number): string {
  if (isRecord(payload) && "detail" in payload) {
    const detail = payload.detail;
    if (typeof detail === "string" && detail.trim()) {
      return TEMPLATE_FAILURE_MESSAGES[detail] ?? `عملیات قالب آزمون انجام نشد (کد ${status}).`;
    }
    if (Array.isArray(detail)) {
      const messages = detail
        .map((entry) => {
          if (!isRecord(entry)) return null;
          const field = Array.isArray(entry.loc)
            ? entry.loc.filter((part) => typeof part === "string").join(".")
            : "";
          const msg = typeof entry.msg === "string" ? entry.msg : null;
          if (!msg) return null;
          const translated =
            TEMPLATE_VALIDATION_MESSAGES[msg] ??
            (msg.startsWith("Input should be ") || msg.startsWith("String should have ")
              ? "مقدار واردشده با شرایط این فیلد مطابقت ندارد."
              : "مقدار واردشده معتبر نیست.");
          const fields: Record<string, string> = {
            body: "اطلاعات واردشده",
            name: "نام قالب",
            description: "توضیحات قالب",
            question_text: "متن سؤال",
            score: "امتیاز سؤال",
            image_reference: "تصویر سؤال",
            position: "ترتیب سؤال یا گزینه",
            options: "گزینه‌های سؤال",
            option_text: "متن گزینه",
            is_correct: "گزینه صحیح",
          };
          return field ? `${fields[field] ?? "اطلاعات واردشده"}: ${translated}` : translated;
        })
        .filter((message): message is string => Boolean(message));
      if (messages.length > 0) return messages.join(" | ");
    }
  }
  return `درخواست با خطای ${status} مواجه شد.`;
}

async function readPayload(response: Response): Promise<unknown> {
  const text = await response.text();
  if (!text) return null;
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return null;
  }
}

async function requestJson<T>(
  path: string,
  init: RequestInit,
  parse: (payload: unknown) => T,
): Promise<T> {
  const response = await authenticatedApiRequest(path, init);
  const payload = await readPayload(response);
  if (!response.ok) {
    throw new ExamTemplateApiError(describeFailure(payload, response.status), response.status);
  }
  return parse(payload);
}

function parseTemplateOption(payload: unknown): TemplateQuestionOption {
  if (
    !isRecord(payload) ||
    !isSafePositiveInteger(payload.id) ||
    typeof payload.option_text !== "string" ||
    !isSafePositiveInteger(payload.position) ||
    typeof payload.is_correct !== "boolean"
  ) {
    throw new ExamTemplateApiError("اطلاعات یکی از گزینه‌های سؤال معتبر نیست.", 502);
  }
  return {
    id: payload.id,
    option_text: payload.option_text,
    position: payload.position,
    is_correct: payload.is_correct,
  };
}

function parseTemplateQuestion(payload: unknown): TemplateQuestion {
  if (
    !isRecord(payload) ||
    !isSafePositiveInteger(payload.id) ||
    typeof payload.question_text !== "string" ||
    !isSafePositiveInteger(payload.score) ||
    (payload.image_reference !== null && typeof payload.image_reference !== "string") ||
    !isSafePositiveInteger(payload.position) ||
    !Array.isArray(payload.options)
  ) {
    throw new ExamTemplateApiError("اطلاعات یکی از سؤالات قالب معتبر نیست.", 502);
  }
  return {
    id: payload.id,
    question_text: payload.question_text,
    score: payload.score,
    image_reference: payload.image_reference,
    position: payload.position,
    options: payload.options.map(parseTemplateOption),
  };
}

function parseTemplate(payload: unknown): ExamTemplate {
  if (
    !isRecord(payload) ||
    !isSafePositiveInteger(payload.id) ||
    typeof payload.name !== "string" ||
    (payload.description !== null && typeof payload.description !== "string") ||
    !isSafePositiveInteger(payload.created_by_hr_user_id) ||
    typeof payload.created_at !== "string" ||
    typeof payload.updated_at !== "string" ||
    !isNonNegativeInteger(payload.question_count)
  ) {
    throw new ExamTemplateApiError("اطلاعات قالب آزمون معتبر نیست.", 502);
  }
  return {
    id: payload.id,
    name: payload.name,
    description: payload.description,
    created_by_hr_user_id: payload.created_by_hr_user_id,
    created_at: payload.created_at,
    updated_at: payload.updated_at,
    question_count: payload.question_count,
  };
}

function parseTemplateList(payload: unknown): ExamTemplateListResponse {
  if (
    !isRecord(payload) ||
    !Array.isArray(payload.items) ||
    !isNonNegativeInteger(payload.total) ||
    !isSafePositiveInteger(payload.page) ||
    !isSafePositiveInteger(payload.page_size)
  ) {
    throw new ExamTemplateApiError("پاسخ فهرست قالب‌ها معتبر نیست.", 502);
  }
  return {
    items: payload.items.map(parseTemplate),
    total: payload.total,
    page: payload.page,
    page_size: payload.page_size,
  };
}

function jsonBody(method: string, body: unknown): RequestInit {
  return {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
}

export function listExamTemplates(
  query: { page?: number; page_size?: number } = {},
  signal?: AbortSignal,
): Promise<ExamTemplateListResponse> {
  const params = new URLSearchParams();
  if (query.page !== undefined) params.set("page", String(query.page));
  params.set("page_size", String(query.page_size ?? TEMPLATE_PAGE_SIZE));
  return requestJson(
    `/api/v1/exam-templates?${params.toString()}`,
    { method: "GET", signal },
    parseTemplateList,
  );
}

export function getExamTemplate(
  templateId: number,
  signal?: AbortSignal,
): Promise<ExamTemplate> {
  return requestJson(
    `/api/v1/exam-templates/${templateId}`,
    { method: "GET", signal },
    parseTemplate,
  );
}

export function createExamTemplate(
  request: ExamTemplateCreateRequest,
): Promise<ExamTemplate> {
  return requestJson(
    "/api/v1/exam-templates",
    jsonBody("POST", request),
    parseTemplate,
  );
}

export function updateExamTemplate(
  templateId: number,
  request: ExamTemplateUpdateRequest,
): Promise<ExamTemplate> {
  return requestJson(
    `/api/v1/exam-templates/${templateId}`,
    jsonBody("PATCH", request),
    parseTemplate,
  );
}

/**
 * Delete a template.
 *
 * The route answers `204 No Content`, so there is no body to parse. A `409`
 * means an Exam still references the template; the message is surfaced as-is
 * because the caller has to remove or reassign those exams first.
 */
export async function deleteExamTemplate(templateId: number): Promise<void> {
  const response = await authenticatedApiRequest(`/api/v1/exam-templates/${templateId}`, {
    method: "DELETE",
  });
  if (response.ok) return;
  const payload = await readPayload(response);
  throw new ExamTemplateApiError(describeFailure(payload, response.status), response.status);
}

export function listTemplateQuestions(
  templateId: number,
  signal?: AbortSignal,
): Promise<TemplateQuestion[]> {
  return requestJson(
    `/api/v1/exam-templates/${templateId}/questions`,
    { method: "GET", signal },
    (payload) => {
      if (!Array.isArray(payload)) {
        throw new ExamTemplateApiError("پاسخ فهرست سؤالات معتبر نیست.", 502);
      }
      return payload.map(parseTemplateQuestion);
    },
  );
}

export function createTemplateQuestion(
  templateId: number,
  request: TemplateQuestionCreateRequest,
): Promise<TemplateQuestion> {
  return requestJson(
    `/api/v1/exam-templates/${templateId}/questions`,
    jsonBody("POST", request),
    parseTemplateQuestion,
  );
}

export function updateTemplateQuestion(
  templateId: number,
  questionId: number,
  request: TemplateQuestionUpdateRequest,
): Promise<TemplateQuestion> {
  return requestJson(
    `/api/v1/exam-templates/${templateId}/questions/${questionId}`,
    jsonBody("PATCH", request),
    parseTemplateQuestion,
  );
}

export async function deleteTemplateQuestion(
  templateId: number,
  questionId: number,
): Promise<void> {
  const response = await authenticatedApiRequest(
    `/api/v1/exam-templates/${templateId}/questions/${questionId}`,
    { method: "DELETE" },
  );
  if (response.ok) return;
  const payload = await readPayload(response);
  throw new ExamTemplateApiError(describeFailure(payload, response.status), response.status);
}

/**
 * Upload a question image as multipart/form-data.
 *
 * The field name is `file`, which is what the Backend route declares
 * (`file: UploadFile = File(...)`). The Content-Type header is deliberately not
 * set: the browser has to add the multipart boundary itself.
 *
 * The returned `image_reference` is the opaque identifier to store on the
 * question. It is never a data URL, a filesystem path, or a public URL.
 */
export function uploadQuestionImage(file: File): Promise<QuestionImageUploadResponse> {
  const body = new FormData();
  body.append("file", file);
  return requestJson(
    "/api/v1/question-images",
    { method: "POST", body },
    (payload) => {
      if (
        !isRecord(payload) ||
        typeof payload.image_reference !== "string" ||
        !payload.image_reference ||
        typeof payload.image_url !== "string"
      ) {
        throw new ExamTemplateApiError("پاسخ بارگذاری تصویر معتبر نیست.", 502);
      }
      return {
        image_reference: payload.image_reference,
        image_url: payload.image_url,
      };
    },
  );
}

/**
 * Fetch a stored question image for an authenticated HR identity.
 *
 * Returns a Blob so the caller can hand it to `URL.createObjectURL`. The route
 * requires the staff bearer token, so a plain `<img src>` cannot be used: the
 * bytes have to be fetched through the authenticated request path.
 */
export async function fetchQuestionImage(
  imageReference: string,
  signal?: AbortSignal,
): Promise<Blob> {
  const response = await authenticatedApiRequest(
    `/api/v1/question-images/${encodeURIComponent(imageReference)}`,
    { method: "GET", signal },
  );
  if (!response.ok) {
    throw new ExamTemplateApiError(
      response.status === 404
        ? "تصویر سؤال یافت نشد یا در دسترس نیست."
        : `دریافت تصویر با خطای ${response.status} مواجه شد.`,
      response.status,
    );
  }
  const contentType = response.headers.get("content-type");
  if (contentType !== "image/png" && contentType !== "image/jpeg") {
    throw new ExamTemplateApiError("نوع تصویر دریافتی معتبر نیست.", 502);
  }
  return response.blob();
}

/**
 * Client-side pre-check before an upload.
 *
 * This is a courtesy check only: the Backend decodes the bytes with Pillow and
 * is the authority on format, size, and pixel count. Returning a message here
 * just avoids a pointless round trip for an obviously invalid file.
 */
export function validateQuestionImageFile(file: File): string | null {
  if (
    !QUESTION_IMAGE_ACCEPTED_TYPES.includes(
      file.type as (typeof QUESTION_IMAGE_ACCEPTED_TYPES)[number],
    )
  ) {
    return "فقط تصاویر PNG یا JPEG مجاز هستند.";
  }
  if (file.size > QUESTION_IMAGE_MAX_BYTES) {
    return "حجم تصویر نباید بیشتر از ۵ مگابایت باشد.";
  }
  return null;
}
