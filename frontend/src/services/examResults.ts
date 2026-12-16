import { authenticatedApiRequest } from "@/lib/staffAuth";
import type { ExamListing, AttemptStatus as BackendAttemptStatus } from "./exam";
import type { ExamReportSummary } from "../types";

export interface ExamAttemptListing {
  attempt_id: number;
  candidate_id: number;
  first_name: string;
  last_name: string;
  email: string | null;
  phone: string | null;
  status: BackendAttemptStatus;
  started_at: string | null;
  completed_at: string | null;
  net_duration_seconds: number | null;
  official_score: number | null;
  max_score: number | null;
  recording_completeness: "Complete" | "Incomplete" | "None";
  total_event_count: number;
  tab_hidden_count: number;
  tab_visible_count: number;
  copy_attempt_count: number;
  paste_attempt_count: number;
  idle_count: number;
  hr_decision: "Unset" | "Accepted" | "Rejected" | "Needs Review";
  hr_decided_by: { user_id: number; first_name: string; last_name: string } | null;
  hr_decision_updated_at: string | null;
}

export type ExamScoreStatistics =
  | { state: "empty"; eligible_finalized_score_count: 0 }
  | {
      state: "available";
      data: {
        eligible_finalized_score_count: number;
        average_score: number;
        minimum_score: number;
        maximum_score: number;
      };
    };

export interface ExamResultsRecord {
  exam: ExamListing;
  attempts: ResultsAttempt[];
  statistics: ExamScoreStatistics;
  report: Pick<ExamReportSummary, "id" | "templateCode" | "title" | "icon" | "totalAttempts" | "avgScore" | "successCount">;
}

export interface AttemptDetails {
  attempt_id: number; exam_id: number; candidate_id: number;
  first_name: string; last_name: string; email: string | null; phone: string | null;
  status: BackendAttemptStatus; created_at: string; started_at: string | null; completed_at: string | null;
  net_duration_seconds: number | null; official_score: number | null; max_score: number | null;
  recording_completeness: "Complete" | "Incomplete" | "None";
  recordings: Array<{ recording_id: number; source: string; status: string; started_at: string | null; ended_at: string | null; file_size_bytes: number | null; media_type: string | null }>;
  event_counts: { total_event_count: number; tab_hidden_count: number; tab_visible_count: number; copy_attempt_count: number; paste_attempt_count: number; idle_count: number };
  events: Array<{ event_id: number; event_type: string; occurred_at: string; duration_seconds: number | null }>;
  hr_decision: ExamAttemptListing["hr_decision"];
  hr_decided_by: { user_id: number; first_name: string; last_name: string } | null;
  hr_decision_updated_at: string | null;
}

export interface DecisionAdministrator {
  userId: number;
  firstName: string;
  lastName: string;
}

export interface AttemptDetailsViewModel {
  attemptId: number; examId: number; candidateId: number; candidateName: string;
  startedAt: string | null; completedAt: string | null;
  status: ResultsAttempt["status"]; officialScore: number | null; maxScore: number | null;
  netDurationSeconds: number | null; recordingCompleteness: AttemptDetails["recording_completeness"];
  recordings: AttemptDetails["recordings"];
  eventCounts: AttemptDetails["event_counts"];
  events: AttemptDetails["events"];
  hrDecision: ResultsAttempt["hrDecision"];
  hrDecidedBy: DecisionAdministrator | null;
  hrDecidedById: number | null;
  hrDecisionUpdatedAt: string | null;
}

export type RecordableDecision = "Accepted" | "Rejected" | "Needs Review";
export interface AttemptDecisionResponse {
  attempt_id: number;
  hr_decision: RecordableDecision;
  hr_decided_by_id: number;
  hr_decision_updated_at: string;
}

export interface ResultsAttempt {
  backendExamId: number;
  backendAttemptId: number;
  candidateId: number;
  id: string;
  examId: string;
  candidateName: string;
  status: "ثبت‌شده" | "اتمام زمان" | "قطع‌شده" | "شروع‌نشده" | "در حال انجام" | "لغوشده";
  initials: string;
  startTime: string;
  endTime: string;
  score: number | null;
  officialScore: number | null;
  maxScore: number | null;
  netDurationMinutes: number | null;
  recordingStatus: "کامل" | "ناقص" | "ندارد";
  eventsCount: number;
  tabExitCount: number;
  tabReturnCount: number;
  copyCount: number;
  pasteCount: number;
  idleCount: number;
  hrDecision: "پذیرفته‌شده" | "ردشده" | "نیازمند بررسی" | "نامشخص";
  hrDecidedBy: DecisionAdministrator | null;
  hrDecisionUpdatedAt: string | null;
}

