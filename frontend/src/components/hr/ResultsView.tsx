import React, { useMemo, useState } from 'react';
import { useApp } from '../../context/AppContext';
import type { ExamAttempt } from '../../types';
import { toFa } from '../../utils/persian';
import { AttemptReportModal } from './AttemptReportModal';

interface ChatMessage {
  id: string;
  sender: 'user' | 'assistant';
  text: string;
  isGuardrailRefusal?: boolean;
}

const FAQ_CHIPS = [
  'کمترین و بیشترین نمره کدام داوطلبان بوده؟',
  'چند درصد شرکت‌کنندگان نمره بالای ۷۰ کسب کرده‌اند؟',
  'آمار تخلفات و خروج از تب چگونه بوده است؟',
  'آیا پویا فرهادی را استخدام کنیم؟',
];

export const ResultsView: React.FC = () => {
  const { examReports, attempts, setHrExamSection } = useApp();

  const [expandedReportId, setExpandedReportId] = useState<string>('rep-react');
  const [selectedAttempt, setSelectedAttempt] = useState<ExamAttempt | null>(null);
  const [selectedAttemptExamTitle, setSelectedAttemptExamTitle] = useState<string>('');

  // Data-Bound LLM Assistant state
  const [chatInput, setChatInput] = useState('');
  const [messages, setMessages] = useState<ChatMessage[]>([
    {
      id: 'init-1',
      sender: 'assistant',
      text: 'سلام! من دستیار تحلیلی داده‌محور سامانه ارزیابی هستم. می‌توانید پرسش‌های آماری خود درباره نمرات، میانگین‌ها، وضعیت تکمیل و رخدادهای نظارتی ثبت‌شده را بپرسید.',
    },
  ]);

  const metrics = useMemo(() => {
    const scored = attempts.filter((a) => a.score !== null);
    const avg =
      scored.length > 0
        ? (scored.reduce((s, a) => s + (a.score ?? 0), 0) / scored.length).toFixed(1)
        : '۰';
    const passed = scored.filter((a) => (a.score ?? 0) >= 70).length;
    const total = attempts.length;
    const critical = attempts.filter((a) => a.tabExitCount >= 2 || a.copyCount >= 1).length;

    const statusCounts = {
      completed: attempts.filter((a) => a.status === 'ثبت‌شده').length,
      timeout: attempts.filter((a) => a.status === 'اتمام زمان').length,
      disconnected: attempts.filter((a) => a.status === 'قطع‌شده').length,
      other: attempts.filter((a) => a.status === 'شروع‌نشده' || a.status === 'لغوشده').length,
    };

    const bands = [
      {
        label: '۹۰ تا ۱۰۰ (عالی)',
        count: scored.filter((a) => (a.score ?? 0) >= 90).length,
        color: 'hr-results__band-fill--success',
      },
      {
        label: '۷۰ تا ۸۹ (قبول)',
        count: scored.filter((a) => (a.score ?? 0) >= 70 && (a.score ?? 0) < 90).length,
        color: 'hr-results__band-fill--info',
      },
      {
        label: '۵۰ تا ۶۹ (مرزی)',
        count: scored.filter((a) => (a.score ?? 0) >= 50 && (a.score ?? 0) < 70).length,
        color: 'hr-results__band-fill--warning',
      },
      {
        label: 'زیر ۵۰ (نیازمند تقویت)',
        count: scored.filter((a) => (a.score ?? 0) < 50).length,
        color: 'hr-results__band-fill--error',
      },
    ];

    const sortedByScore = [...scored].sort((a, b) => (b.score ?? 0) - (a.score ?? 0));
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
  }, [attempts]);

  const computeDataBoundResponse = (query: string): { text: string; refused?: boolean } => {
    const q = query.trim();
    const guardrailKeywords = ['استخدام', 'بگیریم', 'توصیه', 'شایسته', 'پیشنهاد', 'بهتر است', 'قضاوت', 'رد کنیم'];
    if (guardrailKeywords.some((kw) => q.includes(kw))) {
      return {
        refused: true,
        text: 'محدودیت ایمنی دستیار: این دستیار صرفاً مجاز به گزارش داده‌های آماری ثبت‌شده است و امکان صدور توصیه استخدامی، رتبه‌بندی شخصیتی یا پیشنهاد پذیرش/رد داوطلبان را ندارد. تصمیم نهایی بر عهده کارشناس منابع انسانی است.',
      };
    }

    if (q.includes('کمترین') || q.includes('بیشترین') || q.includes('بالاترین')) {
      const highText = metrics.highest
        ? `بیشترین نمره ثبت‌شده متعلق به ${metrics.highest.candidateName} با امتیاز ${toFa(metrics.highest.score ?? 0)}`
        : 'داده‌ای ثبت نشده است';
      const lowText = metrics.lowest
        ? `و کمترین نمره متعلق به ${metrics.lowest.candidateName} با امتیاز ${toFa(metrics.lowest.score ?? 0)} است.`
        : '';
      return {
        text: `بر اساس ${toFa(metrics.scoredCount)} آزمون نمره‌گذاری‌شده: ${highText} ${lowText} میانگین کل نمرات برابر با ${toFa(metrics.avg)} از ۱۰۰ است.`,
      };
    }

    if (q.includes('تخلف') || q.includes('تب') || q.includes('کپی') || q.includes('هشدار')) {
      return {
        text: `در مجموع ${toFa(metrics.total)} نشست بررسی‌شده، ${toFa(metrics.totalTabExits)} مورد خروج از تب (Tab Switch) و ${toFa(metrics.totalCopies)} مورد تلاش برای کپی متن سؤال در لاگ سرور ثبت گردیده است. تعداد ${toFa(metrics.critical)} نشست دارای رخداد با حساسیت بالا بوده‌اند.`,
      };
    }

    if (q.includes('درصد') || q.includes('۷۰') || q.includes('قبول') || q.includes('موفق')) {
      return {
        text: `از میان ${toFa(metrics.scoredCount)} داوطلب دارای نمره نهایی، ${toFa(metrics.passed)} نفر (${toFa(metrics.passRate)}٪) موفق به کسب نمره ۷۰ یا بالاتر شده‌اند.`,
      };
    }

    return {
      text: `خلاصه آماری لحظه‌ای سامانه: کل نشست‌های ثبت‌شده ${toFa(metrics.total)} مورد، میانگین نمرات ${toFa(metrics.avg)} از ۱۰۰، نرخ قبولی (۷۰ به بالا) ${toFa(metrics.passRate)}٪ و تعداد نشست‌های نیازمند بازبینی نظارتی ${toFa(metrics.critical)} مورد است.`,
    };
  };

  const handleSendQuery = (customText?: string) => {
    const q = (customText ?? chatInput).trim();
    if (!q) return;

    const userMsg: ChatMessage = { id: `u-${messages.length}`, sender: 'user', text: q };
    const reply = computeDataBoundResponse(q);
    const botMsg: ChatMessage = {
      id: `a-${messages.length + 1}`,
      sender: 'assistant',
      text: reply.text,
      isGuardrailRefusal: reply.refused,
    };

    setMessages((prev) => [...prev, userMsg, botMsg]);
    if (!customText) setChatInput('');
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
            مرور کارنامه‌ها، شاخص‌های توزیع نمره، رخدادهای نظارتی و پرسش‌وجوی آماری از داده‌های واقعی
          </p>
        </div>

        <button
          type="button"
          onClick={() => setHrExamSection('exam-report', examReports[0]?.id)}
          className="hr-results__detail-link"
        >
          <span className="material-symbols-outlined hr-results__detail-link-icon">assessment</span>
          <span>مشاهده گزارش تفصیلی آزمون</span>
        </button>
      </div>

      {/* 4 KPI Cards */}
      <div className="hr-results__kpi-grid">
        <div className="hr-results__kpi">
          <div>
            <p className="hr-results__kpi-label">میانگین کل نمرات</p>
            <p className="hr-results__kpi-value tabular-nums">
              {toFa(metrics.avg)} <span className="hr-results__kpi-unit">/ ۱۰۰</span>
            </p>
          </div>
          <div className="hr-results__kpi-icon hr-results__kpi-icon--info">
            <span className="material-symbols-outlined hr-results__kpi-icon-symbol">analytics</span>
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
            <span className="material-symbols-outlined hr-results__kpi-icon-symbol">groups</span>
          </div>
        </div>

        <div className="hr-results__kpi">
          <div>
            <p className="hr-results__kpi-label">کسب حدنصاب (≥۷۰)</p>
            <p className="hr-results__kpi-value hr-results__kpi-value--success tabular-nums">
              {toFa(metrics.passed)} نفر{' '}
              <span className="hr-results__kpi-rate">({toFa(metrics.passRate)}٪)</span>
            </p>
          </div>
          <div className="hr-results__kpi-icon hr-results__kpi-icon--success">
            <span className="material-symbols-outlined hr-results__kpi-icon-symbol">verified</span>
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
            <span className="material-symbols-outlined hr-results__kpi-icon-symbol">gpp_maybe</span>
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
              style={{ width: `${(metrics.statusCounts.completed / Math.max(1, metrics.total)) * 100}%` }}
              title="ثبت‌شده"
            />
            <div
              className="hr-results__stacked-fill hr-results__stacked-fill--timeout"
              style={{ width: `${(metrics.statusCounts.timeout / Math.max(1, metrics.total)) * 100}%` }}
              title="اتمام زمان"
            />
            <div
              className="hr-results__stacked-fill hr-results__stacked-fill--disconnected"
              style={{ width: `${(metrics.statusCounts.disconnected / Math.max(1, metrics.total)) * 100}%` }}
              title="قطع‌شده"
            />
            <div
              className="hr-results__stacked-fill hr-results__stacked-fill--other"
              style={{ width: `${(metrics.statusCounts.other / Math.max(1, metrics.total)) * 100}%` }}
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
                    <span className="hr-results__score-band-label">{band.label}</span>
                    <span className="hr-results__score-band-count tabular-nums">
                      {toFa(band.count)} نفر ({toFa(pct)}٪)
                    </span>
                  </div>
                  <div className="hr-results__score-band-track">
                    <div className={`hr-results__score-band-fill ${band.color}`} style={{ width: `${pct}%` }} />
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
              <span className="material-symbols-outlined hr-results__assistant-icon">query_stats</span>
            </div>
            <div className="hr-results__assistant-brand-copy">
              <h2 className="hr-results__assistant-title">
                دستیار هوشمند پاسخگویی به نتایج ارزیابی (Data-Bound)
              </h2>
              <p className="hr-results__assistant-description">
                پاسخ‌دهی دقیق بر پایه داده‌های آماری و گزارش‌های واقعی ثبت‌شده در سامانه
              </p>
            </div>
          </div>
          <span className="hr-results__guardrail-badge">
            <span className="material-symbols-outlined hr-results__guardrail-icon">policy</span>
            دارای گاردریل عدم توصیه استخدامی
          </span>
        </div>

        {/* Guardrail Notice */}
        <div className="hr-results__guardrail-notice">
          <span className="material-symbols-outlined hr-results__guardrail-notice-icon">
            gavel
          </span>
          <span>
            این دستیار فقط ارقام و رخدادهای ثبت‌شده را تحلیل می‌کند و از ارائه هرگونه نظر استخدامی یا قضاوت درباره صلاحیت داوطلبان خودداری می‌نماید.
          </span>
        </div>

        {/* Chat Log */}
        <div className="hr-results__chat-log">
          {messages.map((msg) => (
            <div
              key={msg.id}
              className={`hr-results__chat-message ${msg.sender === 'user' ? 'hr-results__chat-message--user' : 'hr-results__chat-message--assistant'}`}
            >
              <div
                className={`hr-results__chat-bubble ${
                  msg.sender === 'user'
                    ? 'hr-results__chat-bubble--user'
                    : msg.isGuardrailRefusal
                      ? 'hr-results__chat-bubble--refusal'
                      : 'hr-results__chat-bubble--assistant'
                }`}
              >
                {msg.text}
              </div>
            </div>
          ))}
        </div>

        {/* FAQ Chips & Input */}
        <div className="hr-results__chat-controls">
          <div className="hr-results__faq-list">
            {FAQ_CHIPS.map((chip) => (
              <button
                key={chip}
                type="button"
                onClick={() => handleSendQuery(chip)}
                className="hr-results__faq-chip"
              >
                {chip}
              </button>
            ))}
          </div>

          <form
            onSubmit={(e) => {
              e.preventDefault();
              handleSendQuery();
            }}
            className="hr-results__chat-form"
          >
            <input
              type="text"
              value={chatInput}
              onChange={(e) => setChatInput(e.target.value)}
              placeholder="پرسش آماری خود را درباره نتایج بنویسید (مثال: چند نفر بالای ۷۰ گرفتند؟)"
              className="hr-results__chat-input"
            />
            <button
              type="submit"
              className="hr-results__chat-submit"
            >
              <span className="material-symbols-outlined hr-results__chat-submit-icon">send</span>
              <span>پرسش</span>
            </button>
          </form>
        </div>
      </section>

      {/* Collapsible Per-Template Attempt Accordions */}
      <section className="hr-results__reports-section">
        <h2 className="hr-results__reports-title">کارنامه تفکیکی به تفکیک آزمون</h2>

        {examReports.map((rep) => {
          const isOpen = expandedReportId === rep.id;
          const repAttempts = attempts.filter((a) => a.examId === rep.id);

          return (
            <div
              key={rep.id}
              className="hr-results__report-card"
            >
              <div
                role="button"
                tabIndex={0}
                onClick={() => setExpandedReportId(isOpen ? '' : rep.id)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ')
                    setExpandedReportId(isOpen ? '' : rep.id);
                }}
                className="hr-results__report-summary"
              >
                <div className="hr-results__report-heading">
                  <div className="hr-results__report-icon-box">
                    <span className="material-symbols-outlined hr-results__report-icon">{rep.icon}</span>
                  </div>
                  <div className="hr-results__report-heading-copy">
                    <div className="hr-results__report-title-row">
                      <h3 className="hr-results__report-name">{rep.title}</h3>
                      <span className="hr-results__report-code">
                        {rep.templateCode}
                      </span>
                    </div>
                    <p className="hr-results__report-meta tabular-nums">
                      کل شرکت‌کنندگان: {toFa(rep.totalAttempts)} • میانگین نمره:{' '}
                      {toFa(rep.avgScore)} • موفق: {toFa(rep.successCount)}
                    </p>
                  </div>
                </div>

                <div className="hr-results__report-actions">
                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      setHrExamSection('exam-report', rep.id);
                    }}
                    className="hr-results__report-detail-button"
                  >
                    گزارش جامع آزمون
                  </button>
                  <span className="material-symbols-outlined hr-results__report-chevron">
                    {isOpen ? 'expand_less' : 'expand_more'}
                  </span>
                </div>
              </div>

              {isOpen && (
                <div className="hr-results__report-table-scroll">
                  <table className="hr-results__report-table">
                    <thead>
                      <tr className="hr-results__report-table-heading">
                        <th className="hr-results__report-cell--candidate">داوطلب</th>
                        <th className="hr-results__report-cell--center">وضعیت</th>
                        <th className="hr-results__report-cell--center">نمره</th>
                        <th className="hr-results__report-cell--center">رخداد نظارتی</th>
                        <th className="hr-results__report-cell--center">تصمیم HR</th>
                        <th className="hr-results__report-cell--details">جزئیات</th>
                      </tr>
                    </thead>
                    <tbody className="hr-results__report-table-body">
                      {repAttempts.map((att) => (
                        <tr
                          key={att.id}
                          onClick={() => {
                            setSelectedAttempt(att);
                            setSelectedAttemptExamTitle(rep.title);
                          }}
                          className="hr-results__attempt-row"
                        >
                          <td className="hr-results__report-cell hr-results__report-cell--candidate hr-results__attempt-name">
                            {att.candidateName}{' '}
                            <span className="hr-results__attempt-id">
                              ({att.id})
                            </span>
                          </td>
                          <td className="hr-results__report-cell hr-results__report-cell--center">{att.status}</td>
                          <td className="hr-results__report-cell hr-results__report-cell--center hr-results__attempt-score tabular-nums">
                            {att.score !== null ? `${toFa(att.score)} / ۱۰۰` : '—'}
                          </td>
                          <td className="hr-results__report-cell hr-results__report-cell--center tabular-nums">
                            {att.eventsCount > 0 ? (
                              <span className="hr-results__event-count hr-results__event-count--warning">
                                {toFa(att.eventsCount)} مورد
                              </span>
                            ) : (
                              <span className="hr-results__event-count hr-results__event-count--success">بدون رخداد</span>
                            )}
                          </td>
                          <td className="hr-results__report-cell hr-results__report-cell--center">
                            <span
                              className={`hr-results__decision-badge ${
                                att.hrDecision === 'پذیرفته‌شده'
                                  ? 'hr-results__decision-badge--accepted'
                                  : att.hrDecision === 'ردشده'
                                    ? 'hr-results__decision-badge--rejected'
                                    : att.hrDecision === 'نیازمند بررسی'
                                      ? 'hr-results__decision-badge--review'
                                      : 'hr-results__decision-badge--unknown'
                              }`}
                            >
                              {att.hrDecision}
                            </span>
                          </td>
                          <td className="hr-results__report-cell hr-results__report-cell--details">
                            <span className="hr-results__view-record">
                              مشاهده پرونده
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
        examTitle={selectedAttemptExamTitle}
        onClose={() => setSelectedAttempt(null)}
      />
    </div>
  );
};
