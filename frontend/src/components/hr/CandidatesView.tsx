import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useApp } from "../../context/AppContext";
import type { ExamTemplate } from "../../types";
import { copyToClipboard, toFa } from "../../utils/persian";
import {
  TEMPLATE_PAGE_SIZE,
  listExamTemplates,
  listTemplateQuestions,
} from "../../services/examTemplates";
import {
  DEFAULT_EXAM_DURATION_MINUTES,
  MAX_EXAM_DURATION_MINUTES,
  MIN_EXAM_DURATION_MINUTES,
  buildInvitationUrl,
  cancelExam,
  createCandidateInvitation,
  createExam,
  listExamCandidates,
  listExams,
  publishExam,
  type ExamCandidateSummary,
  type ExamListing,
} from "../../services/exam";

/**
 * The candidates section reads everything from the Backend.
 *
 * Nothing here comes from `AppContext.assignments` or `seedData`: an invitation
 * only exists once the Backend has persisted it, and the raw invitation token is
 * returned exactly once, in the registration response. The Backend stores only a
 * SHA-256 digest, so a candidate row cannot be turned back into a working link.
 */

type DisplayStatus =
  | "pending"
  | "in_progress"
  | "completed"
  | "expired"
  | "canceled";

const STATUS_FILTERS: { id: "all" | DisplayStatus; label: string }[] = [
  { id: "all", label: "همه" },
  { id: "pending", label: "در انتظار ورود" },
  { id: "in_progress", label: "در حال انجام" },
  { id: "completed", label: "تکمیل‌شده" },
  { id: "expired", label: "منقضی" },
  { id: "canceled", label: "لغوشده" },
];

const EXAM_STATUS_LABELS: Record<string, string> = {
  Created: "ایجادشده",
  Published: "منتشرشده",
  Cancelled: "لغوشده",
};

const INVITATION_STATUS_LABELS: Record<string, string> = {
  Pending: "در انتظار ورود",
  Accepted: "پذیرفته‌شده",
  Expired: "منقضی",
  Cancelled: "لغوشده",
};

const ATTEMPT_STATUS_LABELS: Record<string, string> = {
  "Not Started": "شروع‌نشده",
  "In Progress": "در حال انجام",
  Submitted: "ارسال‌شده",
  "Timed Out": "اتمام زمان",
  Interrupted: "قطع‌شده",
  Cancelled: "لغوشده",
};

/** Collapse the two Backend status enums into one row status for the table. */
function toDisplayStatus(candidate: ExamCandidateSummary): DisplayStatus {
  const attempt = candidate.attempt_status;
  if (attempt === "In Progress") return "in_progress";
  if (
    attempt === "Submitted" ||
    attempt === "Timed Out" ||
    attempt === "Interrupted"
  ) {
    return "completed";
  }
  if (attempt === "Cancelled" || candidate.invitation_status === "Cancelled")
    return "canceled";
  if (candidate.invitation_status === "Expired") return "expired";
  return "pending";
}

function initialsOf(firstName: string, lastName: string): string {
  const a = firstName.trim().charAt(0);
  const b = lastName.trim().charAt(0);
  return `${a}${b}` || "دا";
}

function formatDateTimeFa(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  try {
    return new Intl.DateTimeFormat("fa-IR", {
      dateStyle: "short",
      timeStyle: "short",
    }).format(date);
  } catch {
    return date.toISOString();
  }
}

interface IssuedInvitation {
  candidateName: string;
  examName: string;
  examId: number;
  url: string;
  token: string;
}

/**
 * One invitation row plus the exam it was read from.
 *
 * The Backend returns invitees per exam, so the exam identity is attached here
 * rather than guessed. A candidate invited to two exams keeps two independent
 * rows: nothing is merged or de-duplicated by name, email, or phone.
 */
interface CandidateRow extends ExamCandidateSummary {
  examId: number;
  examName: string;
}

