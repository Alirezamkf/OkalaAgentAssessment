import React, { useMemo, useState } from 'react';
import { useApp } from '../../context/AppContext';
import type { AttemptStatus, ExamAttempt, HrDecision } from '../../types';
import { downloadTextFile, toFa } from '../../utils/persian';
import { AttemptReportModal } from './AttemptReportModal';

export const ExamDetailReportView: React.FC = () => {
  const {
    examReports,
    attempts,
    selectedExamReportId,
    setHrExamSection,
    showToast,
  } = useApp();

  const report = useMemo(
    () => examReports.find((r) => r.id === selectedExamReportId) ?? examReports[0],
    [examReports, selectedExamReportId],
  );

  const examAttempts = useMemo(
    () => attempts.filter((a) => a.examId === report.id),
    [attempts, report.id],
  );

  const [search, setSearch] = useState('');
  const [statusFilter, setStatusFilter] = useState<'all' | AttemptStatus>('all');
  const [decisionFilter, setDecisionFilter] = useState<'all' | HrDecision>('all');
  const [minScore, setMinScore] = useState<string>('');
  const [modalAttempt, setModalAttempt] = useState<ExamAttempt | null>(null);

  const filteredAttempts = useMemo(() => {
    const q = search.trim().toLowerCase();
    const minVal = minScore !== '' ? Number(minScore) : null;
    return examAttempts.filter((a) => {
      if (statusFilter !== 'all' && a.status !== statusFilter) return false;
      if (decisionFilter !== 'all' && a.hrDecision !== decisionFilter) return false;
      if (minVal !== null && (a.score === null || a.score < minVal)) return false;
      if (!q) return true;
      return (
        a.candidateName.toLowerCase().includes(q) ||
        a.id.toLowerCase().includes(q) ||
        a.code.includes(q)
      );
    });
  }, [examAttempts, search, statusFilter, decisionFilter, minScore]);

  const stats = useMemo(() => {
    const scored = examAttempts.filter((a) => a.score !== null).map((a) => a.score as number);
    const maxScore = scored.length ? Math.max(...scored) : 0;
    const minScoreVal = scored.length ? Math.min(...scored) : 0;
    const avgScoreVal = scored.length
      ? Number((scored.reduce((s, v) => s + v, 0) / scored.length).toFixed(1))
      : report.avgScore;
    const tabExits = examAttempts.reduce((s, a) => s + a.tabExitCount, 0);
    const copies = examAttempts.reduce((s, a) => s + a.copyCount, 0);
    const incompleteRecs = examAttempts.filter((a) => a.recordingStatus === 'ناقص').length;
    const avgIdle = examAttempts.length
      ? Math.round(examAttempts.reduce((s, a) => s + a.idleSeconds, 0) / examAttempts.length)
      : 0;

    return {
      total: Math.max(report.totalAttempts, examAttempts.length),
      submitted: examAttempts.filter((a) => a.status === 'ثبت‌شده').length,
      timeout: examAttempts.filter((a) => a.status === 'اتمام زمان').length,
      disconnected: examAttempts.filter((a) => a.status === 'قطع‌شده').length,
      notStarted: examAttempts.filter((a) => a.status === 'شروع‌نشده').length,
      canceled: examAttempts.filter((a) => a.status === 'لغوشده').length,
      maxScore,
      minScoreVal,
      avgScoreVal,
      tabExits,
      copies,
      incompleteRecs,
      avgIdle,
    };
  }, [examAttempts, report]);

  const handleExportCsv = () => {
    const headers = ['شناسه', 'داوطلب', 'وضعیت', 'شروع', 'پایان', 'نمره', 'ضبط', 'تعداد رخداد', 'تصمیم HR'];
    const rows = filteredAttempts.map((a) => [
      a.id,
      a.candidateName,
      a.status,
      a.startTime,
      a.endTime,
      a.score ?? '-',
      a.recordingStatus,
      a.eventsCount,
      a.hrDecision,
    ]);
    const csv = [headers, ...rows].map((r) => r.join(',')).join('\n');
    downloadTextFile(`${report.templateCode}-report.csv`, csv);
    showToast('فایل خروجی اکسل (CSV) با کدگذاری UTF-8 دانلود شد.', 'success');
  };

  const donutDash = 251.2;
  const donutOffset = donutDash - (donutDash * Math.min(100, stats.avgScoreVal)) / 100;

  return (
    <div className="space-y-6">
      {/* Top Breadcrumb + Export */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <button
            type="button"
            onClick={() => setHrExamSection('results')}
            className="inline-flex items-center gap-1.5 text-[12.5px] font-bold text-text-secondary hover:text-primary mb-2"
          >
            <span className="material-symbols-outlined text-[17px]">arrow_forward</span>
            <span>بازگشت به نمای کلی نتایج</span>
          </button>
          <div className="flex flex-wrap items-center gap-2.5">
            <h1 className="text-[20px] sm:text-[23px] font-extrabold text-text-main">
              {report.title}
            </h1>
            <span className="px-2.5 py-0.5 rounded-lg bg-white border border-border-hairline font-mono text-[12px] font-bold text-text-secondary">
              {report.templateCode}
            </span>
          </div>
        </div>

        <button
          type="button"
          onClick={handleExportCsv}
          className="h-10 px-4 rounded-xl bg-success hover:bg-success/90 text-white text-[13px] font-bold inline-flex items-center gap-2 self-start whitespace-nowrap shadow-sm"
        >
          <span className="material-symbols-outlined text-[18px]">download</span>
          <span>دریافت خروجی اکسل (CSV)</span>
        </button>
      </div>

      {/* 6 Attempt Status Cards */}
      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3">
        {[
          { label: 'کل شرکت‌کنندگان', val: stats.total, tone: 'text-text-main' },
          { label: 'ثبت‌شده', val: stats.submitted, tone: 'text-success' },
          { label: 'اتمام زمان', val: stats.timeout, tone: 'text-warning' },
          { label: 'قطع‌شده', val: stats.disconnected, tone: 'text-error' },
          { label: 'شروع‌نشده', val: stats.notStarted, tone: 'text-text-secondary' },
          { label: 'لغوشده', val: stats.canceled, tone: 'text-text-muted' },
        ].map((card) => (
          <div
            key={card.label}
            className="bg-surface-card rounded-xl border border-border-hairline p-3.5 text-center shadow-xs"
          >
            <p className="text-[11.5px] text-text-muted font-medium mb-1">{card.label}</p>
            <p className={`text-[21px] font-extrabold tabular-nums ${card.tone}`}>
              {toFa(card.val)}
            </p>
          </div>
        ))}
      </div>

      {/* Score Donut + Top Proctoring Events */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-5">
        <div className="bg-surface-card rounded-2xl border border-border-hairline p-5 shadow-xs flex items-center gap-5">
          <div className="relative w-24 h-24 shrink-0 flex items-center justify-center">
            <svg className="w-24 h-24 -rotate-90" viewBox="0 0 100 100">
              <circle cx="50" cy="50" r="40" fill="none" stroke="#EFEFF4" strokeWidth="10" />
              <circle
                cx="50"
                cy="50"
                r="40"
                fill="none"
                stroke="#EC1220"
                strokeWidth="10"
                strokeLinecap="round"
                strokeDasharray={donutDash}
                strokeDashoffset={donutOffset}
              />
            </svg>
            <span className="absolute text-[16px] font-extrabold text-text-main tabular-nums">
              {toFa(stats.avgScoreVal)}
            </span>
          </div>
          <div className="space-y-1.5 text-[12.5px]">
            <p className="font-bold text-text-main text-[14px]">آمار نمرات آزمون</p>
            <p className="text-text-secondary tabular-nums">
              میانگین نمره: <strong className="text-text-main">{toFa(stats.avgScoreVal)}</strong>
            </p>
            <p className="text-success tabular-nums">
              بیشترین نمره: <strong>{toFa(stats.maxScore)}</strong>
            </p>
            <p className="text-error tabular-nums">
              کمترین نمره: <strong>{toFa(stats.minScoreVal)}</strong>
            </p>
          </div>
        </div>

        <div className="lg:col-span-2 bg-surface-card rounded-2xl border border-border-hairline p-5 shadow-xs">
          <h2 className="text-[14.5px] font-bold text-text-main mb-3.5">
            خلاصه رخدادهای نظارتی کل آزمون
          </h2>
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
            <div className="bg-surface rounded-xl p-3 border border-border-hairline">
              <p className="text-[11.5px] text-text-muted">تغییر تب مرورگر</p>
              <p className="text-[19px] font-extrabold text-warning tabular-nums mt-1">
                {toFa(stats.tabExits)} مورد
              </p>
            </div>
            <div className="bg-surface rounded-xl p-3 border border-border-hairline">
              <p className="text-[11.5px] text-text-muted">تلاش کپی متن</p>
              <p className="text-[19px] font-extrabold text-primary tabular-nums mt-1">
                {toFa(stats.copies)} مورد
              </p>
            </div>
            <div className="bg-surface rounded-xl p-3 border border-border-hairline">
              <p className="text-[11.5px] text-text-muted">وقفه ضبط مدیا</p>
              <p className="text-[19px] font-extrabold text-error tabular-nums mt-1">
                {toFa(stats.incompleteRecs)} نشست
              </p>
            </div>
            <div className="bg-surface rounded-xl p-3 border border-border-hairline">
              <p className="text-[11.5px] text-text-muted">میانگین بی‌عملی</p>
              <p className="text-[19px] font-extrabold text-text-main tabular-nums mt-1">
                {toFa(stats.avgIdle)} ثانیه
              </p>
            </div>
          </div>
        </div>
      </div>

      {/* Multi-Filter Attempts Table */}
      <section className="bg-surface-card rounded-2xl border border-border-hairline shadow-sm overflow-hidden">
        <div className="p-4 sm:p-5 border-b border-border-hairline grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
          <div className="relative">
            <span className="material-symbols-outlined absolute right-3 top-1/2 -translate-y-1/2 text-text-muted text-[18px]">
              search
            </span>
            <input
              type="text"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="نام داوطلب یا شناسه..."
              className="w-full h-9 pr-9 pl-3 rounded-xl border border-border-hairline bg-surface text-[12.5px] focus:bg-white focus:outline-none focus:border-primary"
            />
          </div>

          <select
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value as 'all' | AttemptStatus)}
            className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px]"
          >
            <option value="all">همه وضعیت‌های آزمون</option>
            <option value="ثبت‌شده">ثبت‌شده</option>
            <option value="اتمام زمان">اتمام زمان</option>
            <option value="قطع‌شده">قطع‌شده</option>
            <option value="شروع‌نشده">شروع‌نشده</option>
            <option value="لغوشده">لغوشده</option>
          </select>

          <select
            value={decisionFilter}
            onChange={(e) => setDecisionFilter(e.target.value as 'all' | HrDecision)}
            className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px]"
          >
            <option value="all">همه تصمیم‌های HR</option>
            <option value="پذیرفته‌شده">پذیرفته‌شده</option>
            <option value="نیازمند بررسی">نیازمند بررسی</option>
            <option value="ردشده">ردشده</option>
            <option value="نامشخص">نامشخص</option>
          </select>

          <input
            type="number"
            min={0}
            max={100}
            value={minScore}
            onChange={(e) => setMinScore(e.target.value)}
            placeholder="حداقل نمره (مثلاً ۷۰)"
            className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px] focus:bg-white focus:outline-none focus:border-primary"
          />
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-right border-collapse text-[12.5px]">
            <thead>
              <tr className="bg-surface/75 border-b border-border-hairline text-text-secondary">
                <th className="py-3.5 px-5">داوطلب / شناسه</th>
                <th className="py-3.5 px-4 text-center">وضعیت</th>
                <th className="py-3.5 px-4 text-center">مدت خالص</th>
                <th className="py-3.5 px-4 text-center">نمره</th>
                <th className="py-3.5 px-4 text-center">ضبط تصویر</th>
                <th className="py-3.5 px-4 text-center">رخداد</th>
                <th className="py-3.5 px-4 text-center">تصمیم HR</th>
                <th className="py-3.5 px-5 text-left">عملیات</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border-hairline">
              {filteredAttempts.map((att) => (
                <tr
                  key={att.id}
                  onClick={() => setModalAttempt(att)}
                  className="hover:bg-surface/60 cursor-pointer transition-colors"
                >
                  <td className="py-3.5 px-5">
                    <div className="flex items-center gap-2.5">
                      <div className="w-9 h-9 rounded-full bg-primary-light text-primary font-bold text-[12px] flex items-center justify-center shrink-0">
                        {att.initials}
                      </div>
                      <div>
                        <p className="font-bold text-text-main">{att.candidateName}</p>
                        <p className="text-[11px] font-mono text-text-muted">{att.id}</p>
                      </div>
                    </div>
                  </td>
                  <td className="py-3.5 px-4 text-center font-medium">{att.status}</td>
                  <td className="py-3.5 px-4 text-center tabular-nums">
                    {att.netDurationMinutes !== null ? `${toFa(att.netDurationMinutes)} دقیقه` : '—'}
                  </td>
                  <td className="py-3.5 px-4 text-center font-extrabold tabular-nums">
                    {att.score !== null ? `${toFa(att.score)} / ۱۰۰` : '—'}
                  </td>
                  <td className="py-3.5 px-4 text-center">{att.recordingStatus}</td>
                  <td className="py-3.5 px-4 text-center tabular-nums font-bold">
                    {toFa(att.eventsCount)}
                  </td>
                  <td className="py-3.5 px-4 text-center">
                    <span
                      className={`px-2.5 py-0.5 rounded-full text-[11px] font-bold ${
                        att.hrDecision === 'پذیرفته‌شده'
                          ? 'bg-success-light text-success'
                          : att.hrDecision === 'ردشده'
                            ? 'bg-[#FEF2F2] text-error'
                            : att.hrDecision === 'نیازمند بررسی'
                              ? 'bg-warning-light text-warning'
                              : 'bg-surface text-text-muted'
                      }`}
                    >
                      {att.hrDecision}
                    </span>
                  </td>
                  <td className="py-3.5 px-5 text-left">
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        setModalAttempt(att);
                      }}
                      className="h-8 px-3 rounded-lg bg-primary-light text-primary hover:bg-primary hover:text-white text-[12px] font-bold transition-colors whitespace-nowrap"
                    >
                      پرونده نظارتی
                    </button>
                  </td>
                </tr>
              ))}
              {filteredAttempts.length === 0 && (
                <tr>
                  <td colSpan={8} className="py-10 text-center text-text-muted">
                    موردی با فیلترهای انتخابی یافت نشد.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      <AttemptReportModal
        attempt={modalAttempt}
        examTitle={report.title}
        onClose={() => setModalAttempt(null)}
      />
    </div>
  );
};