/**
 * Attempt statuses the Backend accepts a new HR decision for.
 *
 * Mirrors the Backend rule so the interface can hide the controls for
 * ineligible attempts. This is presentation only: the Backend stays the
 * authority and rejects any decision it does not accept.
 */
export const DECISION_ELIGIBLE_STATUSES: readonly ResultsAttempt["status"][] = [
  "ثبت‌شده",
  "اتمام زمان",
  "قطع‌شده",
];

export function canRecordDecision(status: ResultsAttempt["status"]): boolean {
  return DECISION_ELIGIBLE_STATUSES.includes(status);
}

/** Persian explanation shown when an attempt cannot receive a decision. */
export function decisionIneligibilityReason(status: ResultsAttempt["status"]): string {
  switch (status) {
    case "شروع‌نشده":
      return "این تلاش هنوز شروع نشده است؛ ثبت تصمیم HR فقط برای تلاش‌های ثبت‌شده، اتمام زمان و قطع‌شده ممکن است.";
    case "در حال انجام":
      return "این تلاش در حال انجام است؛ ثبت تصمیم HR فقط پس از پایان تلاش (ثبت‌شده، اتمام زمان یا قطع‌شده) ممکن است.";
    case "لغوشده":
      return "این آزمون لغو شده است؛ برای تلاش لغوشده امکان ثبت تصمیم HR وجود ندارد.";
    default:
      return "";
  }
}

/** Formats a Backend decision timestamp for display, or a dash when absent. */
export function formatDecisionTimestamp(value: string | null): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString("fa-IR");
}

/** Full name of the HR administrator responsible for the latest decision, or null. */
export function decisionAdministratorName(attempt: {
  hrDecidedBy: DecisionAdministrator | null;
}): string | null {
  if (!attempt.hrDecidedBy) return null;
  const name = `${attempt.hrDecidedBy.firstName} ${attempt.hrDecidedBy.lastName}`.trim();
  return name || null;
}

export interface ExamAttemptFilters {
  query: string;
  status: ResultsAttempt['status'] | 'all';
  decision: ResultsAttempt['hrDecision'] | 'all';
  minimumScore: number | null;
}

export function filterExamAttempts(attempts: ResultsAttempt[], filters: ExamAttemptFilters): ResultsAttempt[] {
  const query = filters.query.trim().toLocaleLowerCase();
  return attempts.filter((item) => {
    if (filters.status !== 'all' && item.status !== filters.status) return false;
    if (filters.decision !== 'all' && item.hrDecision !== filters.decision) return false;
    if (filters.minimumScore !== null && (item.score === null || item.score < filters.minimumScore)) return false;
    return !query || item.candidateName.toLocaleLowerCase().includes(query) || item.id.includes(query) || String(item.candidateId).includes(query);
  });
}

export function summarizeExamAttempts(attempts: ResultsAttempt[]) {
  return {
    submitted: attempts.filter((item) => item.status === 'ثبت‌شده').length,
    timeout: attempts.filter((item) => item.status === 'اتمام زمان').length,
    interrupted: attempts.filter((item) => item.status === 'قطع‌شده').length,
    notStarted: attempts.filter((item) => item.status === 'شروع‌نشده').length,
    inProgress: attempts.filter((item) => item.status === 'در حال انجام').length,
    cancelled: attempts.filter((item) => item.status === 'لغوشده').length,
    tabHidden: attempts.reduce((sum, item) => sum + item.tabExitCount, 0),
    copies: attempts.reduce((sum, item) => sum + item.copyCount, 0),
    incompleteRecordings: attempts.filter((item) => item.recordingStatus === 'ناقص').length,
    idleEvents: attempts.reduce((sum, item) => sum + item.idleCount, 0),
  };
}

export class ExamResultsApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
    this.name = "ExamResultsApiError";
  }
}