export const CandidatesView: React.FC = () => {
  const { navigate, showToast } = useApp();

  // ---- Exams ---------------------------------------------------------------

  const [exams, setExams] = useState<ExamListing[]>([]);
  const [isLoadingExams, setIsLoadingExams] = useState(true);
  const [examsError, setExamsError] = useState<string | null>(null);
  const [examsLoaded, setExamsLoaded] = useState(false);

  // ---- Candidates of the selected exam, or of every exam -------------------

  const [candidates, setCandidates] = useState<CandidateRow[]>([]);
  const [isLoadingCandidates, setIsLoadingCandidates] = useState(false);
  const [candidatesError, setCandidatesError] = useState<string | null>(null);
  const [candidatesPartialError, setCandidatesPartialError] = useState<
    string | null
  >(null);
  // `null` means «همه آزمون‌ها», which is the default selection.
  const [selectedExamId, setSelectedExamId] = useState<number | null>(null);
  // Latest-wins guard: a response for an older selection is discarded.
  const candidatesRequestSeq = useRef(0);
  // The exam list as the loader sees it, without making the loader depend on it.
  const examsRef = useRef<ExamListing[]>([]);

  // ---- Templates (the reusable question source) ----------------------------

  const [templates, setTemplates] = useState<ExamTemplate[]>([]);
  const [isLoadingTemplates, setIsLoadingTemplates] = useState(true);
  const [templatesError, setTemplatesError] = useState<string | null>(null);

  // ---- Create form ---------------------------------------------------------

  const [firstName, setFirstName] = useState("");
  const [lastName, setLastName] = useState("");
  const [phone, setPhone] = useState("");
  const [email, setEmail] = useState("");
  const [selectedTemplateId, setSelectedTemplateId] = useState<number | null>(
    null,
  );
  const [expiryHours, setExpiryHours] = useState<number>(48);
  const [customDuration, setCustomDuration] = useState<number>(
    DEFAULT_EXAM_DURATION_MINUTES,
  );
  const [isIssuing, setIsIssuing] = useState(false);
  const [issueError, setIssueError] = useState<string | null>(null);
  const [latestInvitation, setLatestInvitation] =
    useState<IssuedInvitation | null>(null);

  // ---- Filters and exam cancellation ---------------------------------------

  const [statusFilter, setStatusFilter] = useState<"all" | DisplayStatus>(
    "all",
  );
  const [searchQuery, setSearchQuery] = useState("");
  const [isCancelDialogOpen, setIsCancelDialogOpen] = useState(false);
  const [isCancelling, setIsCancelling] = useState(false);

  const loadExams = useCallback(async (signal?: AbortSignal) => {
    setIsLoadingExams(true);
    setExamsError(null);
    try {
      const result = await listExams(signal);
      if (signal?.aborted) return;
      examsRef.current = result;
      setExams(result);
      setExamsLoaded(true);
      // The default selection is «همه آزمون‌ها» (`null`). A specific exam stays
      // selected only while it still exists; it never falls back to the first
      // exam, which would silently narrow the table.
      setSelectedExamId((current) =>
        current !== null && result.some((exam) => exam.id === current)
          ? current
          : null,
      );
    } catch (error) {
      if (signal?.aborted) return;
      setExamsError(
        error instanceof Error
          ? error.message
          : "دریافت فهرست آزمون‌ها ناموفق بود.",
      );
    } finally {
      if (!signal?.aborted) setIsLoadingExams(false);
    }
  }, []);

  const examsReady = examsLoaded && !examsError;

  const loadTemplates = useCallback(async (signal?: AbortSignal) => {
    setIsLoadingTemplates(true);
    setTemplatesError(null);
    try {
      // One page covers the selector: the create form only needs a pickable
      // list, and the Backend caps page_size at 100.
      const result = await listExamTemplates(
        { page: 1, page_size: TEMPLATE_PAGE_SIZE },
        signal,
      );
      if (signal?.aborted) return;
      setTemplates(result.items);
      setSelectedTemplateId((current) => {
        if (current !== null && result.items.some((t) => t.id === current))
          return current;
        return result.items[0]?.id ?? null;
      });
    } catch (error) {
      if (signal?.aborted) return;
      setTemplatesError(
        error instanceof Error
          ? error.message
          : "دریافت قالب‌های آزمون ناموفق بود.",
      );
    } finally {
      if (!signal?.aborted) setIsLoadingTemplates(false);
    }
  }, []);

  /**
   * Read the invitees of one exam and tag every row with its exam identity.
   */
  const fetchExamCandidates = useCallback(
    async (
      exam: ExamListing,
      signal?: AbortSignal,
    ): Promise<CandidateRow[]> => {
      const rows = await listExamCandidates(exam.id, signal);
      return rows.map((row) => ({
        ...row,
        examId: exam.id,
        examName: exam.name,
      }));
    },
    [],
  );

  /**
   * Load the table rows for the current selection.
   *
   * `examId === null` means «همه آزمون‌ها»: the exam list is read first, then each
   * exam's invitees, and the results are concatenated in exam order. Every exam
   * is fetched independently so one failure cannot silently pass for a complete
   * answer — a partial result is reported as an error instead of being shown as
   * the whole truth.
   */
  const loadCandidates = useCallback(
    async (examId: number | null, signal?: AbortSignal) => {
      const requestId = candidatesRequestSeq.current + 1;
      candidatesRequestSeq.current = requestId;
      setIsLoadingCandidates(true);
      setCandidatesError(null);
      setCandidatesPartialError(null);
      try {
        if (examId !== null) {
          const exam = examsRef.current.find((item) => item.id === examId);
          if (!exam) {
            setCandidates([]);
            return;
          }
          const rows = await fetchExamCandidates(exam, signal);
          if (signal?.aborted || candidatesRequestSeq.current !== requestId)
            return;
          setCandidates(rows);
          return;
        }

        // «همه آزمون‌ها»: the exam list is already loaded — `loadExams` owns that
        // request and refreshes it after every create and cancel — so it is read
        // here rather than requested a second time.
        const allExams = examsRef.current;
        if (allExams.length === 0) {
          setCandidates([]);
          return;
        }

        const settled = await Promise.allSettled(
          allExams.map((exam) => fetchExamCandidates(exam, signal)),
        );
        if (signal?.aborted || candidatesRequestSeq.current !== requestId)
          return;

        const rows: CandidateRow[] = [];
        const failed: ExamListing[] = [];
        settled.forEach((outcome, index) => {
          if (outcome.status === "fulfilled") rows.push(...outcome.value);
          else failed.push(allExams[index]);
        });

        setCandidates(rows);
        if (failed.length > 0) {
          setCandidatesPartialError(
            `دریافت داوطلبان ${toFa(failed.length)} آزمون ناموفق بود ` +
              `(${failed.map((exam) => exam.name).join("، ")}). ` +
              "فهرست نمایش‌داده‌شده کامل نیست؛ دوباره تلاش کنید.",
          );
        }
      } catch (error) {
        if (signal?.aborted || candidatesRequestSeq.current !== requestId)
          return;
        setCandidates([]);
        setCandidatesError(
          error instanceof Error
            ? error.message
            : "دریافت فهرست داوطلبان ناموفق بود.",
        );
      } finally {
        if (!signal?.aborted && candidatesRequestSeq.current === requestId) {
          setIsLoadingCandidates(false);
        }
      }
    },
    [fetchExamCandidates],
  );

  useEffect(() => {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => {
      void loadExams(controller.signal);
      void loadTemplates(controller.signal);
    }, 0);
    return () => {
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [loadExams, loadTemplates]);

  useEffect(() => {
    // The candidates load needs the exam list to exist first, in both modes:
    // «همه آزمون‌ها» reads it again, and a specific exam needs its name.
    if (!examsReady) return;
    const controller = new AbortController();
    const timeout = window.setTimeout(
      () => void loadCandidates(selectedExamId, controller.signal),
      0,
    );
    return () => {
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [selectedExamId, examsReady, loadCandidates]);

  const selectedExam = useMemo(
    () => exams.find((exam) => exam.id === selectedExamId) ?? null,
    [exams, selectedExamId],
  );

  const selectedTemplate = useMemo(
    () => templates.find((t) => t.id === selectedTemplateId) ?? null,
    [templates, selectedTemplateId],
  );

  const handleTemplateChange = (value: string) => {
    const parsed = Number(value);
    if (Number.isSafeInteger(parsed) && parsed > 0)
      setSelectedTemplateId(parsed);
  };

  /**
   * One filter path for both modes: it runs over whatever rows are loaded, so
   * «همه آزمون‌ها» filters the aggregated set and a single exam filters its own
   * rows with the same logic.
   */
  const filteredCandidates = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return candidates.filter((candidate) => {
      if (statusFilter !== "all" && toDisplayStatus(candidate) !== statusFilter)
        return false;
      if (!q) return true;
      const haystack = [
        candidate.first_name,
        candidate.last_name,
        candidate.email ?? "",
        candidate.phone ?? "",
        candidate.examName,
      ]
        .join(" ")
        .toLowerCase();
      return haystack.includes(q);
    });
  }, [candidates, statusFilter, searchQuery]);

  const counts = useMemo(() => {
    const byStatus = {
      pending: 0,
      in_progress: 0,
      completed: 0,
      expired: 0,
      canceled: 0,
    };
    for (const candidate of candidates)
      byStatus[toDisplayStatus(candidate)] += 1;
    return { total: candidates.length, ...byStatus };
  }, [candidates]);

  /**
   * Run the real Backend lifecycle for one invitation.
   *
   * The order is the one the Backend enforces: the exam must exist before it can
   * be published, and the invitation needs the exam's template question ids. The
   * question ids are read from the template's own question list, never invented
   * and never taken from seed data.
   */
  const handleCreateSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setIssueError(null);
    setLatestInvitation(null);

    const first = firstName.trim();
    const last = lastName.trim();
    const phoneValue = phone.trim();
    const emailValue = email.trim();

    if (!first || !last) {
      showToast("لطفاً نام و نام خانوادگی داوطلب را وارد کنید.", "warning");
      return;
    }
    if (!phoneValue && !emailValue) {
      showToast("وارد کردن شماره تماس یا ایمیل الزامی است.", "warning");
      return;
    }
    if (!selectedTemplate) {
      showToast("ابتدا یک قالب آزمون انتخاب کنید.", "warning");
      return;
    }
    if (selectedTemplate.question_count === 0) {
      showToast(
        "قالب انتخاب‌شده سؤالی ندارد. ابتدا سؤالات را در بخش قالب‌ها اضافه کنید.",
        "warning",
      );
      return;
    }

    setIsIssuing(true);
    try {
      // Real question ids owned by this template.
      const questions = await listTemplateQuestions(selectedTemplate.id);
      if (questions.length === 0) {
        throw new Error(
          "قالب انتخاب‌شده سؤالی ندارد. ابتدا سؤالات را در بخش قالب‌ها اضافه کنید.",
        );
      }

      const availableFrom = new Date();
      const availableUntil = new Date(
        availableFrom.getTime() + expiryHours * 60 * 60 * 1000,
      );

      const examName = `${selectedTemplate.name} — ${first} ${last}`.slice(
        0,
        200,
      );

      const exam = await createExam({
        name: examName,
        exam_template_id: selectedTemplate.id,
        duration_minutes: customDuration,
        available_from: availableFrom.toISOString(),
        available_until: availableUntil.toISOString(),
      });

      await publishExam(exam.id);

      const invitation = await createCandidateInvitation(exam.id, {
        exam_id: exam.id,
        first_name: first,
        last_name: last,
        email: emailValue || null,
        phone: phoneValue || null,
        // The Backend refuses a national-format number without a region, and it
        // never guesses one. The form collects Iranian numbers, so IR is sent
        // only when the value is not already in international form.
        phone_region: phoneValue && !phoneValue.startsWith("+") ? "IR" : null,
        exam_template_question_ids: questions.map((question) => question.id),
      });

      const url = buildInvitationUrl(invitation.invitation_token);
      setLatestInvitation({
        candidateName: invitation.candidate_name,
        examName: exam.name,
        examId: exam.id,
        url,
        token: invitation.invitation_token,
      });

      setFirstName("");
      setLastName("");
      setPhone("");
      setEmail("");

      // The new exam is now the one worth looking at, and its candidate list must
      // come from the Backend rather than from what was just typed. The list is
      // refreshed first so the selection effect below finds the exam and issues
      // exactly one candidate request.
      await loadExams();
      setSelectedExamId(exam.id);
      showToast(
        `دعوت‌نامه ${invitation.candidate_name} در سامانه ثبت شد.`,
        "success",
      );
    } catch (error) {
      setIssueError(
        error instanceof Error
          ? error.message
          : "صدور دعوت‌نامه با خطا مواجه شد.",
      );
    } finally {
      setIsIssuing(false);
    }
  };

  const handleCopyInvite = async (url: string, name: string) => {
    const ok = await copyToClipboard(url);
    if (ok) {
      showToast(`لینک دعوت اختصاصی ${name} در حافظه کپی شد.`, "success");
    } else {
      showToast("کپی لینک در مرورگر با خطا مواجه شد.", "error");
    }
  };

  const handleCancelExam = async () => {
    if (!selectedExam) return;
    setIsCancelling(true);
    try {
      await cancelExam(selectedExam.id);
      setIsCancelDialogOpen(false);
      await loadExams();
      await loadCandidates(selectedExamId);
      showToast("آزمون انتخابی لغو شد.", "info");
    } catch (error) {
      showToast(
        error instanceof Error ? error.message : "لغو آزمون با خطا مواجه شد.",
        "error",
      );
    } finally {
      setIsCancelling(false);
    }
  };

  const renderStatusBadge = (status: DisplayStatus) => {
    switch (status) {
      case "pending":
        return (
          <span className="hr-candidates__status hr-candidates__status--pending">
            <span className="hr-candidates__status-dot" />
            در انتظار ورود
          </span>
        );
      case "in_progress":
        return (
          <span className="hr-candidates__status hr-candidates__status--in-progress">
            <span className="hr-candidates__status-dot hr-candidates__status-dot--pulse" />
            در حال انجام
          </span>
        );
      case "completed":
        return (
          <span className="hr-candidates__status hr-candidates__status--completed">
            <span className="hr-candidates__status-dot" />
            تکمیل‌شده
          </span>
        );
      case "expired":
        return (
          <span className="hr-candidates__status hr-candidates__status--expired">
            <span className="hr-candidates__status-dot" />
            منقضی
          </span>
        );
      case "canceled":
        return (
          <span className="hr-candidates__status hr-candidates__status--canceled">
            لغوشده
          </span>
        );
    }
  };

  const canCancelSelectedExam =
    selectedExam !== null && selectedExam.status !== "Cancelled";

  // The exam-name column only exists in «همه آزمون‌ها» mode, where rows come from
  // different exams. With one exam selected the column is not rendered at all.
  const showExamColumn = selectedExamId === null;
  const columnCount = showExamColumn ? 6 : 5;

  return (
    <div className="hr-candidates">
      {/* Page Title & Snapshot Metrics */}
      <div className="hr-candidates__page-header">
        <div className="hr-candidates__page-heading">
          <h1 className="hr-candidates__page-title">
            مدیریت داوطلب‌ها و صدور لینک آزمون
          </h1>
          <p className="hr-candidates__page-description">
            ایجاد آزمون از قالب استاندارد، انتشار آن، ثبت داوطلب و صدور لینک
            یکتا بر پایه داده واقعی سامانه
          </p>
        </div>

        <div className="hr-candidates__metrics">
          <div className="hr-candidates__metric">
            <p className="hr-candidates__metric-label">کل دعوت‌ها</p>
            <p className="hr-candidates__metric-value tabular-nums">
              {toFa(counts.total)}
            </p>
          </div>
          <div className="hr-candidates__metric">
            <p className="hr-candidates__metric-label">در انتظار / جاری</p>
            <p className="hr-candidates__metric-value hr-candidates__metric-value--warning tabular-nums">
              {toFa(counts.pending + counts.in_progress)}
            </p>
          </div>
          <div className="hr-candidates__metric">
            <p className="hr-candidates__metric-label">تکمیل‌شده</p>
            <p className="hr-candidates__metric-value hr-candidates__metric-value--success tabular-nums">
              {toFa(counts.completed)}
            </p>
          </div>
        </div>
      </div>

      {/* Create Custom Exam Assignment Card */}
      <section className="hr-candidates__create-card">
        <div className="hr-candidates__create-heading">
          <div className="hr-candidates__create-icon-box">
            <span className="material-symbols-outlined hr-candidates__create-icon">
              add_link
            </span>
          </div>
          <div>
            <h2 className="hr-candidates__create-title">
              ایجاد آزمون جدید برای داوطلب
            </h2>
            <p className="hr-candidates__create-description">
              آزمون از قالب انتخابی ساخته و منتشر می‌شود، سپس داوطلب با سؤالات
              همان قالب ثبت و لینک اختصاصی او صادر می‌شود.
            </p>
          </div>
        </div>

        <form
          onSubmit={handleCreateSubmit}
          className="hr-candidates__create-form"
        >
          <div className="hr-candidates__field">
            <label
              htmlFor="candidate-first-name"
              className="hr-candidates__field-label"
            >
              نام *
            </label>
            <input
              type="text"
              id="candidate-first-name"
              autoComplete="given-name"
              required
              value={firstName}
              onChange={(e) => setFirstName(e.target.value)}
              placeholder="نام"
              className="hr-candidates__field-control"
            />
          </div>

          <div className="hr-candidates__field">
            <label
              htmlFor="candidate-last-name"
              className="hr-candidates__field-label"
            >
              نام خانوادگی *
            </label>
            <input
              type="text"
              id="candidate-last-name"
              autoComplete="family-name"
              required
              value={lastName}
              onChange={(e) => setLastName(e.target.value)}
              placeholder="نام خانوادگی"
              className="hr-candidates__field-control"
            />
          </div>

          <div className="hr-candidates__field">
            <label
              htmlFor="candidate-phone"
              className="hr-candidates__field-label"
            >
              شماره تماس
            </label>
            <input
              type="tel"
              id="candidate-phone"
              autoComplete="tel"
              inputMode="tel"
              dir="ltr"
              value={phone}
              onChange={(e) => setPhone(e.target.value)}
              placeholder="0912..."
              className="hr-candidates__field-control hr-candidates__field-control--ltr"
            />
          </div>

          <div className="hr-candidates__field">
            <label
              htmlFor="candidate-email"
              className="hr-candidates__field-label"
            >
              ایمیل
            </label>
            <input
              type="email"
              id="candidate-email"
              autoComplete="email"
              dir="ltr"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="email@example.com"
              className="hr-candidates__field-control hr-candidates__field-control--ltr"
            />
          </div>

          <div className="hr-candidates__field hr-candidates__field--double">
            <label className="hr-candidates__field-label">
              انتخاب قالب آزمون
            </label>
            <select
              value={selectedTemplateId ?? ""}
              onChange={(e) => handleTemplateChange(e.target.value)}
              disabled={isLoadingTemplates || templates.length === 0}
              className="hr-candidates__field-control hr-candidates__field-control--medium"
            >
              {isLoadingTemplates && (
                <option value="">در حال دریافت قالب‌ها...</option>
              )}
              {!isLoadingTemplates && templates.length === 0 && (
                <option value="">قالبی موجود نیست</option>
              )}
              {templates.map((tpl) => (
                <option key={tpl.id} value={tpl.id}>
                  {tpl.name} ({toFa(tpl.question_count)} سؤال)
                </option>
              ))}
            </select>
            {templatesError && (
              <p className="hr-management__empty-state" role="alert">
                <span>{templatesError}</span>
                <button
                  type="button"
                  onClick={() => void loadTemplates()}
                  className="hr-management__list-retry"
                >
                  تلاش دوباره
                </button>
              </p>
            )}
          </div>

          <div>
            <label className="hr-candidates__field-label">
              مهلت اعتبار لینک
            </label>
            <select
              value={expiryHours}
              onChange={(e) => setExpiryHours(Number(e.target.value))}
              className="hr-candidates__field-control"
            >
              <option value={24}>۲۴ ساعت</option>
              <option value={48}>۴۸ ساعت</option>
              <option value={72}>۷۲ ساعت</option>
              <option value={168}>۷ روز</option>
            </select>
          </div>

          <div className="hr-candidates__duration-fields">
            <div>
              <label
                htmlFor="candidate-duration"
                className="hr-candidates__field-label hr-candidates__field-label--compact"
              >
                مدت (دقیقه)
              </label>
              <select
                id="candidate-duration"
                value={customDuration}
                onChange={(e) => setCustomDuration(Number(e.target.value))}
                className="hr-candidates__field-control hr-candidates__field-control--compact hr-candidates__field-control--center tabular-nums"
              >
                {Array.from(
                  {
                    length:
                      MAX_EXAM_DURATION_MINUTES - MIN_EXAM_DURATION_MINUTES + 1,
                  },
                  (_, index) => MIN_EXAM_DURATION_MINUTES + index,
                ).map((minutes) => (
                  <option key={minutes} value={minutes}>
                    {toFa(minutes)}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label className="hr-candidates__field-label hr-candidates__field-label--compact hr-candidates__field-label--muted">
                سؤالات (قالب)
              </label>
              <input
                type="text"
                readOnly
                value={toFa(selectedTemplate?.question_count ?? 0)}
                className="hr-candidates__field-control hr-candidates__field-control--compact hr-candidates__field-control--readonly tabular-nums"
                title="تعداد سؤالات مستقیماً از قالب انتخابی خوانده می‌شود"
              />
            </div>
          </div>

          <div className="hr-candidates__form-footer">
            <span className="hr-candidates__template-note">
              <span className="material-symbols-outlined hr-candidates__template-note-icon">
                info
              </span>
              <span>
                قالب انتخاب‌شده:{" "}
                <strong className="hr-candidates__template-note-title">
                  {selectedTemplate?.name ?? "—"}
                </strong>{" "}
                ({toFa(selectedTemplate?.question_count ?? 0)} سؤال استاندارد)
              </span>
            </span>

            <button
              type="submit"
              disabled={isIssuing}
              className="hr-candidates__create-button"
            >
              <span className="material-symbols-outlined hr-candidates__create-button-icon">
                send
              </span>
              <span>
                {isIssuing
                  ? "در حال ثبت در سامانه..."
                  : "ایجاد و صدور لینک آزمون"}
              </span>
            </button>
          </div>
        </form>

        {issueError && (
          <p
            className="hr-candidates__notice hr-candidates__notice--error"
            role="alert"
          >
            <span className="material-symbols-outlined hr-candidates__notice-icon">
              error
            </span>
            <span>{issueError}</span>
          </p>
        )}

        {/* Newly Created Invite Callout */}
        {latestInvitation && (
          <div className="hr-candidates__invite-ready">
            <div className="hr-candidates__invite-ready-copy">
              <span className="material-symbols-outlined hr-candidates__invite-ready-icon">
                check_circle
              </span>
              <div>
                <p className="hr-candidates__invite-ready-title">
                  لینک اختصاصی آزمون برای {latestInvitation.candidateName} آماده
                  است:
                </p>
                <p className="hr-candidates__invite-url" dir="ltr">
                  {latestInvitation.url}
                </p>
                <p className="hr-candidates__invite-note">
                  این توکن فقط همین یک‌بار نمایش داده می‌شود. اگر آن را از دست
                  بدهید، امکان بازیابی وجود ندارد و باید برای داوطلب دعوت‌نامه
                  جدید صادر کنید.
                </p>
              </div>
            </div>
            <div className="hr-candidates__invite-actions">
              <button
                type="button"
                onClick={() =>
                  handleCopyInvite(
                    latestInvitation.url,
                    latestInvitation.candidateName,
                  )
                }
                className="hr-candidates__copy-button"
              >
                <span className="material-symbols-outlined hr-candidates__small-action-icon">
                  content_copy
                </span>
                <span>کپی لینک</span>
              </button>
              {/* <button
                type="button"
                onClick={() =>
                  navigate('candidate', { candidateToken: latestInvitation.token })
                }
                className="hr-candidates__preview-button"
              >
                <span className="material-symbols-outlined hr-candidates__small-action-icon">
                  play_arrow
                </span>
                <span>اجرا در پورتال داوطلب</span>
              </button> */}
            </div>
          </div>
        )}
      </section>

      {/* Exam Selector + Candidates Table Card */}
      <section className="hr-candidates__table-card">
        <div className="hr-candidates__exam-bar">
          <div className="hr-candidates__exam-bar-field">
            <label
              htmlFor="exam-select"
              className="hr-candidates__field-label hr-candidates__field-label--compact"
            >
              آزمون
            </label>
            <select
              id="exam-select"
              value={selectedExamId ?? ""}
              onChange={(e) => {
                const parsed = Number(e.target.value);
                setSelectedExamId(
                  Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null,
                );
              }}
              disabled={isLoadingExams || exams.length === 0}
              className="hr-candidates__field-control hr-candidates__field-control--medium"
            >
              {isLoadingExams && (
                <option value="">در حال دریافت آزمون‌ها...</option>
              )}
              {!isLoadingExams && exams.length === 0 && (
                <option value="">آزمونی ثبت نشده است</option>
              )}
              {!isLoadingExams && exams.length > 0 && (
                <option value="">همه آزمون‌ها</option>
              )}
              {exams.map((exam) => (
                <option key={exam.id} value={exam.id}>
                  {exam.name} — {EXAM_STATUS_LABELS[exam.status] ?? exam.status}
                </option>
              ))}
            </select>
          </div>

          {selectedExam && (
            <div className="hr-candidates__exam-meta">
              <span className="hr-candidates__exam-meta-item tabular-nums">
                مدت: {toFa(selectedExam.duration_minutes)} دقیقه
              </span>
              <span className="hr-candidates__exam-meta-item">
                بازه دسترسی: {formatDateTimeFa(selectedExam.available_from)} تا{" "}
                {formatDateTimeFa(selectedExam.available_until)}
              </span>
              <span
                className={`hr-candidates__exam-status hr-candidates__exam-status--${selectedExam.status.toLowerCase()}`}
              >
                {EXAM_STATUS_LABELS[selectedExam.status] ?? selectedExam.status}
              </span>
            </div>
          )}

          <button
            type="button"
            onClick={() => setIsCancelDialogOpen(true)}
            disabled={!canCancelSelectedExam || isCancelling}
            className="hr-candidates__row-button hr-candidates__row-button--cancel hr-candidates__exam-cancel"
            title={
              canCancelSelectedExam
                ? "لغو کل آزمون انتخابی"
                : "آزمونی برای لغو انتخاب نشده است"
            }
          >
            <span className="material-symbols-outlined hr-candidates__row-button-icon">
              cancel
            </span>
            <span>لغو آزمون</span>
          </button>
        </div>

        {examsError && (
          <p
            className="hr-candidates__notice hr-candidates__notice--error"
            role="alert"
          >
            <span className="material-symbols-outlined hr-candidates__notice-icon">
              error
            </span>
            <span>{examsError}</span>
            <button
              type="button"
              onClick={() => void loadExams()}
              className="hr-management__list-retry"
            >
              تلاش دوباره
            </button>
          </p>
        )}

        <div className="hr-candidates__table-toolbar">
          <div className="hr-candidates__filters">
            {STATUS_FILTERS.map((f) => (
              <button
                key={f.id}
                type="button"
                onClick={() => setStatusFilter(f.id)}
                className={`hr-candidates__filter ${
                  statusFilter === f.id
                    ? "hr-candidates__filter--active"
                    : "hr-candidates__filter--idle"
                }`}
              >
                {f.label}
              </button>
            ))}
          </div>

          <div className="hr-candidates__search">
            <span className="material-symbols-outlined hr-candidates__search-icon">
              search
            </span>
            <input
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="جستجوی نام، ایمیل یا شماره تماس..."
              className="hr-candidates__search-input"
            />
          </div>
        </div>

        <div className="hr-candidates__table-scroll">
          <table className="hr-candidates__table">
            <thead>
              <tr className="hr-candidates__table-heading-row">
                <th className="hr-candidates__table-cell--candidate">داوطلب</th>
                {showExamColumn && (
                  <th className="hr-candidates__table-cell--center">
                    نام آزمون
                  </th>
                )}
                <th className="hr-candidates__table-cell--center">
                  وضعیت دعوت
                </th>
                <th className="hr-candidates__table-cell--center">
                  وضعیت آزمون
                </th>
                <th className="hr-candidates__table-cell--center">وضعیت</th>
                <th className="hr-candidates__table-cell--actions">عملیات</th>
              </tr>
            </thead>
            <tbody className="hr-candidates__table-body">
              {isLoadingCandidates && (
                <tr>
                  <td
                    colSpan={columnCount}
                    className="hr-candidates__empty-state"
                    aria-live="polite"
                  >
                    در حال دریافت داوطلبان از سامانه...
                  </td>
                </tr>
              )}

              {!isLoadingCandidates &&
                filteredCandidates.map((cand, index) => {
                  const status = toDisplayStatus(cand);
                  const contact = [cand.phone, cand.email]
                    .filter(Boolean)
                    .join(" / ");
                  return (
                    <tr
                      key={`${cand.examId}-${cand.first_name}-${cand.last_name}-${index}`}
                      className="hr-candidates__table-row"
                    >
                      <td className="hr-candidates__table-cell hr-candidates__table-cell--candidate">
                        <div className="hr-candidates__candidate-identity">
                          <div className="hr-candidates__candidate-avatar">
                            {initialsOf(cand.first_name, cand.last_name)}
                          </div>
                          <div>
                            <p className="hr-candidates__candidate-name">
                              {cand.first_name} {cand.last_name}
                            </p>
                            <p
                              className="hr-candidates__candidate-contact"
                              dir="ltr"
                            >
                              {contact || "—"}
                            </p>
                          </div>
                        </div>
                      </td>
                      {showExamColumn && (
                        <td className="hr-candidates__table-cell hr-candidates__table-cell--center">
                          <span className="hr-candidates__duration">
                            {cand.examName}
                          </span>
                        </td>
                      )}
                      <td className="hr-candidates__table-cell hr-candidates__table-cell--center">
                        <span className="hr-candidates__duration">
                          {INVITATION_STATUS_LABELS[cand.invitation_status] ??
                            cand.invitation_status}
                        </span>
                      </td>
                      <td className="hr-candidates__table-cell hr-candidates__table-cell--center">
                        <span className="hr-candidates__duration">
                          {cand.attempt_status
                            ? (ATTEMPT_STATUS_LABELS[cand.attempt_status] ??
                              cand.attempt_status)
                            : "—"}
                        </span>
                      </td>
                      <td className="hr-candidates__table-cell hr-candidates__table-cell--center">
                        {renderStatusBadge(status)}
                      </td>
                      <td className="hr-candidates__table-cell hr-candidates__table-cell--actions">
                        <div className="hr-candidates__row-actions">
                          <span
                            className="hr-candidates__token-unavailable"
                            title="سرور فقط هش توکن دعوت را نگه می‌دارد و توکن خام تنها یک‌بار هنگام صدور بازگردانده می‌شود."
                          >
                            <span className="material-symbols-outlined hr-candidates__row-button-icon">
                              lock
                            </span>
                            <span>لینک قابل بازیابی نیست</span>
                          </span>
                        </div>
                      </td>
                    </tr>
                  );
                })}

              {!isLoadingCandidates && candidatesError && (
                <tr>
                  <td
                    colSpan={columnCount}
                    className="hr-candidates__empty-state"
                    role="alert"
                  >
                    <span>{candidatesError}</span>
                    <button
                      type="button"
                      onClick={() => void loadCandidates(selectedExamId)}
                      className="hr-management__list-retry"
                    >
                      تلاش دوباره
                    </button>
                  </td>
                </tr>
              )}

              {!isLoadingCandidates &&
                !candidatesError &&
                candidatesPartialError && (
                  <tr>
                    <td
                      colSpan={columnCount}
                      className="hr-candidates__empty-state"
                      role="alert"
                    >
                      <span>{candidatesPartialError}</span>
                      <button
                        type="button"
                        onClick={() => void loadCandidates(selectedExamId)}
                        className="hr-management__list-retry"
                      >
                        تلاش دوباره
                      </button>
                    </td>
                  </tr>
                )}

              {!isLoadingCandidates &&
                !candidatesError &&
                filteredCandidates.length === 0 && (
                  <tr>
                    <td
                      colSpan={columnCount}
                      className="hr-candidates__empty-state"
                    >
                      {candidates.length === 0
                        ? selectedExamId === null
                          ? "برای هیچ آزمونی هنوز داوطلبی ثبت نشده است."
                          : "برای این آزمون هنوز داوطلبی ثبت نشده است."
                        : "موردی با فیلترهای انتخابی یافت نشد."}
                    </td>
                  </tr>
                )}
            </tbody>
          </table>
        </div>
      </section>

      {/* Exam Cancellation Confirmation Modal */}
      {isCancelDialogOpen && selectedExam && (
        <div
          className="hr-candidates__cancel-overlay"
          onClick={() => setIsCancelDialogOpen(false)}
        >
          <div
            className="hr-candidates__cancel-dialog"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="hr-candidates__cancel-heading">
              <div className="hr-candidates__cancel-icon-box">
                <span className="material-symbols-outlined hr-candidates__cancel-icon">
                  cancel
                </span>
              </div>
              <div>
                <h3 className="hr-candidates__cancel-title">لغو آزمون</h3>
                <p className="hr-candidates__cancel-copy">
                  آیا از لغو آزمون{" "}
                  <strong className="hr-candidates__cancel-candidate">
                    {selectedExam.name}
                  </strong>{" "}
                  اطمینان دارید؟ پس از لغو، دعوت‌نامه‌های این آزمون دیگر قابل
                  استفاده نخواهند بود.
                </p>
              </div>
            </div>

            <div className="hr-candidates__cancel-actions">
              <button
                type="button"
                onClick={() => setIsCancelDialogOpen(false)}
                className="hr-candidates__cancel-dismiss"
              >
                انصراف
              </button>
              <button
                type="button"
                onClick={() => void handleCancelExam()}
                disabled={isCancelling}
                className="hr-candidates__cancel-confirm"
              >
                {isCancelling ? "در حال لغو..." : "تأیید و لغو آزمون"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
