import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useApp } from '../../context/AppContext';
import {
  canRecordDecision,
  decisionAdministratorName,
  filterExamAttempts,
  formatDecisionTimestamp,
  getExamResult,
  downloadExamEventsExcel,
  summarizeExamAttempts,
  type ExamResultsRecord,
  type ResultsAttempt,
} from '../../services/examResults';
import { downloadTextFile, toFa } from '../../utils/persian';
import { AttemptReportModal, type AttemptReportSelection } from './AttemptReportModal';

const STATUS_OPTIONS: ResultsAttempt['status'][] = [
  'ثبت‌شده', 'اتمام زمان', 'قطع‌شده', 'شروع‌نشده', 'در حال انجام', 'لغوشده',
];
const EMPTY_ATTEMPTS: ResultsAttempt[] = [];

export const ExamDetailReportView: React.FC = () => {
  const { selectedExamReportId, setHrExamSection, showToast } = useApp();
  const examId = Number(selectedExamReportId);
  const [record, setRecord] = useState<ExamResultsRecord | null>(null);
  const [dataState, setDataState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [search, setSearch] = useState('');
  const [statusFilter, setStatusFilter] = useState<'all' | ResultsAttempt['status']>('all');
  const [decisionFilter, setDecisionFilter] = useState<'all' | ResultsAttempt['hrDecision']>('all');
  const [minScore, setMinScore] = useState('');
  const [modalAttempt, setModalAttempt] = useState<AttemptReportSelection | null>(null);
  const [isExportingEvents, setIsExportingEvents] = useState(false);

  const reload = useCallback(async (signal?: AbortSignal) => {
    try {
      const result = await getExamResult(examId, signal);
      if (!signal?.aborted) {
        setRecord(result);
        setDataState('ready');
      }
    } catch {
      if (!signal?.aborted) setDataState('error');
    }
  }, [examId]);

  useEffect(() => {
    const controller = new AbortController();
    getExamResult(examId, controller.signal).then((result) => {
      if (!controller.signal.aborted) {
        setRecord(result);
        setDataState('ready');
      }
    }).catch(() => {
      if (!controller.signal.aborted) setDataState('error');
    });
    return () => controller.abort();
  }, [examId]);

  const currentRecord = record?.exam.id === examId ? record : null;
  const visibleState = currentRecord ? dataState : dataState === 'error' ? 'error' : 'loading';
  const attempts = currentRecord?.attempts ?? EMPTY_ATTEMPTS;
  const filteredAttempts = useMemo(() => {
    return filterExamAttempts(attempts, {
      query: search, status: statusFilter, decision: decisionFilter,
      minimumScore: minScore === '' ? null : Number(minScore),
    });
  }, [attempts, search, statusFilter, decisionFilter, minScore]);

  const stats = useMemo(() => summarizeExamAttempts(attempts), [attempts]);

  const handleExportCsv = () => {
    if (!currentRecord) return;
    const headers = ['Attempt ID', 'Candidate ID', 'Candidate', 'Status', 'Duration (minutes)', 'Official score', 'Max score', 'Score (%)', 'Recording', 'Events', 'HR decision', 'HR decision administrator', 'HR decision timestamp'];
    const rows = filteredAttempts.map((item) => [item.id, item.candidateId, item.candidateName, item.status, item.netDurationMinutes ?? '', item.officialScore ?? '', item.maxScore ?? '', item.score ?? '', item.recordingStatus, item.eventsCount, item.hrDecision, decisionAdministratorName(item) ?? '', item.hrDecisionUpdatedAt ?? '']);
    downloadTextFile(`exam-${currentRecord.exam.id}-report.csv`, [headers, ...rows].map((row) => row.join(',')).join('\n'));
    showToast('فایل گزارش آزمون دانلود شد.', 'success');
  };

  const handleExportEventsExcel = async () => {
    if (!currentRecord || isExportingEvents) return;
    setIsExportingEvents(true);
    try {
      await downloadExamEventsExcel(currentRecord.exam.id);
      showToast('فایل رویدادهای آزمون دانلود شد.', 'success');
    } catch {
      showToast('دریافت فایل رویدادهای آزمون ناموفق بود.', 'error');
    } finally {
      setIsExportingEvents(false);
    }
  };

  if (visibleState === 'loading') return <div className="space-y-5"><button type="button" onClick={() => setHrExamSection('results')}>بازگشت به نتایج</button><p role="status">در حال دریافت گزارش آزمون…</p></div>;
  if (visibleState === 'error' || !currentRecord) return <div className="space-y-5"><button type="button" onClick={() => setHrExamSection('results')}>بازگشت به نتایج</button><p role="alert">گزارش آزمون دریافت نشد. شناسه آزمون، دسترسی و اتصال سرور را بررسی کنید.</p><button type="button" onClick={() => { setDataState('loading'); void reload(); }}>تلاش دوباره</button></div>;

  const scoreStats = currentRecord.statistics.state === 'available' ? currentRecord.statistics.data : null;

  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <button type="button" onClick={() => setHrExamSection('results')} className="inline-flex items-center gap-1.5 text-[12.5px] font-bold text-text-secondary hover:text-primary mb-2">
            <span className="material-symbols-outlined text-[17px]">arrow_forward</span><span>بازگشت به نتایج</span>
          </button>
          <div className="flex flex-wrap items-center gap-2.5"><h1 className="text-[20px] sm:text-[23px] font-extrabold text-text-main">{currentRecord.exam.name}</h1><span className="px-2.5 py-0.5 rounded-lg bg-white border border-border-hairline font-mono text-[12px] font-bold text-text-secondary">شناسه آزمون {toFa(currentRecord.exam.id)}</span></div>
        </div>
        <div className="flex flex-wrap items-center gap-2 self-start">
          <button type="button" onClick={handleExportEventsExcel} disabled={isExportingEvents} className="h-10 px-4 rounded-xl bg-primary hover:bg-primary-hover disabled:opacity-60 text-white text-[13px] font-bold inline-flex items-center gap-2 whitespace-nowrap shadow-sm"><span className="material-symbols-outlined text-[18px]">table_view</span><span>{isExportingEvents ? 'در حال آماده‌سازی…' : 'خروجی Excel رویدادها'}</span></button>
          <button type="button" onClick={handleExportCsv} className="h-10 px-4 rounded-xl bg-success hover:bg-success/90 text-white text-[13px] font-bold inline-flex items-center gap-2 whitespace-nowrap shadow-sm"><span className="material-symbols-outlined text-[18px]">download</span><span>دریافت خروجی CSV</span></button>
        </div>
      </div>

      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-7 gap-3">
        {[
          { label: 'کل تلاش‌ها', value: attempts.length }, { label: 'ثبت‌شده', value: stats.submitted },
          { label: 'اتمام زمان', value: stats.timeout }, { label: 'قطع‌شده', value: stats.interrupted },
          { label: 'شروع‌نشده', value: stats.notStarted }, { label: 'در حال انجام', value: stats.inProgress }, { label: 'لغوشده', value: stats.cancelled },
        ].map((item) => <div key={item.label} className="bg-surface-card rounded-xl border border-border-hairline p-3.5 text-center shadow-xs"><p className="text-[11.5px] text-text-muted font-medium mb-1">{item.label}</p><p className="text-[21px] font-extrabold tabular-nums">{toFa(item.value)}</p></div>)}
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
        <section className="bg-surface-card rounded-2xl border border-border-hairline p-5 shadow-xs">
          <h2 className="text-[14.5px] font-bold mb-3">آمار نمرات ثبت‌شده در Backend</h2>
          {scoreStats ? <div className="grid grid-cols-3 gap-3"><p>میانگین: <strong>{toFa(scoreStats.average_score)}</strong></p><p>بیشینه: <strong>{toFa(scoreStats.maximum_score)}</strong></p><p>کمینه: <strong>{toFa(scoreStats.minimum_score)}</strong></p></div> : <p role="status">برای این آزمون نمره نهایی ثبت‌شده‌ای برای آمار وجود ندارد.</p>}
          {scoreStats && <p className="mt-2 text-sm text-text-muted">تعداد نمره‌های نهایی: {toFa(scoreStats.eligible_finalized_score_count)} • اعداد در مقیاس نمره رسمی آزمون هستند.</p>}
        </section>
        <section className="bg-surface-card rounded-2xl border border-border-hairline p-5 shadow-xs">
          <h2 className="text-[14.5px] font-bold mb-3">شمارنده‌های رخداد و ضبط</h2>
          <div className="grid grid-cols-2 gap-3"><p>تغییر تب: {toFa(stats.tabHidden)}</p><p>تلاش کپی: {toFa(stats.copies)}</p><p>ضبط ناقص: {toFa(stats.incompleteRecordings)}</p><p>رخداد بی‌عملی: {toFa(stats.idleEvents)}</p></div>
          <p className="mt-2 text-sm text-text-muted">این مقادیر از شمارنده‌های تلاش‌ها جمع شده‌اند؛ مدت بی‌عملی و شاخص‌های AI در API این گزارش موجود نیستند.</p>
        </section>
      </div>

      <section className="bg-surface-card rounded-2xl border border-border-hairline shadow-sm overflow-hidden">
        <div className="p-4 sm:p-5 border-b border-border-hairline grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
          <input type="text" value={search} onChange={(event) => setSearch(event.target.value)} placeholder="نام یا شناسه داوطلب/تلاش" className="w-full h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px]" />
          <select value={statusFilter} onChange={(event) => setStatusFilter(event.target.value as 'all' | ResultsAttempt['status'])} className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px]"><option value="all">همه وضعیت‌ها</option>{STATUS_OPTIONS.map((status) => <option key={status} value={status}>{status}</option>)}</select>
          <select value={decisionFilter} onChange={(event) => setDecisionFilter(event.target.value as 'all' | ResultsAttempt['hrDecision'])} className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px]"><option value="all">همه تصمیم‌ها</option><option value="پذیرفته‌شده">پذیرفته‌شده</option><option value="نیازمند بررسی">نیازمند بررسی</option><option value="ردشده">ردشده</option><option value="نامشخص">نامشخص</option></select>
          <input type="number" min={0} max={100} value={minScore} onChange={(event) => setMinScore(event.target.value)} placeholder="حداقل نمره (درصد)" className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px]" />
        </div>
        {attempts.length === 0 ? <p className="p-8 text-center" role="status">برای این آزمون تلاشی ثبت نشده است.</p> : filteredAttempts.length === 0 ? <p className="p-8 text-center" role="status">تلاشی با فیلترهای انتخاب‌شده پیدا نشد.</p> : (
          <div className="overflow-x-auto"><table className="w-full text-right border-collapse text-[12.5px]"><thead><tr className="bg-surface/75 border-b border-border-hairline text-text-secondary">{['داوطلب / شناسه', 'وضعیت', 'مدت خالص', 'نمره رسمی', 'ضبط', 'رخداد', 'تصمیم HR', 'عملیات'].map((title) => <th key={title} className="py-3.5 px-4">{title}</th>)}</tr></thead><tbody className="divide-y divide-border-hairline">
            {filteredAttempts.map((item) => <tr key={item.id} className="hover:bg-surface/60"><td className="py-3.5 px-5"><p className="font-bold">{item.candidateName}</p><p className="text-[11px] text-text-muted">شناسه داوطلب {toFa(item.candidateId)} • تلاش {toFa(item.backendAttemptId)}</p></td><td className="py-3.5 px-4 text-center">{item.status}{!canRecordDecision(item.status) && <span className="block text-[11px] text-text-muted">بدون امکان تصمیم</span>}</td><td className="py-3.5 px-4 text-center">{item.netDurationMinutes === null ? '—' : `${toFa(item.netDurationMinutes)} دقیقه`}</td><td className="py-3.5 px-4 text-center">{item.officialScore === null ? 'ثبت نشده' : item.maxScore === null ? toFa(item.officialScore) : `${toFa(item.officialScore)} از ${toFa(item.maxScore)}`}</td><td className="py-3.5 px-4 text-center">{item.recordingStatus}</td><td className="py-3.5 px-4 text-center">{toFa(item.eventsCount)}</td><td className="py-3.5 px-4 text-center">{item.hrDecision}{item.hrDecision !== 'نامشخص' && <span className="block text-[11px] text-text-muted">{decisionAdministratorName(item) ?? 'ثبت‌کننده نامشخص'} • {formatDecisionTimestamp(item.hrDecisionUpdatedAt)}</span>}</td><td className="py-3.5 px-4 text-center"><button type="button" onClick={() => setModalAttempt({ examId: item.backendExamId, attemptId: item.backendAttemptId, examTitle: currentRecord.exam.name })} className="h-8 px-3 rounded-lg bg-primary-light text-primary hover:bg-primary hover:text-white text-[12px] font-bold">پرونده نظارتی</button></td></tr>)}
          </tbody></table></div>
        )}
      </section>

      <AttemptReportModal attempt={modalAttempt} onClose={() => setModalAttempt(null)} onDecisionSaved={() => { void reload(); }} />
    </div>
  );
};