export async function getAttemptDetails(examId: number, attemptId: number, signal?: AbortSignal): Promise<AttemptDetailsViewModel> {
  const detail = await request(`/api/v1/hr/exams/${examId}/attempts/${attemptId}`, parseAttemptDetails, signal);
  if (detail.exam_id !== examId || detail.attempt_id !== attemptId) throw new ExamResultsApiError("پاسخ جزئیات تلاش معتبر نیست.", 502);
  return {
    attemptId: detail.attempt_id, examId: detail.exam_id, candidateId: detail.candidate_id,
    candidateName: `${detail.first_name} ${detail.last_name}`.trim(),
    startedAt: detail.started_at, completedAt: detail.completed_at, status: STATUS[detail.status],
    officialScore: detail.official_score,
    maxScore: detail.max_score, netDurationSeconds: detail.net_duration_seconds,
    recordingCompleteness: detail.recording_completeness, recordings: detail.recordings,
    eventCounts: detail.event_counts, events: detail.events, hrDecision: DECISION[detail.hr_decision],
    hrDecidedBy: detail.hr_decided_by ? { userId: detail.hr_decided_by.user_id, firstName: detail.hr_decided_by.first_name, lastName: detail.hr_decided_by.last_name } : null,
    hrDecidedById: detail.hr_decided_by?.user_id ?? null,
    hrDecisionUpdatedAt: detail.hr_decision_updated_at,
  };
}

export async function downloadExamEventsExcel(examId: number): Promise<void> {
  if (!Number.isSafeInteger(examId) || examId < 1) {
    throw new ExamResultsApiError("شناسه آزمون معتبر نیست.", 422);
  }
  const response = await authenticatedApiRequest(
    `/api/v1/hr/exams/${examId}/events/export`,
    { cache: "no-store" },
  );
  if (!response.ok) {
    throw new ExamResultsApiError("دریافت فایل رویدادهای آزمون ناموفق بود.", response.status);
  }
  const file = await response.blob();
  const url = URL.createObjectURL(file);
  const link = document.createElement("a");
  link.href = url;
  link.download = `exam-${examId}-events.xlsx`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export async function downloadAttemptEventsExcel(
  examId: number,
  attemptId: number,
): Promise<void> {
  if (
    !Number.isSafeInteger(examId) || examId < 1 ||
    !Number.isSafeInteger(attemptId) || attemptId < 1
  ) {
    throw new ExamResultsApiError("شناسه آزمون یا تلاش معتبر نیست.", 422);
  }
  const response = await authenticatedApiRequest(
    `/api/v1/hr/exams/${examId}/attempts/${attemptId}/events/export`,
    { cache: "no-store" },
  );
  if (!response.ok) {
    throw new ExamResultsApiError("دریافت فایل رویدادهای این تلاش ناموفق بود.", response.status);
  }
  const file = await response.blob();
  const url = URL.createObjectURL(file);
  const link = document.createElement("a");
  link.href = url;
  link.download = `exam-${examId}-attempt-${attemptId}-events.xlsx`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export type RecordingSourceAvailability = {
  source: "webcam" | "screen";
  status: string | null;
  availability: "available" | "incomplete" | "unavailable" | "absent";
  access_mode: "live" | "playback" | null;
};

export async function getAttemptRecordingMedia(
  examId: number,
  attemptId: number,
  signal?: AbortSignal,
): Promise<{ recordings: RecordingSourceAvailability[]; media: Partial<Record<"webcam" | "screen", Blob>> }> {
  const response = await authenticatedApiRequest(
    `/api/v1/hr/exams/${examId}/attempts/${attemptId}/recordings`,
    { cache: "no-store", signal },
  );
  if (!response.ok) throw new Error("Recording availability could not be loaded");
  const availability = await response.json() as { recordings: RecordingSourceAvailability[] };
  const media: Partial<Record<"webcam" | "screen", Blob>> = {};
  await Promise.all(availability.recordings.map(async (recording) => {
    if (recording.availability !== "available" || recording.access_mode !== "playback") return;
    try {
      const streamResponse = await authenticatedApiRequest(
        `/api/v1/hr/exams/${examId}/attempts/${attemptId}/recordings/${recording.source}/media`,
        { cache: "no-store", signal },
      );
      if (!streamResponse.ok) return;
      const blob = await streamResponse.blob();
      if (blob.type.startsWith("video/") && (recording.source === "webcam" || recording.source === "screen")) {
        media[recording.source] = blob;
      }
    } catch { /* one unavailable source must not hide the other recording */ }
  }));
  return { recordings: availability.recordings, media };
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

async function request<T>(path: string, parse: (value: unknown) => T, signal?: AbortSignal, init: RequestInit = { method: "GET" }): Promise<T> {
  let response: Response;
  try {
    response = await authenticatedApiRequest(path, { ...init, signal });
  } catch {
    throw new ExamResultsApiError("ارتباط با سرور برقرار نشد.", 0);
  }
  const raw = await response.text();
  let payload: unknown = null;
  try { payload = raw ? JSON.parse(raw) as unknown : null; } catch { /* invalid JSON is handled by parser */ }
  if (!response.ok) throw new ExamResultsApiError("دریافت اطلاعات نتایج انجام نشد.", response.status);
  try { return parse(payload); } catch {
    throw new ExamResultsApiError("ساختار پاسخ نتایج معتبر نیست.", 502);
  }
}

export async function recordAttemptDecision(attemptId: number, decision: RecordableDecision): Promise<AttemptDecisionResponse> {
  if (!Number.isSafeInteger(attemptId) || attemptId < 1) throw new ExamResultsApiError("شناسه تلاش معتبر نیست.", 422);
  if (!["Accepted", "Rejected", "Needs Review"].includes(decision)) throw new ExamResultsApiError("تصمیم HR معتبر نیست.", 422);
  return request(`/api/v1/hr/attempts/${attemptId}/decision`, parseDecisionResponse, undefined, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ decision }),
  });
}

