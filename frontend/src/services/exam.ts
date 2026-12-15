/**
 * Exam, invitation, and candidate-listing API client.
 *
 * Every function here talks to a Backend route that already exists:
 *
 *   GET  /api/v1/exams
 *   POST /api/v1/exams
 *   POST /api/v1/exams/{exam_id}/publication
 *   POST /api/v1/exams/{exam_id}/invitations
 *   POST /api/v1/exams/{exam_id}/cancellation
 *   GET  /api/v1/exams/{exam_id}/candidates
 *
 * Two contract facts drive the shape of this module:
 *
 * 1. `ExamCandidateSummary` carries no invitation id and no token. The Backend
 *    persists only a SHA-256 digest of the invitation token and returns the raw
 *    token exactly once, in the registration response. A candidate row therefore
 *    cannot be turned back into a usable invitation link, and this client does
 *    not pretend otherwise.
 *
 * 2. The Backend composes no URL. It returns `invitation_token` and nothing
 *    else, because the approved PRD defines no candidate route or link base.
 *    `buildInvitationUrl` is the single place the Frontend turns a token into a
 *    link, and it derives the origin from the running application.
 *
 * Requests go through `authenticatedApiRequest`, which attaches the staff bearer
 * token and refuses any target outside the same-origin `/api/v1/` surface.
 */

import { authenticatedApiRequest } from "@/lib/staffAuth";

/** Backend `ExamCreateRequest.duration_minutes`: 20 through 25, default 25. */
export const MIN_EXAM_DURATION_MINUTES = 20;
export const MAX_EXAM_DURATION_MINUTES = 25;
export const DEFAULT_EXAM_DURATION_MINUTES = 25;

/** `Exam.name` is normalized and capped at 200 characters by the Backend. */
export const EXAM_NAME_MAX_LENGTH = 200;

/** Mirrors `ExamStatus` in `backend/app/models/exam.py`. */
export type ExamStatus = "Created" | "Published" | "Cancelled";

/** Mirrors `InvitationStatus` in `backend/app/models/exam_invitation.py`. */
export type InvitationStatus = "Pending" | "Accepted" | "Expired" | "Cancelled";

/** Mirrors `AttemptStatus` in `backend/app/models/assessment_attempt.py`. */
export type AttemptStatus =
  | "Not Started"
  | "In Progress"
  | "Submitted"
  | "Timed Out"
  | "Interrupted"
  | "Cancelled";

/** `ExamListingResponse`: the safe exam fields the HR listing exposes. */
export interface ExamListing {
  id: number;
  name: string;
  status: ExamStatus;
  duration_minutes: number;
  available_from: string;
  available_until: string;
}

/** `ExamResponse`: what creation, publication, and cancellation return. */
export interface ExamRecord {
  id: number;
  name: string;
  exam_template_id: number | null;
  duration_minutes: number;
  available_from: string;
  available_until: string;
  status: ExamStatus;
}

/**
 * `ExamCandidateSummary`: the permitted HR-facing fields for one invitee.
 *
 * There is deliberately no invitation id and no token here. The Backend never
 * exposes them after registration.
 */
export interface ExamCandidateSummary {
  first_name: string;
  last_name: string;
  email: string | null;
  phone: string | null;
  invitation_status: InvitationStatus;
  attempt_status: AttemptStatus | null;
}

/** `CandidateInvitationResponse`: the raw token, returned exactly once. */
export interface CandidateInvitation {
  invitation_id: number;
  exam_id: number;
  candidate_name: string;
  email: string | null;
  phone: string | null;
  candidate_reused: boolean;
  invitation_token: string;
}

export interface ExamCreateRequest {
  name: string;
  exam_template_id: number;
  duration_minutes: number;
  available_from: string;
  available_until: string;
}

export interface CandidateInvitationRequest {
  exam_id: number;
  first_name: string;
  last_name: string;
  email?: string | null;
  phone?: string | null;
  phone_region?: string | null;
  exam_template_question_ids: number[];
}

export class ExamApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "ExamApiError";
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isSafePositiveInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

