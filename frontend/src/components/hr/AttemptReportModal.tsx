import React, { useEffect, useRef, useState } from 'react';
import {
  canRecordDecision,
  decisionAdministratorName,
  decisionIneligibilityReason,
  downloadAttemptEventsExcel,
  formatDecisionTimestamp,
  getAttemptDetails,
  getAttemptRecordingMedia,
  recordAttemptDecision,
  type AttemptDetailsViewModel,
  type RecordableDecision,
} from '../../services/examResults';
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
const SAVED_LABELS: Record<RecordableDecision, AttemptDetailsViewModel['hrDecision']> = {
  Accepted: 'پذیرفته‌شده', Rejected: 'ردشده', 'Needs Review': 'نیازمند بررسی',
};

function displayTime(value: string | null): string {
  return formatDecisionTimestamp(value);
}

function recordingAvailabilityMessage(value: string | undefined): string {
  if (!value) return 'ضبطی برای این منبع ثبت نشده است.';
  const [status, availability] = value.split(':');
  if (availability === 'absent') return 'ضبطی برای این منبع ثبت نشده است.';
  if (availability === 'incomplete') return 'فایل ضبط ناقص است و قابل پخش نیست.';
  if (availability === 'unavailable') return 'فایل ضبط در دسترس نیست.';
  if (status !== 'Completed') return 'ضبط این منبع هنوز نهایی نشده است.';
  return 'فایل نهایی برای پخش بارگذاری نشد.';
}