function parseDecisionResponse(value: unknown): AttemptDecisionResponse {
  if (!record(value) || !Number.isSafeInteger(value.attempt_id) ||
      !["Accepted", "Rejected", "Needs Review"].includes(String(value.hr_decision)) ||
      !Number.isSafeInteger(value.hr_decided_by_id) || typeof value.hr_decision_updated_at !== "string") throw new Error("Invalid decision response");
  return value as unknown as AttemptDecisionResponse;
}

function finiteOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function parseAttempt(value: unknown): ExamAttemptListing {
  if (!record(value) || !Number.isSafeInteger(value.attempt_id) || (value.attempt_id as number) < 1 ||
      !Number.isSafeInteger(value.candidate_id) || (value.candidate_id as number) < 1 ||
      typeof value.first_name !== "string" || typeof value.last_name !== "string" ||
      !["Not Started", "In Progress", "Submitted", "Timed Out", "Interrupted", "Cancelled"].includes(String(value.status)) ||
      !["Complete", "Incomplete", "None"].includes(String(value.recording_completeness)) ||
      !["Unset", "Accepted", "Rejected", "Needs Review"].includes(String(value.hr_decision))) {
    throw new Error("Invalid attempt");
  }
  for (const key of ["total_event_count", "tab_hidden_count", "tab_visible_count", "copy_attempt_count", "paste_attempt_count", "idle_count"]) {
    if (!Number.isSafeInteger(value[key]) || (value[key] as number) < 0) throw new Error("Invalid event count");
  }
  for (const key of ["started_at", "completed_at", "hr_decision_updated_at"]) {
    if (value[key] !== null && typeof value[key] !== "string") throw new Error("Invalid timestamp");
  }
  for (const key of ["net_duration_seconds"]) {
    if (value[key] !== null && (!Number.isSafeInteger(value[key]) || (value[key] as number) < 0)) throw new Error("Invalid duration");
  }
  for (const key of ["official_score", "max_score"]) {
    if (value[key] !== null && finiteOrNull(value[key]) === null &&
        !(typeof value[key] === "string" && value[key].trim() !== "" && Number.isFinite(Number(value[key])))) throw new Error("Invalid score");
  }
  if ((value.email !== null && typeof value.email !== "string") || (value.phone !== null && typeof value.phone !== "string")) throw new Error("Invalid candidate data");
  if (value.hr_decided_by !== null && (!record(value.hr_decided_by) || !Number.isSafeInteger(value.hr_decided_by.user_id) || typeof value.hr_decided_by.first_name !== "string" || typeof value.hr_decided_by.last_name !== "string")) throw new Error("Invalid decision administrator");
  const officialScore = value.official_score === null ? null : Number(value.official_score);
  const maxScore = value.max_score === null ? null : Number(value.max_score);
  return {
    ...(value as unknown as ExamAttemptListing),
    official_score: officialScore,
    max_score: maxScore,
  };
}