function isNullableString(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

const EXAM_FAILURE_MESSAGES: Record<string, string> = {
  Conflict: "این عملیات با وضعیت فعلی آزمون سازگار نیست.",
  Forbidden: "شما مجوز انجام این عملیات را ندارید.",
  "Exam could not be created": "ایجاد آزمون انجام نشد.",
  "Exam not found": "آزمون موردنظر پیدا نشد.",
  "Exam template not found": "قالب آزمون موردنظر پیدا نشد.",
  "Exam configuration is locked": "تنظیمات این آزمون دیگر قابل تغییر نیست.",
  "Exam configuration is invalid": "تنظیمات آزمون معتبر نیست.",
  "Exam could not be updated": "به‌روزرسانی آزمون انجام نشد.",
  "Exam is not eligible for publication": "این آزمون شرایط انتشار را ندارد.",
  "Exam could not be published": "انتشار آزمون انجام نشد.",
  "Exam could not be cancelled": "لغو آزمون انجام نشد.",
  "Candidate identity conflict": "اطلاعات این داوطلب با اطلاعات ثبت‌شده‌ی داوطلب دیگری تداخل دارد.",
  "Candidate registration request is invalid": "اطلاعات ثبت داوطلب معتبر نیست.",
  "Exam id in the request body does not match the path": "شناسه‌ی آزمون با آزمون انتخاب‌شده مطابقت ندارد.",
  "Invitation could not be created": "صدور دعوت‌نامه انجام نشد.",
  "Candidate could not be registered": "ثبت داوطلب انجام نشد.",
  "Exam candidates could not be listed": "دریافت فهرست داوطلبان آزمون انجام نشد.",
  "Exams could not be listed": "دریافت فهرست آزمون‌ها انجام نشد.",
};

const VALIDATION_MESSAGES: Record<string, string> = {
  "Field required": "تکمیل این فیلد الزامی است.",
  "Value error, Invalid phone number": "شماره تلفن واردشده معتبر نیست.",
  "Invalid phone number": "شماره تلفن واردشده معتبر نیست.",
  "value is not a valid email address": "نشانی ایمیل واردشده معتبر نیست.",
  "value is not a valid email address: An email address must have an @-sign.": "نشانی ایمیل واردشده معتبر نیست.",
  "Value error, At least one of email or phone is required": "وارد کردن شماره تلفن یا ایمیل الزامی است.",
  "Value error, Name must not be blank": "نام و نام خانوادگی را وارد کنید.",
  "Value error, Phone must not be blank": "شماره تلفن را وارد کنید.",
  "Value error, Phone region requires a phone number": "برای تعیین کشور، ابتدا شماره تلفن را وارد کنید.",
  "Value error, A phone region is required for national-format phone numbers": "برای شماره تلفن داخلی، کشور را مشخص کنید.",
  "Value error, Phone region must be a two-letter country code": "کد کشور باید دو حرف داشته باشد.",
  "Value error, Unsupported phone region": "کشور انتخاب‌شده پشتیبانی نمی‌شود.",
  "Value error, Exam template question IDs must be unique": "سؤال تکراری در آزمون انتخاب شده است.",
  "Value error, Template name must not be blank": "نام قالب آزمون را وارد کنید.",
  "Value error, name must not be null": "نام قالب آزمون را وارد کنید.",
  "Value error, Question text must not be blank": "متن سؤال را وارد کنید.",
  "Value error, Option text must not be blank": "متن گزینه را وارد کنید.",
  "Value error, Question image reference must not be blank": "تصویر انتخاب‌شده معتبر نیست.",
  "Value error, Exactly one option must be correct": "برای هر سؤال دقیقاً یک گزینه‌ی صحیح انتخاب کنید.",
};

function localizeValidationMessage(message: string): string {
  const known = VALIDATION_MESSAGES[message];
  if (known) return known;
  if (message.startsWith("Input should be ") || message.startsWith("String should have ")) {
    return "مقدار واردشده با شرایط این فیلد مطابقت ندارد.";
  }
  return "مقدار واردشده معتبر نیست.";
}

const EXAM_STATUSES: readonly ExamStatus[] = ["Created", "Published", "Cancelled"];
const INVITATION_STATUSES: readonly InvitationStatus[] = [
  "Pending",
  "Accepted",
  "Expired",
  "Cancelled",
];
const ATTEMPT_STATUSES: readonly AttemptStatus[] = [
  "Not Started",
  "In Progress",
  "Submitted",
  "Timed Out",
  "Interrupted",
  "Cancelled",
];

/**
 * Turn a failed response into a message the UI can show.
 *
 * FastAPI reports its own validation failures as `detail: [{loc, msg, type}]`
 * and the exam routes report domain failures as a fixed `detail: "..."` string.
 * Both shapes are surfaced, because a validation error the Backend produced is
 * more useful than a generic status message.
 */
function describeFailure(payload: unknown, status: number): string {
  if (isRecord(payload) && "detail" in payload) {
    const detail = payload.detail;
    if (typeof detail === "string" && detail.trim()) {
      return EXAM_FAILURE_MESSAGES[detail] ?? `عملیات آزمون انجام نشد (کد ${status}).`;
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
          const translated = localizeValidationMessage(msg);
          const fields: Record<string, string> = {
            body: "اطلاعات واردشده",
            first_name: "نام",
            last_name: "نام خانوادگی",
            email: "ایمیل",
            phone: "شماره تلفن",
            phone_region: "کشور شماره تلفن",
            exam_template_question_ids: "سؤال‌های آزمون",
            exam_template_id: "قالب آزمون",
            name: "نام آزمون",
            duration_minutes: "مدت آزمون",
            available_from: "زمان شروع",
            available_until: "زمان پایان",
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
    throw new ExamApiError(describeFailure(payload, response.status), response.status);
  }
  return parse(payload);
}

function jsonBody(method: string, body: unknown): RequestInit {
  return {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
}

function parseExamListing(payload: unknown): ExamListing {
  if (
    !isRecord(payload) ||
    !isSafePositiveInteger(payload.id) ||
    typeof payload.name !== "string" ||
    typeof payload.status !== "string" ||
    !EXAM_STATUSES.includes(payload.status as ExamStatus) ||
    !isSafePositiveInteger(payload.duration_minutes) ||
    typeof payload.available_from !== "string" ||
    typeof payload.available_until !== "string"
  ) {
    throw new ExamApiError("اطلاعات یکی از آزمون‌ها معتبر نیست.", 502);
  }
  return {
    id: payload.id,
    name: payload.name,
    status: payload.status as ExamStatus,
    duration_minutes: payload.duration_minutes,
    available_from: payload.available_from,
    available_until: payload.available_until,
  };
}

function parseExamRecord(payload: unknown): ExamRecord {
  if (
    !isRecord(payload) ||
    !isSafePositiveInteger(payload.id) ||
    typeof payload.name !== "string" ||
    (payload.exam_template_id !== null && !isSafePositiveInteger(payload.exam_template_id)) ||
    !isSafePositiveInteger(payload.duration_minutes) ||
    typeof payload.available_from !== "string" ||
    typeof payload.available_until !== "string" ||
    typeof payload.status !== "string" ||
    !EXAM_STATUSES.includes(payload.status as ExamStatus)
  ) {
    throw new ExamApiError("پاسخ سرویس آزمون معتبر نیست.", 502);
  }
  return {
    id: payload.id,
    name: payload.name,
    exam_template_id: payload.exam_template_id as number | null,
    duration_minutes: payload.duration_minutes,
    available_from: payload.available_from,
    available_until: payload.available_until,
    status: payload.status as ExamStatus,
  };
}

function parseCandidateSummary(payload: unknown): ExamCandidateSummary {
  if (
    !isRecord(payload) ||
    typeof payload.first_name !== "string" ||
    typeof payload.last_name !== "string" ||
    !isNullableString(payload.email) ||
    !isNullableString(payload.phone) ||
    typeof payload.invitation_status !== "string" ||
    !INVITATION_STATUSES.includes(payload.invitation_status as InvitationStatus) ||
    (payload.attempt_status !== null && typeof payload.attempt_status !== "string")
  ) {
    throw new ExamApiError("اطلاعات یکی از داوطلبان معتبر نیست.", 502);
  }
  const attempt = payload.attempt_status as string | null;
  if (attempt !== null && !ATTEMPT_STATUSES.includes(attempt as AttemptStatus)) {
    throw new ExamApiError("وضعیت آزمون یکی از داوطلبان معتبر نیست.", 502);
  }
  return {
    first_name: payload.first_name,
    last_name: payload.last_name,
    email: payload.email,
    phone: payload.phone,
    invitation_status: payload.invitation_status as InvitationStatus,
    attempt_status: attempt as AttemptStatus | null,
  };
}

function parseCandidateInvitation(payload: unknown): CandidateInvitation {
  if (
    !isRecord(payload) ||
    !isSafePositiveInteger(payload.invitation_id) ||
    !isSafePositiveInteger(payload.exam_id) ||
    typeof payload.candidate_name !== "string" ||
    !isNullableString(payload.email) ||
    !isNullableString(payload.phone) ||
    typeof payload.candidate_reused !== "boolean" ||
    typeof payload.invitation_token !== "string" ||
    !payload.invitation_token
  ) {
    throw new ExamApiError("پاسخ صدور دعوت‌نامه معتبر نیست.", 502);
  }
  return {
    invitation_id: payload.invitation_id,
    exam_id: payload.exam_id,
    candidate_name: payload.candidate_name,
    email: payload.email,
    phone: payload.phone,
    candidate_reused: payload.candidate_reused,
    invitation_token: payload.invitation_token,
  };
}

/**
 * Build the candidate invitation link from the running application's origin.
 *
 * The origin is read at call time, never hardcoded, so local development,
 * staging, and production each produce their own correct link. The token is
 * URL-encoded, and the same string is used for display and for copying so the
 * two can never disagree.
 */
export function buildInvitationUrl(invitationToken: string): string {
  if (typeof window === "undefined") {
    throw new ExamApiError("ساخت لینک دعوت فقط در مرورگر امکان‌پذیر است.", 0);
  }
  return `${window.location.origin}/exam/inv/${encodeURIComponent(invitationToken)}`;
}

/** All exams, in the Backend's stable id order. */
export function listExams(signal?: AbortSignal): Promise<ExamListing[]> {
  return requestJson("/api/v1/exams", { method: "GET", signal }, (payload) => {
    if (!Array.isArray(payload)) {
      throw new ExamApiError("پاسخ فهرست آزمون‌ها معتبر نیست.", 502);
    }
    return payload.map(parseExamListing);
  });
}

export function createExam(request: ExamCreateRequest): Promise<ExamRecord> {
  return requestJson("/api/v1/exams", jsonBody("POST", request), parseExamRecord);
}

/**
 * Publish one exam (`Created` -> `Published`).
 *
 * The route declares no request body, so none is sent. A repeat publication of
 * an already-published exam is a 409 from the Backend and surfaces as an error.
 */
export function publishExam(examId: number): Promise<ExamRecord> {
  return requestJson(
    `/api/v1/exams/${examId}/publication`,
    { method: "POST" },
    parseExamRecord,
  );
}

/**
 * Register one candidate for one exam and receive their invitation token.
 *
 * `exam_template_question_ids` must be real `ExamTemplateQuestion` ids owned by
 * the exam's template; the Backend validates ownership and rejects anything
 * else. The raw token in the response is the only copy that will ever exist.
 */
export function createCandidateInvitation(
  examId: number,
  request: CandidateInvitationRequest,
): Promise<CandidateInvitation> {
  return requestJson(
    `/api/v1/exams/${examId}/invitations`,
    jsonBody("POST", request),
    parseCandidateInvitation,
  );
}

/** Cancel one exam. A repeat cancellation is idempotent and returns 200. */
export function cancelExam(examId: number): Promise<ExamRecord> {
  return requestJson(
    `/api/v1/exams/${examId}/cancellation`,
    { method: "POST" },
    parseExamRecord,
  );
}

/** The invitees of one exam, ordered by the Backend. */
export function listExamCandidates(
  examId: number,
  signal?: AbortSignal,
): Promise<ExamCandidateSummary[]> {
  return requestJson(
    `/api/v1/exams/${examId}/candidates`,
    { method: "GET", signal },
    (payload) => {
      if (!Array.isArray(payload)) {
        throw new ExamApiError("پاسخ فهرست داوطلبان معتبر نیست.", 502);
      }
      return payload.map(parseCandidateSummary);
    },
  );
}
