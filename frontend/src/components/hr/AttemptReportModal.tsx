import React, { useEffect, useState } from 'react';
import { getAttemptDetails, recordAttemptDecision, type AttemptDetailsViewModel, type RecordableDecision } from '../../services/examResults';
import { toFa } from '../../utils/persian';
import type { ExamAttempt } from '../../types';

export interface AttemptReportSelection {
  examId: number;
  attemptId: number;
  examTitle: string;
}

interface AttemptReportModalProps {
  attempt: AttemptReportSelection | ExamAttempt | null;
  examTitle?: string;
  onClose: () => void;
  onDecisionSaved?: () => void;
}

const DECISION_LABELS: Record<AttemptDetailsViewModel['hrDecision'], string> = {
  'پذیرفته‌شده': 'پذیرفته‌شده', 'ردشده': 'ردشده', 'نیازمند بررسی': 'نیازمند بررسی', 'نامشخص': 'ثبت نشده',
};
const DECISION_VALUES: Record<AttemptDetailsViewModel['hrDecision'], RecordableDecision | null> = {
  'پذیرفته‌شده': 'Accepted', 'ردشده': 'Rejected', 'نیازمند بررسی': 'Needs Review', 'نامشخص': null,
};
const DECISION_OPTIONS: { value: RecordableDecision; label: string }[] = [
  { value: 'Accepted', label: 'پذیرفته‌شده' },
  { value: 'Needs Review', label: 'نیازمند بررسی' },
  { value: 'Rejected', label: 'ردشده' },
];

function displayTime(value: string | null): string {
  return value ? new Date(value).toLocaleString('fa-IR') : '—';
}