function decisionErrorMessage(error: unknown): string {
  const status = typeof error === 'object' && error !== null && 'status' in error ? Number(error.status) : 0;
  if (status === 401) return 'نشست شما معتبر نیست؛ دوباره وارد شوید.';
  if (status === 403) return 'برای ثبت تصمیم مجوز ندارید.';
  if (status === 404) return 'تلاش موردنظر پیدا نشد.';
  if (status === 409) return 'وضعیت این تلاش اجازه ثبت تصمیم نمی‌دهد.';
  if (status === 422) return 'تصمیم یا شناسه تلاش معتبر نیست.';
  if (status === 0) return 'ارتباط با سرور برقرار نشد. اتصال شبکه را بررسی و دوباره تلاش کنید.';
  return 'ثبت تصمیم انجام نشد. اتصال سرور را بررسی و دوباره تلاش کنید.';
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
  const [decisionSuccess, setDecisionSuccess] = useState<{ key: string; message: string } | null>(null);
  const [eventExportState, setEventExportState] = useState<{
    key: string;
    status: 'loading' | 'success' | 'error';
  } | null>(null);
  const [pendingDecision, setPendingDecision] = useState<{ key: string; decision: RecordableDecision } | null>(null);
  const [recordingView, setRecordingView] = useState<{ key: string; loading: boolean; message: string | null; statuses: Record<string, string>; urls: Partial<Record<'webcam' | 'screen', string>> }>({ key: '', loading: false, message: null, statuses: {}, urls: {} });
  const savingRef = useRef(false);

  useEffect(() => {
    if (selectedExamId === undefined || selectedAttemptId === undefined) return;
    const controller = new AbortController();
    getAttemptDetails(selectedExamId, selectedAttemptId, controller.signal).then((value) => {
      if (!controller.signal.aborted) {
        setResult({ key: requestKey, detail: value, state: 'ready' });
        // A pending confirmation, error or success message belongs to the attempt
        // it was raised for; opening another attempt starts clean.
        setPendingDecision((current) => current?.key === requestKey ? current : null);
        setDecisionError((current) => current?.key === requestKey ? current : null);
        setDecisionSuccess((current) => current?.key === requestKey ? current : null);
      }
    }).catch(() => {
      if (!controller.signal.aborted) setResult({ key: requestKey, detail: null, state: 'error' });
    });
    return () => controller.abort();
  }, [selectedExamId, selectedAttemptId, requestKey]);

  useEffect(() => {
    if (selectedExamId === undefined || selectedAttemptId === undefined || result.key !== requestKey || result.state !== 'ready') return;
    const controller = new AbortController();
    const objectUrls: string[] = [];
    void getAttemptRecordingMedia(selectedExamId, selectedAttemptId, controller.signal).then(({ recordings, media }) => {
      if (controller.signal.aborted) return;
      const urls: Partial<Record<'webcam' | 'screen', string>> = {};
      for (const source of ['webcam', 'screen'] as const) {
        const blob = media[source];
        if (blob) {
          const url = URL.createObjectURL(blob);
          urls[source] = url;
          objectUrls.push(url);
        }
      }
      setRecordingView({
        key: requestKey,
        loading: false,
        message: null,
        statuses: Object.fromEntries(recordings.map((item) => [item.source, `${item.status ?? 'Absent'}:${item.availability}`])),
        urls,
      });
    }).catch(() => {
      if (!controller.signal.aborted) setRecordingView({ key: requestKey, loading: false, message: 'وضعیت یا فایل ویدئو قابل دریافت نیست.', statuses: {}, urls: {} });
    });
    return () => {
      controller.abort();
      objectUrls.forEach((url) => URL.revokeObjectURL(url));
    };
  }, [requestKey, result.key, result.state, selectedAttemptId, selectedExamId]);

  if (!attempt) return null;
  const currentDetail = selection && result.key === requestKey ? result.detail : null;
  const viewState = !selection ? 'error' : result.key === requestKey ? result.state : 'loading';
  const isSavingDecision = savingDecisionKey !== '';
  const isEligible = currentDetail ? canRecordDecision(currentDetail.status) : false;
  const hasPersistedDecision = currentDetail !== null && currentDetail.hrDecision !== 'نامشخص';
  const persistedDecisionValue = currentDetail ? DECISION_VALUES[currentDetail.hrDecision] : null;
  const persistedAdministrator = currentDetail ? decisionAdministratorName(currentDetail) : null;
  const pending = pendingDecision?.key === requestKey ? pendingDecision.decision : null;

  /** First click on a decision option: ask for confirmation before sending anything. */
  const requestDecision = (decision: RecordableDecision) => {
    if (!selection || !currentDetail || savingRef.current) return;
    if (!canRecordDecision(currentDetail.status)) return;
    setDecisionError(null);
    setDecisionSuccess(null);
    setPendingDecision({ key: requestKey, decision });
  };

  const handleExportAttemptEvents = async () => {
    if (!selection || !currentDetail) return;
    const key = requestKey;
    setEventExportState({ key, status: 'loading' });
    try {
      await downloadAttemptEventsExcel(selection.examId, selection.attemptId);
      setEventExportState({ key, status: 'success' });
    } catch {
      setEventExportState({ key, status: 'error' });
    }
  };

  const cancelPendingDecision = () => {
    if (savingRef.current) return;
    setPendingDecision(null);
  };

  const submitDecision = async (decision: RecordableDecision) => {
    if (!selection || !currentDetail || savingRef.current) return;
    if (!canRecordDecision(currentDetail.status)) return;
    savingRef.current = true;
    setSavingDecisionKey(requestKey);
    setDecisionError(null);
    setDecisionSuccess(null);
    try {
      const saved = await recordAttemptDecision(selection.attemptId, decision);
      if (saved.attempt_id !== selection.attemptId) throw new Error('Invalid decision target');
      setPendingDecision(null);
      setResult((previous) => previous.key === requestKey && previous.detail ? {
        ...previous,
        detail: {
          ...previous.detail,
          hrDecision: SAVED_LABELS[saved.hr_decision],
          // The POST response carries the administrator id only. Keep the known
          // name when the same administrator saved again; otherwise the follow-up
          // details read fills it in.
          hrDecidedBy: previous.detail.hrDecidedById === saved.hr_decided_by_id ? previous.detail.hrDecidedBy : null,
          hrDecidedById: saved.hr_decided_by_id,
          hrDecisionUpdatedAt: saved.hr_decision_updated_at,
        },
      } : previous);
      setDecisionSuccess({ key: requestKey, message: `تصمیم «${SAVED_LABELS[saved.hr_decision]}» ثبت شد.` });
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
      // Keep the previously displayed persisted decision; only report the failure.
      setPendingDecision(null);
      setDecisionError({ key: requestKey, message: decisionErrorMessage(error) });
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

              <section className="hr-attempt-modal__decision-panel">
                <h3 className="hr-attempt-modal__decision-heading">تصمیم کارشناس منابع انسانی</h3>

                <div className="hr-attempt-modal__decision--neutral">
                  {hasPersistedDecision ? (
                    <p className="hr-attempt-modal__decision-text">
                      آخرین تصمیم ثبت‌شده: <strong>{DECISION_LABELS[currentDetail.hrDecision]}</strong>
                      {' • '}ثبت‌کننده: {persistedAdministrator ?? 'اطلاعات ثبت‌کننده موجود نیست'}
                      {' • '}زمان ثبت: {displayTime(currentDetail.hrDecisionUpdatedAt)}
                    </p>
                  ) : (
                    <p className="hr-attempt-modal__decision-text hr-attempt-modal__decision-text--neutral">
                      هنوز تصمیمی برای این تلاش ثبت نشده است.
                    </p>
                  )}
                </div>

                {isEligible ? (
                  pending ? (
                    <div className="hr-attempt-modal__decision--warning" role="alertdialog" aria-labelledby="hr-decision-confirm-copy">
                      <p id="hr-decision-confirm-copy" className="hr-attempt-modal__decision-text">
                        {persistedDecisionValue
                          ? `تصمیم «${DECISION_LABELS[SAVED_LABELS[pending]]}» جایگزین تصمیم فعلی «${DECISION_LABELS[currentDetail.hrDecision]}» می‌شود. ادامه می‌دهید؟`
                          : `تصمیم «${DECISION_LABELS[SAVED_LABELS[pending]]}» برای این تلاش ثبت می‌شود. ادامه می‌دهید؟`}
                      </p>
                      <div className="hr-attempt-modal__decision-grid">
                        <button
                          type="button"
                          disabled={isSavingDecision}
                          onClick={() => { void submitDecision(pending); }}
                          className="hr-attempt-modal__save-button"
                        >
                          {isSavingDecision ? 'در حال ثبت تصمیم…' : 'تأیید و ثبت تصمیم'}
                        </button>
                        <button
                          type="button"
                          disabled={isSavingDecision}
                          onClick={cancelPendingDecision}
                          className="hr-attempt-modal__cancel-button"
                        >
                          انصراف
                        </button>
                      </div>
                    </div>
                  ) : (
                    <>
                      <div className="hr-attempt-modal__decision-grid">
                        {DECISION_OPTIONS.map((option) => {
                          const selected = persistedDecisionValue === option.value;
                          return <button key={option.value} type="button" disabled={isSavingDecision || selected}
                            aria-pressed={selected} onClick={() => requestDecision(option.value)}
                            className={`hr-attempt-modal__decision-option ${selected ? 'hr-attempt-modal__decision-option--selected' : 'hr-attempt-modal__decision-option--idle'}`}>
                            {option.label}
                          </button>;
                        })}
                      </div>
                      <p className="hr-attempt-modal__decision-text hr-attempt-modal__decision-text--neutral">
                        با انتخاب هر گزینه، پیش از ارسال درخواست از شما تأیید گرفته می‌شود. تصمیم جدید جایگزین تصمیم قبلی می‌شود و تاریخچه‌ای نگه داشته نمی‌شود.
                      </p>
                    </>
                  )
                ) : (
                  <p className="hr-attempt-modal__decision-text hr-attempt-modal__decision-text--warning" role="note">
                    {decisionIneligibilityReason(currentDetail.status)}
                  </p>
                )}

                {decisionSuccess?.key === requestKey && <p role="status" className="hr-attempt-modal__decision-text--success">{decisionSuccess.message}</p>}
                {decisionError?.key === requestKey && <p role="alert" className="hr-attempt-modal__decision-text--error">{decisionError.message}</p>}
              </section>

              <section className="hr-attempt-modal__events">
                <div className="hr-attempt-modal__events-header">
                  <h3 className="hr-attempt-modal__events-title">
                    رخدادها ({toFa(currentDetail.eventCounts.total_event_count)})
                  </h3>
                  <button
                    type="button"
                    onClick={() => void handleExportAttemptEvents()}
                    disabled={eventExportState?.key === requestKey && eventExportState.status === 'loading'}
                    className="hr-attempt-modal__print-button"
                  >
                    <span className="material-symbols-outlined hr-attempt-modal__print-icon" aria-hidden="true">table_view</span>
                    {eventExportState?.key === requestKey && eventExportState.status === 'loading'
                      ? 'در حال آماده‌سازی…'
                      : 'خروجی Excel'}
                  </button>
                </div>
                {eventExportState?.key === requestKey && eventExportState.status === 'success' && (
                  <p className="px-4 pt-2 text-xs text-success" role="status">فایل رویدادهای این تلاش دانلود شد.</p>
                )}
                {eventExportState?.key === requestKey && eventExportState.status === 'error' && (
                  <p className="px-4 pt-2 text-xs text-error" role="alert">دریافت فایل رویدادهای این تلاش ناموفق بود.</p>
                )}
                <ul className="flex flex-wrap gap-x-5 gap-y-2 py-2 text-sm text-slate-700" aria-label="خلاصه شمارش رخدادها">
                  <li>خروج از تب: {toFa(currentDetail.eventCounts.tab_hidden_count)}</li>
                  <li>بازگشت به تب: {toFa(currentDetail.eventCounts.tab_visible_count)}</li>
                  <li>تلاش کپی: {toFa(currentDetail.eventCounts.copy_attempt_count)}</li>
                  <li>تلاش جای‌گذاری: {toFa(currentDetail.eventCounts.paste_attempt_count)}</li>
                  <li>بازه بی‌فعالیتی: {toFa(currentDetail.eventCounts.idle_count)}</li>
                </ul>
                {currentDetail.events.length === 0 ? <p>رخدادی برای این تلاش ثبت نشده است.</p> : (
                  <div className="hr-attempt-modal__table-scroll"><table className="hr-attempt-modal__table">
                    <thead><tr><th>زمان</th><th>نوع رخداد</th><th>مدت (ثانیه)</th></tr></thead>
                    <tbody>{currentDetail.events.map((event) => <tr key={event.event_id}>
                      <td>{displayTime(event.occurred_at)}</td><td>{event.event_type}</td><td>{event.duration_seconds === null ? '—' : toFa(event.duration_seconds)}</td>
                    </tr>)}</tbody>
                  </table></div>
                )}
              </section>

              <section className="hr-attempt-modal__events" aria-label="ویدئوهای ضبط‌شده">
                <h3>ویدئوهای ضبط‌شده</h3>
                {recordingView.key !== requestKey || recordingView.loading ? <p role="status">در حال دریافت ویدئوها…</p> : null}
                {recordingView.message && <p role="status">{recordingView.message}</p>}
                {(['webcam', 'screen'] as const).map((source) => {
                  const url = recordingView.key === requestKey ? recordingView.urls[source] : undefined;
                  const status = recordingView.key === requestKey ? recordingView.statuses[source] : undefined;
                  return <div key={source} className="space-y-2 py-3">
                    <h4>{source === 'webcam' ? 'فیلم وب‌کم داوطلب' : 'فیلم Screen Share داوطلب'}</h4>
                    {url ? <video key={`${requestKey}:${source}`} src={url} controls playsInline preload="metadata" className="w-full max-h-[360px] rounded-lg bg-black" /> : <p>{recordingAvailabilityMessage(status)}</p>}
                  </div>;
                })}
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
