import React, { useEffect, useMemo, useRef, useState } from "react";
import { useApp } from "../../context/AppContext";
import {
  AssistantChatError,
  resolveAssistantExamTemplateId,
  sendAssistantChatMessage,
} from "../../services/assistant";
import { listExamTemplates } from "../../services/examTemplates";
import type { ExamTemplate } from "../../types";
import {
  canRecordDecision,
  decisionAdministratorName,
  formatDecisionTimestamp,
  listExamResults,
  type ExamResultsRecord,
} from "../../services/examResults";
import { toFa } from "../../utils/persian";
import {
  AttemptReportModal,
  type AttemptReportSelection,
} from "./AttemptReportModal";

interface ChatMessage {
  id: string;
  sender: "user" | "assistant";
  text: string;
  isGuardrailRefusal?: boolean;
  reportAttemptIds?: number[];
  agentUnavailable?: boolean;
}

const FAQ_CHIPS = [
  "تعداد تلاش‌های این آزمون به تفکیک وضعیت چقدر است؟",
  "میانگین، کمترین و بیشترین نمره این آزمون چقدر است؟",
  "کدام تلاش‌ها بیشترین تعداد رخداد ثبت‌شده را دارند؟",
  "کدام تلاش‌ها دارای ضبط ناقص هستند؟",
];