function parseStatistics(value: unknown): ExamScoreStatistics {
  if (record(value) && value.state === "empty" && value.eligible_finalized_score_count === 0) return value as ExamScoreStatistics;
  if (record(value) && value.state === "available" && record(value.data) &&
      Number.isSafeInteger(value.data.eligible_finalized_score_count) &&
      finiteOrNull(value.data.average_score) !== null && finiteOrNull(value.data.minimum_score) !== null &&
      finiteOrNull(value.data.maximum_score) !== null) return value as ExamScoreStatistics;
  throw new Error("Invalid statistics");
}

const EVENT_TYPES = ["TabHidden", "CameraStopped", "ScreenShareStopped", "CopyAttempt", "PasteAttempt", "Reentered", "ConcurrentSessionBlocked", "Idle", "NetworkDisconnected", "NetworkRestored", "RecordingGap", "TabVisible"];
const RECORDING_STATUSES = ["Pending", "Starting", "Recording", "Interrupted", "Failed", "Completed"];

function parseAttemptDetails(value: unknown): AttemptDetails {
  if (!record(value) || !Number.isSafeInteger(value.attempt_id) || !Number.isSafeInteger(value.exam_id) ||
      !Number.isSafeInteger(value.candidate_id) || typeof value.first_name !== "string" || typeof value.last_name !== "string" ||
      typeof value.status !== "string" || !["Not Started", "In Progress", "Submitted", "Timed Out", "Interrupted", "Cancelled"].includes(value.status) ||
      !["Complete", "Incomplete", "None"].includes(String(value.recording_completeness)) ||
      !["Unset", "Accepted", "Rejected", "Needs Review"].includes(String(value.hr_decision)) ||
      !Array.isArray(value.recordings) || !Array.isArray(value.events) || !record(value.event_counts)) throw new Error("Invalid attempt details");
  if (value.hr_decided_by !== null && (!record(value.hr_decided_by) || !Number.isSafeInteger(value.hr_decided_by.user_id) || typeof value.hr_decided_by.first_name !== "string" || typeof value.hr_decided_by.last_name !== "string")) throw new Error("Invalid decision administrator");
  const score = (n: unknown) => n === null ? null : finiteOrNull(n) ?? (typeof n === "string" && n.trim() !== "" && Number.isFinite(Number(n)) ? Number(n) : null);
  const eventCounts = value.event_counts;
  for (const key of ["total_event_count", "tab_hidden_count", "tab_visible_count", "copy_attempt_count", "paste_attempt_count", "idle_count"]) {
    if (!Number.isSafeInteger(eventCounts[key]) || (eventCounts[key] as number) < 0) throw new Error("Invalid event counts");
  }
  const recordings = value.recordings.map((item) => {
    if (!record(item) || !Number.isSafeInteger(item.recording_id) || typeof item.source !== "string" || typeof item.status !== "string" || !RECORDING_STATUSES.includes(item.status)) throw new Error("Invalid recording metadata");
    return item as unknown as AttemptDetails["recordings"][number];
  });
  const events = value.events.map((item) => {
    if (!record(item) || !Number.isSafeInteger(item.event_id) || typeof item.event_type !== "string" || !EVENT_TYPES.includes(item.event_type) || typeof item.occurred_at !== "string" || (item.duration_seconds !== null && (!Number.isSafeInteger(item.duration_seconds) || (item.duration_seconds as number) < 0))) throw new Error("Invalid attempt event");
    return item as unknown as AttemptDetails["events"][number];
  });
  if (value.official_score !== null && score(value.official_score) === null) throw new Error("Invalid official score");
  if (value.max_score !== null && score(value.max_score) === null) throw new Error("Invalid max score");
  return { ...(value as unknown as AttemptDetails), official_score: score(value.official_score), max_score: score(value.max_score), recordings, events };
}

const STATUS: Record<BackendAttemptStatus, ResultsAttempt["status"]> = {
  "Not Started": "شروع‌نشده", "In Progress": "در حال انجام", Submitted: "ثبت‌شده",
  "Timed Out": "اتمام زمان", Interrupted: "قطع‌شده", Cancelled: "لغوشده",
};
const DECISION: Record<ExamAttemptListing["hr_decision"], ResultsAttempt["hrDecision"]> = {
  Unset: "نامشخص", Accepted: "پذیرفته‌شده", Rejected: "ردشده", "Needs Review": "نیازمند بررسی",
};

