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

export interface ResultsAttempt {
  id: string;
  examId: string;
  candidateName: string;
  status: "ثبت‌شده" | "اتمام زمان" | "قطع‌شده" | "شروع‌نشده" | "در حال انجام" | "لغوشده";
  score: number | null;
  netDurationMinutes: number | null;
  recordingStatus: "کامل" | "ناقص" | "ندارد";
  eventsCount: number;
  tabExitCount: number;
  copyCount: number;
  hrDecision: "پذیرفته‌شده" | "ردشده" | "نیازمند بررسی" | "نامشخص";
}

export class ExamResultsApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
    this.name = "ExamResultsApiError";
  }
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

async function request<T>(path: string, parse: (value: unknown) => T, signal?: AbortSignal): Promise<T> {
  let response: Response;
  try {
    response = await authenticatedApiRequest(path, { method: "GET", signal });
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
  return {
    id: String(row.attempt_id), examId: String(examId),
    candidateName: name, status: STATUS[row.status],
    score: pct, recordingStatus: row.recording_completeness === "Complete" ? "کامل" : row.recording_completeness === "Incomplete" ? "ناقص" : "ندارد",
    netDurationMinutes: row.net_duration_seconds === null ? null : row.net_duration_seconds / 60,
    eventsCount, tabExitCount: row.tab_hidden_count,
    copyCount: row.copy_attempt_count, hrDecision: DECISION[row.hr_decision],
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
  return Promise.all(exams.map(async (exam) => {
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
        id: String(exam.id), templateCode: `#${exam.id}`, title: exam.name, icon: "quiz", statusBadge: exam.status,
        totalAttempts: attempts.length, avgScore: average,
        successCount: countScored,
      },
    };
  }));
}
