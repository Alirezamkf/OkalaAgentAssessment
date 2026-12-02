import React, { useState } from 'react';
import { useApp } from '../../context/AppContext';
import type { ExamAttempt, HrDecision } from '../../types';
import { toFa } from '../../utils/persian';

interface AttemptReportModalProps {
  attempt: ExamAttempt | null;
  examTitle?: string;
  onClose: () => void;
}

const DECISIONS: { id: HrDecision; label: string; color: string; bg: string }[] = [
  { id: 'پذیرفته‌شده', label: 'پذیرفته‌شده', color: 'hr-attempt-modal__decision-text--success', bg: 'hr-attempt-modal__decision--success' },
  { id: 'نیازمند بررسی', label: 'نیازمند بررسی', color: 'hr-attempt-modal__decision-text--warning', bg: 'hr-attempt-modal__decision--warning' },
  { id: 'ردشده', label: 'ردشده', color: 'hr-attempt-modal__decision-text--error', bg: 'hr-attempt-modal__decision--error' },
  { id: 'نامشخص', label: 'نامشخص', color: 'hr-attempt-modal__decision-text--neutral', bg: 'hr-attempt-modal__decision--neutral' },
];

export const AttemptReportModal: React.FC<AttemptReportModalProps> = ({
  attempt,
  examTitle,
  onClose,
}) => {
  const { updateAttemptDecision, showToast } = useApp();
  const [decision, setDecision] = useState<HrDecision>('نامشخص');
  const [note, setNote] = useState('');
  const [previousAttempt, setPreviousAttempt] = useState(attempt);
  if (attempt !== previousAttempt) {
    setPreviousAttempt(attempt);
    if (attempt) {
      setDecision(attempt.hrDecision);
      setNote(attempt.hrNote ?? '');
    }
  }

  if (!attempt) return null;

  const handleSave = () => {
    updateAttemptDecision(attempt.id, decision, note);
    onClose();
  };

  return (
    <div
      className="hr-attempt-modal-overlay"
      onClick={onClose}
    >
      <div
        className="hr-attempt-modal"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="hr-attempt-modal__header">
          <div className="hr-attempt-modal__identity">
            <div className="hr-attempt-modal__avatar">
              {attempt.initials}
            </div>
              <div className="hr-attempt-modal__identity-copy">
              <div className="hr-attempt-modal__title-row">
                <h2 className="hr-attempt-modal__title">
                  گزارش جامع عملکرد و نظارت: {attempt.candidateName}
                </h2>
                <span className="hr-attempt-modal__attempt-id">
                  {attempt.id}
                </span>
              </div>
              <p className="hr-attempt-modal__meta">
                {examTitle ?? 'آزمون تخصصی ارزیابی هوشمند'} • شروع: {attempt.startTime} • پایان:{' '}
                {attempt.endTime}
              </p>
            </div>
          </div>

          <div className="hr-attempt-modal__actions">
            <button
              type="button"
              onClick={() => {
                window.print?.();
                showToast('نسخه چاپی گزارش آماده گردید.', 'info');
              }}
              className="hr-attempt-modal__print-button"
            >
              <span className="material-symbols-outlined hr-attempt-modal__print-icon">print</span>
              <span>چاپ گزارش</span>
            </button>
            <button
              type="button"
              onClick={onClose}
              className="hr-attempt-modal__close-button"
            >
              <span className="material-symbols-outlined hr-attempt-modal__close-icon">close</span>
            </button>
          </div>
        </div>

        {/* Body */}
        <div className="hr-attempt-modal__body">
          {/* Top 4 KPI Cards */}
          <div className="hr-attempt-modal__summary-grid">
            <div className="hr-attempt-modal__summary-card">
              <p className="hr-attempt-modal__summary-label">امتیاز کل داوطلب</p>
              <p className="hr-attempt-modal__summary-value tabular-nums">
                {attempt.score !== null ? `${toFa(attempt.score)} از ۱۰۰` : 'ثبت‌نشده'}
              </p>
            </div>
            <div className="hr-attempt-modal__summary-card">
              <p className="hr-attempt-modal__summary-label">مدت خالص آزمون</p>
              <p className="hr-attempt-modal__summary-value tabular-nums">
                {attempt.netDurationMinutes !== null
                  ? `${toFa(attempt.netDurationMinutes)} دقیقه`
                  : '—'}
              </p>
            </div>
            <div className="hr-attempt-modal__summary-card">
              <p className="hr-attempt-modal__summary-label">تعداد رخدادهای ثبت‌شده</p>
              <p className="hr-attempt-modal__summary-value hr-attempt-modal__summary-value--warning tabular-nums">
                {toFa(attempt.eventsCount)} مورد
              </p>
            </div>
            <div className="hr-attempt-modal__summary-card">
              <p className="hr-attempt-modal__summary-label">ضریب اطمینان صحت آزمون</p>
              <p
                className={`hr-attempt-modal__summary-value tabular-nums ${
                  attempt.aiConfidence >= 85
                    ? 'hr-attempt-modal__summary-value--success'
                    : attempt.aiConfidence >= 65
                      ? 'hr-attempt-modal__summary-value--warning'
                      : 'hr-attempt-modal__summary-value--error'
                }`}
              >
                {toFa(attempt.aiConfidence)}٪
              </p>
            </div>
          </div>

          {/* Recording & Authenticity Card */}
          <div className="hr-attempt-modal__recording-grid">
            <div className="hr-attempt-modal__recording-card">
              <div className="hr-attempt-modal__section-heading-row">
                <h3 className="hr-attempt-modal__section-heading">
                  <span className="material-symbols-outlined hr-attempt-modal__section-icon hr-attempt-modal__section-icon--primary">
                    videocam
                  </span>
                  <span>اصالت ضبط و محیط آزمون</span>
                </h3>
                <span
                  className={`hr-attempt-modal__recording-status ${
                    attempt.recordingStatus === 'کامل'
                      ? 'hr-attempt-modal__recording-status--complete'
                      : attempt.recordingStatus === 'ناقص'
                        ? 'hr-attempt-modal__recording-status--partial'
                        : 'hr-attempt-modal__recording-status--none'
                  }`}
                >
                  {attempt.recordingStatus}
                </span>
              </div>
              <p className="hr-attempt-modal__recording-detail">{attempt.recordingDetail}</p>
              <div className="hr-attempt-modal__recording-checks">
                <div className="hr-attempt-modal__recording-check">
                  <span className="material-symbols-outlined hr-attempt-modal__check-icon">
                    verified
                  </span>
                  <span>وب‌کم فعال</span>
                </div>
                <div className="hr-attempt-modal__recording-check">
                  <span className="material-symbols-outlined hr-attempt-modal__check-icon">
                    screen_share
                  </span>
                  <span>اشتراک صفحه</span>
                </div>
              </div>
            </div>

            {/* 5 Behavioral Indicators + AI Summary */}
            <div className="hr-attempt-modal__behavior-card">
              <h3 className="hr-attempt-modal__section-heading">
                <span className="material-symbols-outlined hr-attempt-modal__section-icon hr-attempt-modal__section-icon--info">monitoring</span>
                <span>شاخص‌های رفتاری مرورگر و ناظر هوشمند</span>
              </h3>

              <div className="hr-attempt-modal__behavior-grid">
                <div className="hr-attempt-modal__behavior-stat">
                  <p className="hr-attempt-modal__behavior-label">خروج از تب</p>
                  <p className="hr-attempt-modal__behavior-value tabular-nums">
                    {toFa(attempt.tabExitCount)}
                  </p>
                </div>
                <div className="hr-attempt-modal__behavior-stat">
                  <p className="hr-attempt-modal__behavior-label">بازگشت به تب</p>
                  <p className="hr-attempt-modal__behavior-value tabular-nums">
                    {toFa(attempt.tabReturnCount)}
                  </p>
                </div>
                <div className="hr-attempt-modal__behavior-stat">
                  <p className="hr-attempt-modal__behavior-label">تلاش Copy</p>
                  <p className="hr-attempt-modal__behavior-value hr-attempt-modal__behavior-value--warning tabular-nums">
                    {toFa(attempt.copyCount)}
                  </p>
                </div>
                <div className="hr-attempt-modal__behavior-stat">
                  <p className="hr-attempt-modal__behavior-label">تلاش Paste</p>
                  <p className="hr-attempt-modal__behavior-value tabular-nums">
                    {toFa(attempt.pasteCount)}
                  </p>
                </div>
                <div className="hr-attempt-modal__behavior-stat hr-attempt-modal__behavior-stat--idle">
                  <p className="hr-attempt-modal__behavior-label">بی‌عملی (ثانیه)</p>
                  <p className="hr-attempt-modal__behavior-value tabular-nums">
                    {toFa(attempt.idleSeconds)}s
                  </p>
                </div>
              </div>

              <div className="hr-attempt-modal__ai-summary">
                <span className="material-symbols-outlined hr-attempt-modal__ai-icon">
                  auto_awesome
                </span>
                <div>
                  <p className="hr-attempt-modal__ai-title">
                    خلاصه تحلیلی سیستم نظارت هوشمند:
                  </p>
                  <p className="hr-attempt-modal__ai-copy">
                    {attempt.aiSummary}
                  </p>
                </div>
              </div>
            </div>
          </div>

          {/* Chronological Server Event Logs */}
          <div className="hr-attempt-modal__events">
            <div className="hr-attempt-modal__events-header">
              <h3 className="hr-attempt-modal__events-title">
                گزارش زمان‌بندی رخدادهای ثبت‌شده در سرور
              </h3>
              <span className="hr-attempt-modal__events-count tabular-nums">
                {toFa(attempt.events.length)} رخداد ثبت‌شده
              </span>
            </div>
            <div className="hr-attempt-modal__table-scroll">
              <table className="hr-attempt-modal__table">
                <thead>
                  <tr className="hr-attempt-modal__table-heading-row">
                    <th>زمان</th>
                    <th>نوع رخداد</th>
                    <th className="hr-attempt-modal__table-cell--center">شدت</th>
                    <th className="hr-attempt-modal__table-cell--center">مدت</th>
                    <th>شرح فنی سرور</th>
                  </tr>
                </thead>
                <tbody className="hr-attempt-modal__table-body">
                  {attempt.events.map((ev) => (
                    <tr key={ev.id} className="hr-attempt-modal__event-row">
                      <td className="hr-attempt-modal__event-time tabular-nums">
                        {ev.time}
                      </td>
                      <td className="hr-attempt-modal__event-type">{ev.eventType}</td>
                      <td className="hr-attempt-modal__table-cell--center">
                        <span
                          className={`hr-attempt-modal__severity ${
                            ev.severity === 'خطا'
                              ? 'hr-attempt-modal__severity--error'
                              : ev.severity === 'هشدار'
                                ? 'hr-attempt-modal__severity--warning'
                                : 'hr-attempt-modal__severity--normal'
                          }`}
                        >
                          {ev.severity}
                        </span>
                      </td>
                      <td className="hr-attempt-modal__event-duration hr-attempt-modal__table-cell--center tabular-nums">
                        {ev.duration}
                      </td>
                      <td className="hr-attempt-modal__event-description">{ev.description}</td>
                    </tr>
                  ))}
                  {attempt.events.length === 0 && (
                    <tr>
                      <td colSpan={5} className="hr-attempt-modal__empty-events">
                        رخداد ثبت‌شده‌ای برای این نشست وجود ندارد.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>

          {/* HR Final Decision Panel */}
          <div className="hr-attempt-modal__decision-panel">
            <h3 className="hr-attempt-modal__decision-heading">
              تصمیم نهایی کارشناس منابع انسانی
            </h3>
            <div className="hr-attempt-modal__decision-grid">
              {DECISIONS.map((d) => (
                <label
                  key={d.id}
                  className={`hr-attempt-modal__decision-option ${
                    decision === d.id
                      ? `hr-attempt-modal__decision-option--selected ${d.bg}`
                      : 'hr-attempt-modal__decision-option--idle'
                  }`}
                >
                  <input
                    type="radio"
                    name="hr-decision"
                    checked={decision === d.id}
                    onChange={() => setDecision(d.id)}
                    className="hr-attempt-modal__radio"
                  />
                  <span className={`hr-attempt-modal__decision-text ${decision === d.id ? d.color : ''}`}>
                    {d.label}
                  </span>
                </label>
              ))}
            </div>

            <div>
              <label className="hr-attempt-modal__note-label">
                یادداشت ارزیاب منابع انسانی (اختیاری)
              </label>
              <input
                type="text"
                value={note}
                onChange={(e) => setNote(e.target.value)}
                placeholder="مثال: دعوت به مصاحبه فنی مرحله دوم با تیم محصول..."
                className="hr-attempt-modal__note-input"
              />
            </div>
          </div>
        </div>

        {/* Footer */}
        <div className="hr-attempt-modal__footer">
          <button
            type="button"
            onClick={onClose}
            className="hr-attempt-modal__cancel-button"
          >
            بستن
          </button>
          <button
            type="button"
            onClick={handleSave}
            className="hr-attempt-modal__save-button"
          >
            <span className="material-symbols-outlined hr-attempt-modal__save-icon">check</span>
            <span>ثبت تصمیم نهایی</span>
          </button>
        </div>
      </div>
    </div>
  );
};