export const AttemptReportModal: React.FC<AttemptReportModalProps> = ({ attempt, examTitle, onClose, onDecisionSaved }) => {
  const selection: AttemptReportSelection | null = attempt
    ? ('attemptId' in attempt ? attempt : Number.isSafeInteger(Number(attempt.examId)) && Number(attempt.examId) > 0 && Number.isSafeInteger(Number(attempt.id)) && Number(attempt.id) > 0
      ? { examId: Number(attempt.examId), attemptId: Number(attempt.id), examTitle: examTitle ?? 'آزمون' }
      : null)
    : null;
  const requestKey = selection ? `${selection.examId}:${selection.attemptId}` : 'invalid';
  const selectedExamId = selection?.examId;
  const selectedAttemptId = selection?.attemptId;
  const [result, setResult] = useState<{ key: string; detail: AttemptDetailsViewModel | null; state: 'loading' | 'ready' | 'error' }>({ key: '', detail: null, state: 'loading' });
  const [savingDecisionKey, setSavingDecisionKey] = useState('');
  const [decisionError, setDecisionError] = useState<{ key: string; message: string } | null>(null);
  const savingRef = React.useRef(false);

  useEffect(() => {
    if (selectedExamId === undefined || selectedAttemptId === undefined) return;
    const controller = new AbortController();
    getAttemptDetails(selectedExamId, selectedAttemptId, controller.signal).then((value) => {
      if (!controller.signal.aborted) {
        setResult({ key: requestKey, detail: value, state: 'ready' });
      }
    }).catch(() => {
      if (!controller.signal.aborted) setResult({ key: requestKey, detail: null, state: 'error' });
    });
    return () => controller.abort();
  }, [selectedExamId, selectedAttemptId, requestKey]);

  if (!attempt) return null;
  const currentDetail = selection && result.key === requestKey ? result.detail : null;
  const viewState = !selection ? 'error' : result.key === requestKey ? result.state : 'loading';
  const isSavingDecision = savingDecisionKey !== '';

  const handleDecision = async (decision: RecordableDecision) => {
    if (!selection || !currentDetail || savingRef.current) return;
    savingRef.current = true;
    setSavingDecisionKey(requestKey);
    setDecisionError(null);
    try {
      const saved = await recordAttemptDecision(selection.attemptId, decision);
      if (saved.attempt_id !== selection.attemptId) throw new Error('Invalid decision target');
      const labels: Record<RecordableDecision, AttemptDetailsViewModel['hrDecision']> = {
        Accepted: 'پذیرفته‌شده', Rejected: 'ردشده', 'Needs Review': 'نیازمند بررسی',
      };
      setResult((previous) => previous.key === requestKey && previous.detail ? {
        ...previous,
        detail: { ...previous.detail, hrDecision: labels[saved.hr_decision], hrDecidedBy: null, hrDecidedById: saved.hr_decided_by_id, hrDecisionUpdatedAt: saved.hr_decision_updated_at },
      } : previous);
      onDecisionSaved?.();
      try {
        const fresh = await getAttemptDetails(selection.examId, selection.attemptId);
        if (fresh.attemptId === selection.attemptId && fresh.examId === selection.examId) {
          setResult((previous) => previous.key === requestKey ? { ...previous, detail: fresh, state: 'ready' } : previous);
        }
      } catch {
        // The decision POST response is authoritative if the follow-up read fails.
      }
    } catch (error) {
      const status = typeof error === 'object' && error !== null && 'status' in error ? Number(error.status) : 0;
      const message = status === 401 ? 'نشست شما معتبر نیست؛ دوباره وارد شوید.'
        : status === 403 ? 'برای ثبت تصمیم مجوز ندارید.'
          : status === 404 ? 'تلاش موردنظر پیدا نشد.'
            : status === 409 ? 'وضعیت این تلاش اجازه ثبت تصمیم نمی‌دهد.'
              : status === 422 ? 'تصمیم یا شناسه تلاش معتبر نیست.'
                : 'ثبت تصمیم انجام نشد. اتصال سرور را بررسی و دوباره تلاش کنید.';
      setDecisionError({ key: requestKey, message });
    } finally {
      savingRef.current = false;
      setSavingDecisionKey((current) => current === requestKey ? '' : current);
    }
  };

  return (
    <div className="hr-attempt-modal-overlay" onClick={onClose} role="presentation">
      <section className="hr-attempt-modal" role="dialog" aria-modal="true" aria-labelledby="attempt-report-title" onClick={(event) => event.stopPropagation()}>
        <header className="hr-attempt-modal__header">
          <div className="hr-attempt-modal__identity-copy">
            <h2 className="hr-attempt-modal__title" id="attempt-report-title">گزارش جزئی تلاش</h2>
            <p className="hr-attempt-modal__meta">{selection ? `${selection.examTitle} • آزمون #${toFa(selection.examId)} • تلاش #${toFa(selection.attemptId)}` : 'شناسه عددی واقعی آزمون و تلاش در دسترس نیست'}</p>
          </div>
          <button type="button" onClick={onClose} className="hr-attempt-modal__close-button" aria-label="بستن گزارش">
            <span className="material-symbols-outlined">close</span>
          </button>
        </header>

        <div className="hr-attempt-modal__body" aria-live="polite">
          {viewState === 'loading' && <p role="status">در حال دریافت جزئیات تلاش…</p>}
          {viewState === 'error' && <p role="alert">{selection ? 'دریافت جزئیات این تلاش انجام نشد. دسترسی و اتصال سرور را بررسی کنید.' : 'برای دریافت جزئیات واقعی، ابتدا آزمون و تلاش را از فهرست زنده Backend انتخاب کنید.'}</p>}
          {viewState === 'ready' && currentDetail && (
            <>
              <h3>{currentDetail.candidateName}</h3>
              <p>شناسه داوطلب: {toFa(currentDetail.candidateId)} • وضعیت: {currentDetail.status}</p>
              <div className="hr-attempt-modal__summary-grid">
                <div className="hr-attempt-modal__summary-card"><p className="hr-attempt-modal__summary-label">نمره رسمی</p><p className="hr-attempt-modal__summary-value">{currentDetail.officialScore === null ? 'ثبت نشده' : toFa(currentDetail.officialScore)}</p></div>
                <div className="hr-attempt-modal__summary-card"><p className="hr-attempt-modal__summary-label">حداکثر نمره</p><p className="hr-attempt-modal__summary-value">{currentDetail.maxScore === null ? '—' : toFa(currentDetail.maxScore)}</p></div>
                <div className="hr-attempt-modal__summary-card"><p className="hr-attempt-modal__summary-label">مدت خالص</p><p className="hr-attempt-modal__summary-value">{currentDetail.netDurationSeconds === null ? '—' : `${toFa(currentDetail.netDurationSeconds)} ثانیه`}</p></div>
                <div className="hr-attempt-modal__summary-card"><p className="hr-attempt-modal__summary-label">تصمیم HR</p><p className="hr-attempt-modal__summary-value">{DECISION_LABELS[currentDetail.hrDecision]}</p></div>
              </div>
              <p>شروع: {displayTime(currentDetail.startedAt)} • پایان: {displayTime(currentDetail.completedAt)}</p>
              {currentDetail.hrDecision !== 'نامشخص' && <p>ثبت‌کننده: {currentDetail.hrDecidedBy ? `${currentDetail.hrDecidedBy.firstName} ${currentDetail.hrDecidedBy.lastName}` : currentDetail.hrDecidedById ? `شناسه ${toFa(currentDetail.hrDecidedById)}` : 'اطلاعات ثبت‌کننده موجود نیست'} • زمان ثبت: {displayTime(currentDetail.hrDecisionUpdatedAt)}</p>}

              <section className="hr-attempt-modal__decision-panel">
                <h3 className="hr-attempt-modal__decision-heading">تصمیم کارشناس منابع انسانی</h3>
                <div className="hr-attempt-modal__decision-grid">
                  {DECISION_OPTIONS.map((option) => {
                    const selected = DECISION_VALUES[currentDetail.hrDecision] === option.value;
                    return <button key={option.value} type="button" disabled={isSavingDecision || selected}
                      aria-pressed={selected} onClick={() => void handleDecision(option.value)}
                      className={`hr-attempt-modal__decision-option ${selected ? 'hr-attempt-modal__decision-option--selected' : 'hr-attempt-modal__decision-option--idle'}`}>
                      {option.label}
                    </button>;
                  })}
                </div>
                {isSavingDecision && <p role="status">در حال ثبت تصمیم…</p>}
                {decisionError?.key === requestKey && <p role="alert">{decisionError.message}</p>}
              </section>

              <section className="hr-attempt-modal__events">
                <h3>رخدادها ({toFa(currentDetail.eventCounts.total_event_count)})</h3>
                {currentDetail.events.length === 0 ? <p>رخدادی برای این تلاش ثبت نشده است.</p> : (
                  <div className="hr-attempt-modal__table-scroll"><table className="hr-attempt-modal__table">
                    <thead><tr><th>زمان</th><th>نوع رخداد</th><th>مدت (ثانیه)</th></tr></thead>
                    <tbody>{currentDetail.events.map((event) => <tr key={event.event_id}>
                      <td>{displayTime(event.occurred_at)}</td><td>{event.event_type}</td><td>{event.duration_seconds === null ? '—' : toFa(event.duration_seconds)}</td>
                    </tr>)}</tbody>
                  </table></div>
                )}
              </section>

              <section className="hr-attempt-modal__events">
                <h3>ضبط آزمون: {currentDetail.recordingCompleteness}</h3>
                {currentDetail.recordings.length === 0 ? <p>اطلاعات ضبطی برای این تلاش ثبت نشده است.</p> : (
                  <ul>{currentDetail.recordings.map((recording) => <li key={recording.recording_id}>
                    {recording.source} • {recording.status} • {recording.media_type ?? 'نوع رسانه نامشخص'}
                    {recording.file_size_bytes === null ? '' : ` • ${toFa(recording.file_size_bytes)} بایت`}
                  </li>)}</ul>
                )}
              </section>
            </>
          )}
        </div>
      </section>
    </div>
  );
};