export const ResultsView: React.FC = () => {
  const { setHrExamSection } = useApp();
  const [results, setResults] = useState<ExamResultsRecord[]>([]);
  const [dataState, setDataState] = useState<"loading" | "ready" | "error">(
    "loading",
  );
  const [expandedReportId, setExpandedReportId] = useState<string>("");
  const [selectedAttempt, setSelectedAttempt] =
    useState<AttemptReportSelection | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    listExamResults(controller.signal)
      .then((value) => {
        setResults(value);
        setExpandedReportId(value[0]?.report.id ?? "");
        setDataState("ready");
      })
      .catch(() => {
        if (!controller.signal.aborted) setDataState("error");
      });
    return () => controller.abort();
  }, []);

  const examReports = results.map((item) => item.report);
  const attempts = results.flatMap((item) => item.attempts);

  // Data-Bound LLM Assistant state
  const [chatInput, setChatInput] = useState("");
  const [isSendingChat, setIsSendingChat] = useState(false);
  const sendingChatRef = useRef(false);
  const nextChatMessageId = useRef(1);
  const [pendingTemplateQuery, setPendingTemplateQuery] = useState<
    string | null
  >(null);
  const [templates, setTemplates] = useState<ExamTemplate[]>([]);
  const [selectedTemplateId, setSelectedTemplateId] = useState<number | null>(
    null,
  );
  const [templateState, setTemplateState] = useState<
    "idle" | "loading" | "ready" | "error"
  >("idle");
  const [messages, setMessages] = useState<ChatMessage[]>([
    {
      id: "init-1",
      sender: "assistant",
      text: "سلام! فقط درباره چهار گزارش AI-FR-04 پاسخ می‌دهم: تعداد تلاش‌ها به تفکیک وضعیت، آمار نمره آزمون، تلاش‌های دارای بیشترین رخداد و ضبط ناقص. گزارش ضبط ناقص تا تأیید قواعد وضعیت ضبط در دسترس نیست. برای گزارش آمار نمره، قالب آزمون را انتخاب کنید؛ سایر گزارش‌ها به انتخاب قالب نیاز ندارند.",
    },
  ]);

  const metrics = useMemo(() => {
    const scored = attempts.filter((a) => a.score !== null);
    const stats = results.flatMap((result) =>
      result.statistics.state === "available" ? [result.statistics.data] : [],
    );
    const scoreCount = stats.reduce(
      (sum, item) => sum + item.eligible_finalized_score_count,
      0,
    );
    const avg = scoreCount
      ? (
          stats.reduce(
            (sum, item) =>
              sum + item.average_score * item.eligible_finalized_score_count,
            0,
          ) / scoreCount
        ).toFixed(1)
      : "۰";
    const passed = scored.filter((a) => (a.score ?? 0) >= 70).length;
    const total = attempts.length;
    const critical = attempts.filter(
      (a) => a.tabExitCount >= 2 || a.copyCount >= 1,
    ).length;

    const statusCounts = {
      completed: attempts.filter((a) => a.status === "ثبت‌شده").length,
      timeout: attempts.filter((a) => a.status === "اتمام زمان").length,
      disconnected: attempts.filter((a) => a.status === "قطع‌شده").length,
      other: attempts.filter(
        (a) => a.status === "شروع‌نشده" || a.status === "لغوشده",
      ).length,
    };

    const bands = [
      {
        label: "۹۰ تا ۱۰۰ (عالی)",
        count: scored.filter((a) => (a.score ?? 0) >= 90).length,
        color: "hr-results__band-fill--success",
      },
      {
        label: "۷۰ تا ۸۹ (قبول)",
        count: scored.filter((a) => (a.score ?? 0) >= 70 && (a.score ?? 0) < 90)
          .length,
        color: "hr-results__band-fill--info",
      },
      {
        label: "۵۰ تا ۶۹ (مرزی)",
        count: scored.filter((a) => (a.score ?? 0) >= 50 && (a.score ?? 0) < 70)
          .length,
        color: "hr-results__band-fill--warning",
      },
      {
        label: "زیر ۵۰ (نیازمند تقویت)",
        count: scored.filter((a) => (a.score ?? 0) < 50).length,
        color: "hr-results__band-fill--error",
      },
    ];

    const sortedByScore = [...scored].sort(
      (a, b) => (b.score ?? 0) - (a.score ?? 0),
    );
    const highest = sortedByScore[0];
    const lowest = sortedByScore[sortedByScore.length - 1];
    const totalTabExits = attempts.reduce((s, a) => s + a.tabExitCount, 0);
    const totalCopies = attempts.reduce((s, a) => s + a.copyCount, 0);

    return {
      avg,
      passed,
      total,
      critical,
      scoredCount: scored.length,
      passRate: scored.length ? Math.round((passed / scored.length) * 100) : 0,
      statusCounts,
      bands,
      highest,
      lowest,
      totalTabExits,
      totalCopies,
    };
  }, [attempts, results]);

  const chatErrorMessage = (error: unknown): string => {
    if (!(error instanceof AssistantChatError)) {
      return "\u0627\u0631\u062a\u0628\u0627\u0637 \u0628\u0627 \u062f\u0633\u062a\u06cc\u0627\u0631 \u0628\u0631\u0642\u0631\u0627\u0631 \u0646\u0634\u062f. \u0644\u0637\u0641\u0627\u064b \u062f\u0648\u0628\u0627\u0631\u0647 \u062a\u0644\u0627\u0634 \u06a9\u0646\u06cc\u062f.";
    }
    switch (error.kind) {
      case "authentication":
        return "\u0646\u0634\u0633\u062a \u0634\u0645\u0627 \u0645\u0639\u062a\u0628\u0631 \u0646\u06cc\u0633\u062a. \u0644\u0637\u0641\u0627\u064b \u062f\u0648\u0628\u0627\u0631\u0647 \u0648\u0627\u0631\u062f \u0633\u0627\u0645\u0627\u0646\u0647 \u0634\u0648\u06cc\u062f.";
      case "invalid-request":
        return "\u067e\u06cc\u0627\u0645 \u0627\u0631\u0633\u0627\u0644\u06cc \u0645\u0639\u062a\u0628\u0631 \u0646\u06cc\u0633\u062a. \u0644\u0637\u0641\u0627\u064b \u0645\u062a\u0646 \u067e\u0631\u0633\u0634 \u0631\u0627 \u0628\u0631\u0631\u0633\u06cc \u06a9\u0646\u06cc\u062f.";
      case "timeout":
        return "\u067e\u0627\u0633\u062e\u200c\u06af\u0648\u06cc\u06cc \u0628\u06cc\u0634 \u0627\u0632 \u062d\u062f \u0637\u0648\u0644 \u06a9\u0634\u06cc\u062f. \u0644\u0637\u0641\u0627\u064b \u062f\u0648\u0628\u0627\u0631\u0647 \u062a\u0644\u0627\u0634 \u06a9\u0646\u06cc\u062f.";
      case "network":
        return "\u0627\u0631\u062a\u0628\u0627\u0637 \u0628\u0627 \u0633\u0631\u0648\u0631 \u0628\u0631\u0642\u0631\u0627\u0631 \u0646\u0634\u062f. \u0648\u0636\u0639\u06cc\u062a \u0634\u0628\u06a9\u0647 \u0631\u0627 \u0628\u0631\u0631\u0633\u06cc \u06a9\u0646\u06cc\u062f.";
      case "service":
        return "\u062f\u0633\u062a\u06cc\u0627\u0631 \u0647\u0648\u0634\u0645\u0646\u062f \u0641\u0639\u0644\u0627\u064b \u0642\u0627\u062f\u0631 \u0628\u0647 \u067e\u0627\u0633\u062e\u200c\u06af\u0648\u06cc\u06cc \u0646\u06cc\u0633\u062a. \u0644\u0637\u0641\u0627\u064b \u0628\u0639\u062f\u0627\u064b \u062f\u0648\u0628\u0627\u0631\u0647 \u062a\u0644\u0627\u0634 \u06a9\u0646\u06cc\u062f.";
    }
  };

  useEffect(() => {
    if (pendingTemplateQuery === null) return;
    const controller = new AbortController();
    setTemplateState("loading");
    void (async () => {
      try {
        const first = await listExamTemplates(
          { page: 1, page_size: 100 },
          controller.signal,
        );
        const all = [...first.items];
        for (let page = 2; all.length < first.total; page += 1) {
          const next = await listExamTemplates(
            { page, page_size: 100 },
            controller.signal,
          );
          all.push(...next.items);
          if (next.items.length === 0) break;
        }
        if (controller.signal.aborted) return;
        setTemplates(all);
        setTemplateState("ready");
      } catch {
        if (!controller.signal.aborted) setTemplateState("error");
      }
    })();
    return () => controller.abort();
  }, [pendingTemplateQuery]);

  const handleSendQuery = async (
    customText?: string,
    examTemplateId?: number,
    isTemplateFollowup = false,
  ) => {
    const q = (customText ?? chatInput).trim();
    if (!q || sendingChatRef.current) return;

    sendingChatRef.current = true;
    setIsSendingChat(true);
    const userMsg: ChatMessage = {
      id: "u-" + nextChatMessageId.current++,
      sender: "user",
      text: q,
    };
    if (!customText) setChatInput("");
    if (!isTemplateFollowup) setMessages((prev) => [...prev, userMsg]);

    try {
      const response = await sendAssistantChatMessage(q, examTemplateId);
      if (response.requires_exam_template_selection) {
        setPendingTemplateQuery(q);
        setSelectedTemplateId(null);
      } else {
        setPendingTemplateQuery(null);
        setSelectedTemplateId(null);
      }
      setMessages((prev) => [
        ...prev,
        {
          id: "a-" + nextChatMessageId.current++,
          sender: "assistant",
          text: response.answer,
          reportAttemptIds: response.report_attempt_ids,
          agentUnavailable: response.agent_unavailable,
        },
      ]);
    } catch (error) {
      setMessages((prev) => [
        ...prev,
        {
          id: "a-" + nextChatMessageId.current++,
          sender: "assistant",
          text: chatErrorMessage(error),
        },
      ]);
    } finally {
      sendingChatRef.current = false;
      setIsSendingChat(false);
    }
  };

  const handleTemplateReport = () => {
    if (
      pendingTemplateQuery === null ||
      selectedTemplateId === null ||
      sendingChatRef.current
    )
      return;
    void handleSendQuery(pendingTemplateQuery, selectedTemplateId, true);
  };
  return (
    <div className="hr-results">
      {/* Header */}
      <div className="hr-results__header">
        <div>
          <h1 className="hr-results__title">
            نتایج آزمون‌ها و تحلیل هوشمند داده‌محور
          </h1>
          <p className="hr-results__description">
            مرور کارنامه‌ها، شاخص‌های توزیع نمره، رخدادهای نظارتی و پرسش‌وجوی
            آماری از داده‌های واقعی
          </p>
        </div>

        <button
          type="button"
          onClick={() => setHrExamSection("exam-report", examReports[0]?.id)}
          className="hr-results__detail-link"
        >
          <span className="material-symbols-outlined hr-results__detail-link-icon">
            assessment
          </span>
          <span>مشاهده گزارش تفصیلی آزمون</span>
        </button>
      </div>

      {/* 4 KPI Cards */}
      <div className="hr-results__kpi-grid">
        <div className="hr-results__kpi">
          <div>
            <p className="hr-results__kpi-label">میانگین کل نمرات</p>
            <p className="hr-results__kpi-value tabular-nums">
              {toFa(metrics.avg)}{" "}
              <span className="hr-results__kpi-unit">امتیاز خام</span>
            </p>
          </div>
          <div className="hr-results__kpi-icon hr-results__kpi-icon--info">
            <span className="material-symbols-outlined hr-results__kpi-icon-symbol">
              analytics
            </span>
          </div>
        </div>

        <div className="hr-results__kpi">
          <div>
            <p className="hr-results__kpi-label">کل نشست‌های ارزیابی</p>
            <p className="hr-results__kpi-value tabular-nums">
              {toFa(metrics.total)}
            </p>
          </div>
          <div className="hr-results__kpi-icon hr-results__kpi-icon--neutral">
            <span className="material-symbols-outlined hr-results__kpi-icon-symbol">
              groups
            </span>
          </div>
        </div>

        <div className="hr-results__kpi">
          <div>
            <p className="hr-results__kpi-label">کسب حدنصاب (≥۷۰)</p>
            <p className="hr-results__kpi-value hr-results__kpi-value--success tabular-nums">
              {toFa(metrics.passed)} نفر{" "}
              <span className="hr-results__kpi-rate">
                ({toFa(metrics.passRate)}٪)
              </span>
            </p>
          </div>
          <div className="hr-results__kpi-icon hr-results__kpi-icon--success">
            <span className="material-symbols-outlined hr-results__kpi-icon-symbol">
              verified
            </span>
          </div>
        </div>

        <div className="hr-results__kpi">
          <div>
            <p className="hr-results__kpi-label">نشست با هشدار بالا</p>
            <p className="hr-results__kpi-value hr-results__kpi-value--primary tabular-nums">
              {toFa(metrics.critical)}
            </p>
          </div>
          <div className="hr-results__kpi-icon hr-results__kpi-icon--primary">
            <span className="material-symbols-outlined hr-results__kpi-icon-symbol">
              gpp_maybe
            </span>
          </div>
        </div>
      </div>

      {/* Charts Row: Status Stacked Bar + Score Bands */}
      <div className="hr-results__charts-grid">
        <div className="hr-results__chart-card hr-results__chart-card--status">
          <div className="hr-results__chart-heading">
            <h2 className="hr-results__chart-title">وضعیت تکمیل آزمون‌ها</h2>
            <span className="hr-results__chart-caption tabular-nums">
              مجموع {toFa(metrics.total)} شرکت‌کننده
            </span>
          </div>
          <div className="hr-results__stacked-status-bar">
            <div
              className="hr-results__stacked-fill hr-results__stacked-fill--completed"
              style={{
                width: `${(metrics.statusCounts.completed / Math.max(1, metrics.total)) * 100}%`,
              }}
              title="ثبت‌شده"
            />
            <div
              className="hr-results__stacked-fill hr-results__stacked-fill--timeout"
              style={{
                width: `${(metrics.statusCounts.timeout / Math.max(1, metrics.total)) * 100}%`,
              }}
              title="اتمام زمان"
            />
            <div
              className="hr-results__stacked-fill hr-results__stacked-fill--disconnected"
              style={{
                width: `${(metrics.statusCounts.disconnected / Math.max(1, metrics.total)) * 100}%`,
              }}
              title="قطع‌شده"
            />
            <div
              className="hr-results__stacked-fill hr-results__stacked-fill--other"
              style={{
                width: `${(metrics.statusCounts.other / Math.max(1, metrics.total)) * 100}%`,
              }}
              title="شروع‌نشده / لغوشده"
            />
          </div>
          <div className="hr-results__status-legend">
            <div className="hr-results__legend-item">
              <span className="hr-results__legend-dot hr-results__legend-dot--success" />
              <span>ثبت‌شده ({toFa(metrics.statusCounts.completed)})</span>
            </div>
            <div className="hr-results__legend-item">
              <span className="hr-results__legend-dot hr-results__legend-dot--warning" />
              <span>اتمام زمان ({toFa(metrics.statusCounts.timeout)})</span>
            </div>
            <div className="hr-results__legend-item">
              <span className="hr-results__legend-dot hr-results__legend-dot--error" />
              <span>قطع‌شده ({toFa(metrics.statusCounts.disconnected)})</span>
            </div>
            <div className="hr-results__legend-item">
              <span className="hr-results__legend-dot hr-results__legend-dot--muted" />
              <span>سایر ({toFa(metrics.statusCounts.other)})</span>
            </div>
          </div>
        </div>

        <div className="hr-results__chart-card hr-results__chart-card--bands">
          <h2 className="hr-results__chart-title">توزیع بازه نمرات داوطلبان</h2>
          <div className="hr-results__score-bands">
            {metrics.bands.map((band) => {
              const pct = metrics.scoredCount
                ? Math.round((band.count / metrics.scoredCount) * 100)
                : 0;
              return (
                <div key={band.label}>
                  <div className="hr-results__score-band-heading">
                    <span className="hr-results__score-band-label">
                      {band.label}
                    </span>
                    <span className="hr-results__score-band-count tabular-nums">
                      {toFa(band.count)} نفر ({toFa(pct)}٪)
                    </span>
                  </div>
                  <div className="hr-results__score-band-track">
                    <div
                      className={`hr-results__score-band-fill ${band.color}`}
                      style={{ width: `${pct}%` }}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      </div>

      {/* Data-Bound LLM Assistant */}
      <section className="hr-results__assistant-panel">
        <div className="hr-results__assistant-header">
          <div className="hr-results__assistant-brand">
            <div className="hr-results__assistant-icon-box">
              <span className="material-symbols-outlined hr-results__assistant-icon">
                query_stats
              </span>
            </div>
            <div className="hr-results__assistant-brand-copy">
              <h2 className="hr-results__assistant-title">
                دستیار هوشمند پاسخگویی به نتایج ارزیابی (Data-Bound)
              </h2>
              <p className="hr-results__assistant-description">
                پاسخ‌گویی محدود به چهار گزارش مشخص AI-FR-04 برای آزمون
                انتخاب‌شده
              </p>
            </div>
          </div>
          {/* <span className="hr-results__guardrail-badge">
            <span className="material-symbols-outlined hr-results__guardrail-icon">policy</span>
            دارای گاردریل عدم توصیه استخدامی
          </span> */}
        </div>

        {/* Guardrail Notice */}
        <div className="hr-results__guardrail-notice">
          <span className="material-symbols-outlined hr-results__guardrail-notice-icon">
            gavel
          </span>
          <span>
            این دستیار خارج از چهار گزارش AI-FR-04 تحلیل عمومی یا توصیه استخدامی
            ارائه نمی‌کند و درباره صلاحیت داوطلبان قضاوت نمی‌کند.
          </span>
        </div>

        {pendingTemplateQuery !== null && (
          <div
            className="hr-results__chat-controls flex flex-wrap items-end gap-3"
            aria-live="polite"
          >
            <div className="min-w-60 flex-1">
              <label htmlFor="assistant-template-select">
                قالب آزمون برای گزارش نمره
              </label>
              <select
                id="assistant-template-select"
                value={selectedTemplateId ?? ""}
                onChange={(event) =>
                  setSelectedTemplateId(
                    resolveAssistantExamTemplateId(
                      event.target.value,
                      templates.map((template) => template.id),
                    ),
                  )
                }
                disabled={templateState !== "ready" || isSendingChat}
                className="hr-results__chat-input"
              >
                <option value="">قالب آزمون را انتخاب کنید</option>
                {templates.map((template) => (
                  <option key={template.id} value={template.id}>
                    {template.name}
                  </option>
                ))}
              </select>
            </div>
            <button
              type="button"
              onClick={handleTemplateReport}
              disabled={
                templateState !== "ready" ||
                selectedTemplateId === null ||
                isSendingChat
              }
              className="hr-results__chat-submit"
            >
              اجرای گزارش نمره
            </button>
            {templateState === "loading" && (
              <p role="status">در حال دریافت قالب‌ها…</p>
            )}
            {templateState === "error" && (
              <p role="alert">دریافت قالب‌های آزمون انجام نشد.</p>
            )}
            {templateState === "ready" && templates.length === 0 && (
              <p role="status">قالبی برای انتخاب وجود ندارد.</p>
            )}
          </div>
        )}

        {/* Chat Log */}
        <div className="hr-results__chat-log" aria-busy={isSendingChat}>
          {messages.map((msg) => {
            const reportAttempts = (msg.reportAttemptIds ?? [])
              .map((attemptId) =>
                attempts.find(
                  (attempt) => attempt.backendAttemptId === attemptId,
                ),
              )
              .filter((attempt) => attempt !== undefined);
            return (
              <div
                key={msg.id}
                className={`hr-results__chat-message ${msg.sender === "user" ? "hr-results__chat-message--user" : "hr-results__chat-message--assistant"}`}
              >
                <div
                  className={`hr-results__chat-bubble ${
                    msg.sender === "user"
                      ? "hr-results__chat-bubble--user"
                      : msg.isGuardrailRefusal
                        ? "hr-results__chat-bubble--refusal"
                        : "hr-results__chat-bubble--assistant"
                  }`}
                >
                  {msg.text}
                  {msg.agentUnavailable && (
                    <p role="status" className="pt-2 text-sm">
                      توضیح هوشمند در دسترس نبود؛ نتیجه‌ی محاسبه‌شده‌ی Backend
                      نمایش داده شده است.
                    </p>
                  )}
                  {reportAttempts.length > 0 && (
                    <ul aria-label="تلاش‌های دارای بیشترین تعداد رخداد">
                      {reportAttempts.map((attempt) => (
                        <li key={attempt.backendAttemptId}>
                          <button
                            type="button"
                            onClick={() =>
                              setSelectedAttempt({
                                examId: attempt.backendExamId,
                                attemptId: attempt.backendAttemptId,
                                examTitle:
                                  results.find(
                                    (result) =>
                                      result.exam.id === attempt.backendExamId,
                                  )?.exam.name ?? "",
                              })
                            }
                            className="text-primary underline"
                          >
                            {attempt.candidateName} ·{" "}
                            {toFa(attempt.eventsCount)} رخداد — مشاهده جزئیات
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              </div>
            );
          })}
          {isSendingChat && (
            <div
              className="hr-results__chat-message hr-results__chat-message--assistant"
              aria-live="polite"
            >
              <div className="hr-results__chat-bubble hr-results__chat-bubble--assistant">
                در حال دریافت پاسخ...
              </div>
            </div>
          )}
        </div>

        {/* FAQ Chips & Input */}
        <div className="hr-results__chat-controls">
          <div className="hr-results__faq-list">
            {FAQ_CHIPS.map((chip) => (
              <button
                key={chip}
                type="button"
                onClick={() => {
                  void handleSendQuery(chip);
                }}
                disabled={isSendingChat}
                className="hr-results__faq-chip"
              >
                {chip}
              </button>
            ))}
          </div>

          <form
            onSubmit={(e) => {
              e.preventDefault();
              void handleSendQuery();
            }}
            className="hr-results__chat-form"
          >
            <input
              type="text"
              value={chatInput}
              onChange={(e) => setChatInput(e.target.value)}
              disabled={isSendingChat}
              placeholder="فقط چهار گزارش پشتیبانی‌شده؛ مثلاً: میانگین، کمترین و بیشترین نمره این آزمون چقدر است؟"
              className="hr-results__chat-input"
            />
            <button
              type="submit"
              disabled={isSendingChat || !chatInput.trim()}
              className="hr-results__chat-submit"
            >
              <span className="material-symbols-outlined hr-results__chat-submit-icon">
                send
              </span>
              <span>پرسش</span>
            </button>
          </form>
        </div>
      </section>

      {/* Collapsible Per-Template Attempt Accordions */}
      <section className="hr-results__reports-section">
        <h2 className="hr-results__reports-title">
          کارنامه تفکیکی به تفکیک آزمون
        </h2>

        {dataState === "loading" && (
          <p role="status">در حال دریافت نتایج از سرور…</p>
        )}
        {dataState === "error" && (
          <p role="alert">
            دریافت نتایج آزمون‌ها انجام نشد. اتصال و دسترسی حساب را بررسی و صفحه
            را دوباره بارگذاری کنید.
          </p>
        )}
        {dataState === "ready" && examReports.length === 0 && (
          <p role="status">آزمونی برای نمایش وجود ندارد.</p>
        )}

        {examReports.map((rep) => {
          const isOpen = expandedReportId === rep.id;
          const repAttempts = attempts.filter((a) => a.examId === rep.id);

          return (
            <div key={rep.id} className="hr-results__report-card">
              <div
                role="button"
                tabIndex={0}
                onClick={() => setExpandedReportId(isOpen ? "" : rep.id)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ")
                    setExpandedReportId(isOpen ? "" : rep.id);
                }}
                className="hr-results__report-summary"
              >
                <div className="hr-results__report-heading">
                  <div className="hr-results__report-icon-box">
                    <span className="material-symbols-outlined hr-results__report-icon">
                      {rep.icon}
                    </span>
                  </div>
                  <div className="hr-results__report-heading-copy">
                    <div className="hr-results__report-title-row">
                      <h3 className="hr-results__report-name">{rep.title}</h3>
                      <span className="hr-results__report-code">
                        {rep.templateCode}
                      </span>
                    </div>
                    <p className="hr-results__report-meta tabular-nums">
                      کل تلاش‌ها: {toFa(rep.totalAttempts)} • میانگین امتیاز:{" "}
                      {toFa(rep.avgScore)} • دارای نمره:{" "}
                      {toFa(rep.successCount)}
                    </p>
                  </div>
                </div>

                <div className="hr-results__report-actions">
                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      setHrExamSection("exam-report", rep.id);
                    }}
                    className="hr-results__report-detail-button"
                  >
                    گزارش جامع آزمون
                  </button>
                  <span className="material-symbols-outlined hr-results__report-chevron">
                    {isOpen ? "expand_less" : "expand_more"}
                  </span>
                </div>
              </div>

              {isOpen && (
                <div className="hr-results__report-table-scroll">
                  <table className="hr-results__report-table">
                    <thead>
                      <tr className="hr-results__report-table-heading">
                        <th className="hr-results__report-cell--candidate">
                          داوطلب
                        </th>
                        <th className="hr-results__report-cell--center">
                          وضعیت
                        </th>
                        <th className="hr-results__report-cell--center">
                          نمره رسمی
                        </th>
                        <th className="hr-results__report-cell--center">
                          رخداد نظارتی
                        </th>
                        <th className="hr-results__report-cell--center">
                          تصمیم HR
                        </th>
                        <th className="hr-results__report-cell--details">
                          جزئیات
                        </th>
                      </tr>
                    </thead>
                    <tbody className="hr-results__report-table-body">
                      {repAttempts.map((att) => (
                        <tr
                          key={att.id}
                          onClick={() =>
                            setSelectedAttempt({
                              examId: att.backendExamId,
                              attemptId: att.backendAttemptId,
                              examTitle: rep.title,
                            })
                          }
                          className="hr-results__attempt-row"
                        >
                          <td className="hr-results__report-cell hr-results__report-cell--candidate hr-results__attempt-name">
                            {att.candidateName}{" "}
                            <span className="hr-results__attempt-id">
                              ({att.id})
                            </span>
                          </td>
                          <td className="hr-results__report-cell hr-results__report-cell--center">
                            {att.status}
                            {!canRecordDecision(att.status) && (
                              <span
                                className="hr-results__decision-locked"
                                title="امکان ثبت تصمیم HR برای این وضعیت وجود ندارد"
                              >
                                بدون امکان تصمیم
                              </span>
                            )}
                          </td>
                          <td className="hr-results__report-cell hr-results__report-cell--center hr-results__attempt-score tabular-nums">
                            {att.officialScore !== null
                              ? att.maxScore !== null
                                ? `${toFa(att.officialScore)} از ${toFa(att.maxScore)}`
                                : toFa(att.officialScore)
                              : "ثبت نشده"}
                          </td>
                          <td className="hr-results__report-cell hr-results__report-cell--center tabular-nums">
                            {att.eventsCount > 0 ? (
                              <span className="hr-results__event-count hr-results__event-count--warning">
                                {toFa(att.eventsCount)} مورد
                              </span>
                            ) : (
                              <span className="hr-results__event-count hr-results__event-count--success">
                                بدون رخداد
                              </span>
                            )}
                          </td>
                          <td className="hr-results__report-cell hr-results__report-cell--center">
                            <span
                              className={`hr-results__decision-badge ${
                                att.hrDecision === "پذیرفته‌شده"
                                  ? "hr-results__decision-badge--accepted"
                                  : att.hrDecision === "ردشده"
                                    ? "hr-results__decision-badge--rejected"
                                    : att.hrDecision === "نیازمند بررسی"
                                      ? "hr-results__decision-badge--review"
                                      : "hr-results__decision-badge--unknown"
                              }`}
                            >
                              {att.hrDecision}
                            </span>
                            {att.hrDecision !== "نامشخص" && (
                              <p className="hr-results__decision-meta">
                                {decisionAdministratorName(att) ??
                                  "ثبت‌کننده نامشخص"}
                                {" • "}
                                {formatDecisionTimestamp(
                                  att.hrDecisionUpdatedAt,
                                )}
                              </p>
                            )}
                          </td>
                          <td className="hr-results__report-cell hr-results__report-cell--details">
                            <span className="hr-results__view-record">
                              مشاهده جزئیات
                            </span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          );
        })}
      </section>

      <AttemptReportModal
        attempt={selectedAttempt}
        onClose={() => setSelectedAttempt(null)}
        onDecisionSaved={() => {
          // Refresh the table from the Backend after a saved decision. A failed
          // refresh keeps the rows already on screen rather than blanking them.
          void listExamResults()
            .then((value) => {
              setResults(value);
              setDataState("ready");
            })
            .catch(() => {
              // Keep the last loaded results; the modal already reported the save.
            });
        }}
      />
    </div>
  );
};