export function adaptAttempt(examId: number, row: ExamAttemptListing): ResultsAttempt {
  const name = `${row.first_name} ${row.last_name}`.trim();
  const points = row.official_score;
  const max = row.max_score;
  const pct = points !== null && max !== null && max > 0 ? (points / max) * 100 : null;
  const eventsCount = row.total_event_count;
  const dateLabel = (value: string | null) => value ? new Date(value).toLocaleString("fa-IR") : "—";
  return {
    backendExamId: examId, backendAttemptId: row.attempt_id,
    candidateId: row.candidate_id, id: String(row.attempt_id), examId: String(examId),
    candidateName: name, initials: name.split(/\s+/).map((part) => part[0] ?? "").slice(0, 2).join(""),
    status: STATUS[row.status], startTime: dateLabel(row.started_at), endTime: dateLabel(row.completed_at),
    score: pct, officialScore: points, maxScore: max, recordingStatus: row.recording_completeness === "Complete" ? "کامل" : row.recording_completeness === "Incomplete" ? "ناقص" : "ندارد",
    netDurationMinutes: row.net_duration_seconds === null ? null : row.net_duration_seconds / 60,
    eventsCount, tabExitCount: row.tab_hidden_count, tabReturnCount: row.tab_visible_count,
    copyCount: row.copy_attempt_count, pasteCount: row.paste_attempt_count, idleCount: row.idle_count,
    hrDecision: DECISION[row.hr_decision],
    hrDecidedBy: row.hr_decided_by
      ? {
          userId: row.hr_decided_by.user_id,
          firstName: row.hr_decided_by.first_name,
          lastName: row.hr_decided_by.last_name,
        }
      : null,
    hrDecisionUpdatedAt: row.hr_decision_updated_at,
  };
}

function parseExam(value: unknown): ExamListing {
  if (!record(value) || !Number.isSafeInteger(value.id) || typeof value.name !== "string" ||
      !["Created", "Published", "Cancelled"].includes(String(value.status)) ||
      !Number.isSafeInteger(value.duration_minutes) || typeof value.available_from !== "string" || typeof value.available_until !== "string") throw new Error("Invalid exam");
  return value as unknown as ExamListing;
}

export async function listExamResults(signal?: AbortSignal): Promise<ExamResultsRecord[]> {
  const exams = await request("/api/v1/exams", (v) => {
    if (!Array.isArray(v)) throw new Error("Invalid exams");
    return v.map(parseExam);
  }, signal);
  return Promise.all(exams.map((exam) => loadExamResult(exam, signal)));
}

export async function getExamResult(examId: number, signal?: AbortSignal): Promise<ExamResultsRecord> {
  if (!Number.isSafeInteger(examId) || examId < 1) throw new ExamResultsApiError("شناسه آزمون معتبر نیست.", 422);
  const exams = await request("/api/v1/exams", (v) => {
    if (!Array.isArray(v)) throw new Error("Invalid exams");
    return v.map(parseExam);
  }, signal);
  const exam = exams.find((item) => item.id === examId);
  if (!exam) throw new ExamResultsApiError("آزمون موردنظر پیدا نشد.", 404);
  return loadExamResult(exam, signal);
}

async function loadExamResult(exam: ExamListing, signal?: AbortSignal): Promise<ExamResultsRecord> {
  const [rows, statistics] = await Promise.all([
    request(`/api/v1/exams/${exam.id}/attempts`, (v) => {
      if (!Array.isArray(v)) throw new Error("Invalid attempts");
      return v.map(parseAttempt);
    }, signal),
    request(`/api/v1/hr/exams/${exam.id}/score-statistics`, parseStatistics, signal),
  ]);
  const attempts = rows.map((row) => adaptAttempt(exam.id, row));
  const average = statistics.state === "available" ? statistics.data.average_score : 0;
  const countScored = statistics.state === "available" ? statistics.data.eligible_finalized_score_count : 0;
  return {
    exam, attempts, statistics,
      report: {
        id: String(exam.id), templateCode: `#${exam.id}`, title: exam.name, icon: "quiz",
      totalAttempts: attempts.length, avgScore: average,
      successCount: countScored,
    },
  };
}
