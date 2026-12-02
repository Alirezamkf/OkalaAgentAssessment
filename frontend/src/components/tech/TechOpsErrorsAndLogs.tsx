import React, { useMemo, useState } from 'react';
import { useApp } from '../../context/AppContext';
import type { DiagnosticEventItem, OperationalErrorItem, TechnicalLogItem } from '../../types';
import { toFa } from '../../utils/persian';

interface TechOpsErrorsAndLogsProps {
  mode: 'errors' | 'events';
}

export const TechOpsErrorsAndLogs: React.FC<TechOpsErrorsAndLogsProps> = ({ mode }) => {
  const {
    operationalErrors,
    diagnosticEvents,
    technicalLogs,
    updateOperationalErrorStatus,
    updateDiagnosticStatus,
  } = useApp();

  // Operational Errors State
  const [simulateEmptyErrors, setSimulateEmptyErrors] = useState(false);
  const [errSearch, setErrSearch] = useState('');
  const [errService, setErrService] = useState('all');
  const [errSeverity, setErrSeverity] = useState('all');
  const [errStatus, setErrStatus] = useState('all');
  const [drawerError, setDrawerError] = useState<OperationalErrorItem | null>(null);

  // Events & Audit Logs State
  const [diagFilter, setDiagFilter] = useState<'all' | 'error' | 'network' | 'record' | 'status'>('all');
  const [selectedDiagId, setSelectedDiagId] = useState<string>(
    diagnosticEvents[0]?.id ?? 'COR-84219',
  );
  const [logSearch, setLogSearch] = useState('');
  const [drawerLog, setDrawerLog] = useState<TechnicalLogItem | null>(null);

  const filteredErrors = useMemo(() => {
    if (simulateEmptyErrors) return [];
    const q = errSearch.trim().toLowerCase();
    return operationalErrors.filter((e) => {
      if (errService !== 'all' && e.serviceKey !== errService) return false;
      if (errSeverity !== 'all' && e.severity !== errSeverity) return false;
      if (errStatus !== 'all' && e.status !== errStatus) return false;
      if (!q) return true;
      return (
        e.id.toLowerCase().includes(q) ||
        e.title.toLowerCase().includes(q) ||
        e.service.toLowerCase().includes(q)
      );
    });
  }, [operationalErrors, simulateEmptyErrors, errSearch, errService, errSeverity, errStatus]);

  const filteredDiagnostics = useMemo(() => {
    if (diagFilter === 'all') return diagnosticEvents;
    return diagnosticEvents.filter((d) => d.eventTypeKey === diagFilter);
  }, [diagnosticEvents, diagFilter]);

  const activeDiag: DiagnosticEventItem | undefined =
    diagnosticEvents.find((d) => d.id === selectedDiagId) ?? filteredDiagnostics[0];

  const filteredLogs = useMemo(() => {
    const q = logSearch.trim().toLowerCase();
    if (!q) return technicalLogs;
    return technicalLogs.filter(
      (l) =>
        l.event.toLowerCase().includes(q) ||
        l.eventFa.toLowerCase().includes(q) ||
        l.service.toLowerCase().includes(q) ||
        l.details.toLowerCase().includes(q),
    );
  }, [technicalLogs, logSearch]);

  if (mode === 'errors') {
    return (
      <div className="space-y-5">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
          <div>
            <h2 className="text-[20px] font-extrabold text-text-main">خطاهای عملیاتی سامانه</h2>
            <p className="text-[13px] text-text-secondary">
              پایش استثناهای سمت سرور و کلاینت با داده‌های هویتی ماسک‌شده (Anonymized Stack Trace)
            </p>
          </div>

          <button
            type="button"
            onClick={() => setSimulateEmptyErrors((v) => !v)}
            className="h-9 px-3.5 rounded-xl border border-border-hairline bg-surface-card hover:bg-surface text-[12px] font-bold text-text-main self-start whitespace-nowrap"
          >
            {simulateEmptyErrors ? 'نمایش حالت عادی (۴ خطا)' : 'نمایش حالت بدون خطا (Healthy)'}
          </button>
        </div>

        {/* 4 Filters */}
        <div className="bg-surface-card rounded-2xl border border-border-hairline p-4 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 shadow-xs">
          <div className="relative">
            <span className="material-symbols-outlined absolute right-3 top-1/2 -translate-y-1/2 text-text-muted text-[18px]">
              search
            </span>
            <input
              type="text"
              value={errSearch}
              onChange={(e) => setErrSearch(e.target.value)}
              placeholder="جستجو شناسه یا عنوان خطا..."
              className="w-full h-9 pr-9 pl-3 rounded-xl border border-border-hairline bg-surface text-[12.5px] focus:bg-white focus:outline-none focus:border-primary"
            />
          </div>

          <select
            value={errService}
            onChange={(e) => setErrService(e.target.value)}
            className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px]"
          >
            <option value="all">همه سرویس‌ها</option>
            <option value="Agent Service">Agent Service</option>
            <option value="Backend">Core Backend</option>
            <option value="Frontend">Frontend Client</option>
            <option value="Database">Database Cluster</option>
          </select>

          <select
            value={errSeverity}
            onChange={(e) => setErrSeverity(e.target.value)}
            className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px]"
          >
            <option value="all">همه سطوح شدت</option>
            <option value="Critical">Critical (بحرانی)</option>
            <option value="Error">Error (خطا)</option>
            <option value="Warning">Warning (هشدار)</option>
          </select>

          <select
            value={errStatus}
            onChange={(e) => setErrStatus(e.target.value)}
            className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px]"
          >
            <option value="all">همه وضعیت‌های پیگیری</option>
            <option value="در انتظار بررسی">در انتظار بررسی</option>
            <option value="در حال پیگیری">در حال پیگیری</option>
            <option value="رفع‌شده">رفع‌شده</option>
          </select>
        </div>

        {/* Table or Empty Healthy State */}
        <div className="bg-surface-card rounded-2xl border border-border-hairline shadow-sm overflow-hidden">
          {filteredErrors.length === 0 ? (
            <div className="py-16 px-6 text-center space-y-2.5">
              <div className="w-14 h-14 rounded-2xl bg-success-light text-success flex items-center justify-center mx-auto">
                <span className="material-symbols-outlined text-[30px]">verified</span>
              </div>
              <h3 className="text-[16px] font-bold text-text-main">
                هیچ خطای عملیاتی ثبت‌نشده‌ای وجود ندارد
              </h3>
              <p className="text-[13px] text-text-secondary max-w-md mx-auto">
                در بازه زمانی انتخابی تمامی سرویس‌ها بدون خطای حل‌نشده در حال کار هستند.
              </p>
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-right border-collapse text-[12.5px]">
                <thead>
                  <tr className="bg-surface/75 border-b border-border-hairline text-text-secondary">
                    <th className="py-3.5 px-5">شناسه</th>
                    <th className="py-3.5 px-4">زمان</th>
                    <th className="py-3.5 px-4">سرویس</th>
                    <th className="py-3.5 px-4 text-center">شدت</th>
                    <th className="py-3.5 px-4">عنوان خطا</th>
                    <th className="py-3.5 px-4 text-center">وضعیت</th>
                    <th className="py-3.5 px-5 text-left">جزئیات فنی</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border-hairline">
                  {filteredErrors.map((err) => {
                    const currentErr =
                      operationalErrors.find((x) => x.id === err.id) ?? err;
                    return (
                      <tr
                        key={err.id}
                        onClick={() => setDrawerError(currentErr)}
                        className="hover:bg-surface/60 cursor-pointer transition-colors"
                      >
                        <td className="py-3.5 px-5 font-mono font-bold text-text-main">{err.id}</td>
                        <td className="py-3.5 px-4 font-mono text-text-secondary tabular-nums">
                          {err.time}
                        </td>
                        <td className="py-3.5 px-4 font-semibold" dir="ltr">
                          {err.service}
                        </td>
                        <td className="py-3.5 px-4 text-center">
                          <span
                            className={`px-2.5 py-0.5 rounded-full text-[11px] font-bold ${
                              err.severity === 'Critical'
                                ? 'bg-[#FEF2F2] text-error'
                                : err.severity === 'Error'
                                  ? 'bg-primary-light text-primary'
                                  : 'bg-warning-light text-warning'
                            }`}
                          >
                            {err.severity}
                          </span>
                        </td>
                        <td className="py-3.5 px-4 font-mono text-[12px] text-text-main" dir="ltr">
                          {err.title}
                        </td>
                        <td className="py-3.5 px-4 text-center">
                          <span
                            className={`px-2.5 py-0.5 rounded-full text-[11px] font-bold ${
                              currentErr.status === 'رفع‌شده'
                                ? 'bg-success-light text-success'
                                : currentErr.status === 'در حال پیگیری'
                                  ? 'bg-info-light text-info'
                                  : 'bg-warning-light text-warning'
                            }`}
                          >
                            {currentErr.status}
                          </span>
                        </td>
                        <td className="py-3.5 px-5 text-left">
                          <span className="text-primary font-bold hover:underline">
                            باز کردن کشوی فنی
                          </span>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>

        {/* Slide-Over Technical Error Detail Drawer */}
        {drawerError && (
          <div
            className="fixed inset-0 z-50 bg-black/45 backdrop-blur-[2px] flex justify-end"
            onClick={() => setDrawerError(null)}
          >
            <div
              className="w-full max-w-xl bg-surface-card h-full shadow-2xl border-r border-border-hairline flex flex-col overflow-hidden"
              onClick={(e) => e.stopPropagation()}
            >
              <div className="p-5 border-b border-border-hairline flex items-center justify-between bg-surface/70">
                <div>
                  <span className="font-mono text-[11.5px] font-bold text-primary">
                    {drawerError.id} • {drawerError.statusLine}
                  </span>
                  <h3 className="text-[16px] font-extrabold text-text-main mt-0.5" dir="ltr">
                    {drawerError.title}
                  </h3>
                </div>
                <button
                  type="button"
                  onClick={() => setDrawerError(null)}
                  className="w-8 h-8 rounded-lg hover:bg-surface flex items-center justify-center"
                >
                  <span className="material-symbols-outlined text-[20px]">close</span>
                </button>
              </div>

              <div className="flex-1 overflow-y-auto p-5 space-y-5">
                <div className="grid grid-cols-2 gap-3 text-[12px]">
                  <div className="bg-surface p-3 rounded-xl border border-border-hairline">
                    <span className="text-text-muted block">سرویس مبدأ</span>
                    <span className="font-bold text-text-main">{drawerError.fullService}</span>
                  </div>
                  <div className="bg-surface p-3 rounded-xl border border-border-hairline">
                    <span className="text-text-muted block">زمان دقیق</span>
                    <span className="font-mono font-bold text-text-main">
                      {drawerError.timestampFull}
                    </span>
                  </div>
                  <div className="bg-surface p-3 rounded-xl border border-border-hairline">
                    <span className="text-text-muted block">آی‌پی ماسک‌شده</span>
                    <span className="font-mono font-bold text-text-main">{drawerError.maskedIp}</span>
                  </div>
                  <div className="bg-surface p-3 rounded-xl border border-border-hairline">
                    <span className="text-text-muted block">شناسه نشست (Masked)</span>
                    <span className="font-mono font-bold text-text-main">
                      {drawerError.maskedSession}
                    </span>
                  </div>
                </div>

                <div>
                  <p className="text-[12.5px] font-bold text-text-main mb-2">
                    پشته خطا (Anonymized Stack Trace)
                  </p>
                  <pre
                    dir="ltr"
                    className="bg-[#1E1E24] text-emerald-300 p-4 rounded-xl text-[11.5px] font-mono overflow-x-auto leading-relaxed"
                  >
                    {drawerError.stackTrace}
                  </pre>
                </div>

                <div className="bg-surface rounded-xl p-4 border border-border-hairline space-y-3">
                  <p className="text-[12.5px] font-bold text-text-main">
                    به‌روزرسانی وضعیت رسیدگی
                  </p>
                  <div className="flex flex-wrap gap-2">
                    {(
                      ['در انتظار بررسی', 'در حال پیگیری', 'رفع‌شده'] as OperationalErrorItem['status'][]
                    ).map((st) => (
                      <button
                        key={st}
                        type="button"
                        onClick={() => {
                          updateOperationalErrorStatus(drawerError.id, st);
                          setDrawerError({ ...drawerError, status: st });
                        }}
                        className={`h-9 px-3.5 rounded-lg text-[12px] font-bold border transition-colors ${
                          drawerError.status === st
                            ? 'bg-primary text-white border-primary'
                            : 'bg-white border-border-hairline text-text-main hover:bg-surface'
                        }`}
                      >
                        {st}
                      </button>
                    ))}
                  </div>
                </div>
              </div>
            </div>
          </div>
        )}
      </div>
    );
  }

  // Events & Technical Logs Tab
  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-[20px] font-extrabold text-text-main mb-1">
          گزارش‌های فنی، ردیابی COR و رخدادهای ممیزی
        </h2>
        <p className="text-[13px] text-text-secondary">
          بررسی رخدادهای سطح زیرساخت با شناسه همبستگی COR-* و لاگ‌های ناشناس رویدادهای مرورگر و سرور
        </p>
      </div>

      {/* Diagnostic Inspector Split */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
        <div className="lg:col-span-6 bg-surface-card rounded-2xl border border-border-hairline shadow-xs overflow-hidden flex flex-col">
          <div className="p-4 border-b border-border-hairline flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-[14.5px] font-bold text-text-main">رویدادهای عیب‌یابی COR</h3>
            <div className="flex flex-wrap gap-1">
              {(
                [
                  { id: 'all', label: 'همه' },
                  { id: 'error', label: 'خطا' },
                  { id: 'network', label: 'شبکه' },
                  { id: 'record', label: 'ضبط' },
                ] as const
              ).map((f) => (
                <button
                  key={f.id}
                  type="button"
                  onClick={() => setDiagFilter(f.id)}
                  className={`px-2.5 py-1 rounded-lg text-[11.5px] font-bold transition-colors ${
                    diagFilter === f.id
                      ? 'bg-text-main text-white'
                      : 'bg-surface text-text-secondary hover:text-text-main'
                  }`}
                >
                  {f.label}
                </button>
              ))}
            </div>
          </div>

          <div className="divide-y divide-border-hairline">
            {filteredDiagnostics.map((ev) => {
              const selected = activeDiag?.id === ev.id;
              return (
                <div
                  key={ev.id}
                  role="button"
                  tabIndex={0}
                  onClick={() => setSelectedDiagId(ev.id)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') setSelectedDiagId(ev.id);
                  }}
                  className={`p-4 cursor-pointer transition-colors ${
                    selected ? 'bg-primary-light/40 border-r-4 border-primary' : 'hover:bg-surface/60'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2 mb-1">
                    <span className="font-mono text-[12px] font-extrabold text-primary">
                      {ev.corrId}
                    </span>
                    <span className="text-[11px] font-mono text-text-muted tabular-nums">
                      {ev.time}
                    </span>
                  </div>
                  <p className="text-[13px] font-bold text-text-main mb-1">{ev.summaryTitle}</p>
                  <div className="flex items-center justify-between text-[11.5px] text-text-secondary">
                    <span>{ev.serviceRuntime}</span>
                    <span className="px-2 py-0.5 rounded bg-white border border-border-hairline font-semibold">
                      {ev.investigationStatus}
                    </span>
                  </div>
                </div>
              );
            })}
          </div>
        </div>

        {/* Diagnostic Inspector Panel */}
        <div className="lg:col-span-6 bg-surface-card rounded-2xl border border-border-hairline shadow-xs p-5 space-y-4">
          {activeDiag ? (
            <>
              <div className="flex items-start justify-between gap-3 pb-3 border-b border-border-hairline">
                <div>
                  <span className="font-mono text-[11.5px] font-bold text-primary">
                    {activeDiag.corrId}
                  </span>
                  <h3 className="text-[15.5px] font-extrabold text-text-main mt-0.5">
                    {activeDiag.summaryTitle}
                  </h3>
                  <p className="text-[12px] text-text-muted mt-0.5">
                    {activeDiag.serviceRuntime} • {activeDiag.timestampFull}
                  </p>
                </div>
                <span className="px-2.5 py-1 rounded-full bg-warning-light text-warning text-[11.5px] font-bold whitespace-nowrap">
                  {activeDiag.severityFa}
                </span>
              </div>

              <div className="bg-surface rounded-xl p-3 border border-border-hairline text-[12px]">
                <span className="text-text-muted block mb-0.5">کد خطا و جزئیات پروتکل</span>
                <span className="font-mono font-bold text-text-main">{activeDiag.errorCode}</span>
              </div>

              <pre
                dir="ltr"
                className="bg-[#1E1E24] text-sky-300 p-4 rounded-xl text-[11px] font-mono overflow-x-auto leading-relaxed max-h-60"
              >
                {activeDiag.trace}
              </pre>

              <div className="pt-2 flex flex-wrap items-center justify-between gap-2">
                <span className="text-[12px] font-bold text-text-secondary">
                  تغییر وضعیت پیگیری:
                </span>
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    onClick={() =>
                      updateDiagnosticStatus(activeDiag.id, 'در حال پیگیری تیم فنی')
                    }
                    className={`h-8 px-3 rounded-lg text-[12px] font-bold border transition-colors ${
                      activeDiag.investigationStatus === 'در حال پیگیری تیم فنی'
                        ? 'bg-info text-white border-info'
                        : 'bg-surface border-border-hairline text-text-main hover:bg-white'
                    }`}
                  >
                    در حال پیگیری
                  </button>
                  <button
                    type="button"
                    onClick={() =>
                      updateDiagnosticStatus(activeDiag.id, 'بررسی شد و رفع گردید')
                    }
                    className={`h-8 px-3 rounded-lg text-[12px] font-bold border transition-colors ${
                      activeDiag.investigationStatus === 'بررسی شد و رفع گردید'
                        ? 'bg-success text-white border-success'
                        : 'bg-surface border-border-hairline text-text-main hover:bg-white'
                    }`}
                  >
                    بررسی شد و رفع گردید
                  </button>
                </div>
              </div>
            </>
          ) : (
            <p className="text-center text-text-muted py-12">یک رویداد را برای بازرسی انتخاب کنید.</p>
          )}
        </div>
      </div>

      {/* Technical Audit Logs Table */}
      <section className="bg-surface-card rounded-2xl border border-border-hairline shadow-sm overflow-hidden">
        <div className="p-4 sm:p-5 border-b border-border-hairline flex flex-col sm:flex-row sm:items-center justify-between gap-3">
          <div>
            <h3 className="text-[15px] font-bold text-text-main">
              لاگ‌های ممیزی رویدادهای کلاینت و سرور ({toFa(filteredLogs.length)})
            </h3>
            <p className="text-[12px] text-text-muted">
              بدون ذخیره اطلاعات هویتی داوطلبان (Masked Session & IP)
            </p>
          </div>
          <div className="relative w-full sm:w-64">
            <span className="material-symbols-outlined absolute right-3 top-1/2 -translate-y-1/2 text-text-muted text-[18px]">
              search
            </span>
            <input
              type="text"
              value={logSearch}
              onChange={(e) => setLogSearch(e.target.value)}
              placeholder="جستجو در رویدادها (TabHidden...)"
              className="w-full h-9 pr-9 pl-3 rounded-xl border border-border-hairline bg-surface text-[12.5px] focus:bg-white focus:outline-none focus:border-primary"
            />
          </div>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-right border-collapse text-[12.5px]">
            <thead>
              <tr className="bg-surface/75 border-b border-border-hairline text-text-secondary">
                <th className="py-3 px-5">زمان</th>
                <th className="py-3 px-4">سرویس</th>
                <th className="py-3 px-4">نام رویداد</th>
                <th className="py-3 px-4 text-center">شدت</th>
                <th className="py-3 px-4 text-center">وضعیت ثبت</th>
                <th className="py-3 px-5 text-left">JSON</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border-hairline">
              {filteredLogs.map((log) => (
                <tr
                  key={log.id}
                  onClick={() => setDrawerLog(log)}
                  className="hover:bg-surface/60 cursor-pointer transition-colors"
                >
                  <td className="py-3 px-5 font-mono text-text-secondary tabular-nums">{log.time}</td>
                  <td className="py-3 px-4 font-semibold">{log.service}</td>
                  <td className="py-3 px-4">
                    <span className="font-mono font-bold text-text-main ml-2">{log.event}</span>
                    <span className="text-[11.5px] text-text-muted">({log.eventFa})</span>
                  </td>
                  <td className="py-3 px-4 text-center">
                    <span
                      className={`px-2 py-0.5 rounded text-[11px] font-bold ${
                        log.severity === 'Error'
                          ? 'bg-[#FEF2F2] text-error'
                          : log.severity === 'Warning'
                            ? 'bg-warning-light text-warning'
                            : 'bg-info-light text-info'
                      }`}
                    >
                      {log.severity}
                    </span>
                  </td>
                  <td className="py-3 px-4 text-center font-semibold">{log.status}</td>
                  <td className="py-3 px-5 text-left">
                    <span className="text-primary font-bold hover:underline">Payload</span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      {/* JSON Payload Slide-Over Drawer */}
      {drawerLog && (
        <div
          className="fixed inset-0 z-50 bg-black/45 backdrop-blur-[2px] flex justify-end"
          onClick={() => setDrawerLog(null)}
        >
          <div
            className="w-full max-w-md bg-surface-card h-full shadow-2xl border-r border-border-hairline flex flex-col"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="p-5 border-b border-border-hairline flex items-center justify-between">
              <div>
                <h3 className="text-[15.5px] font-extrabold text-text-main">
                  جزئیات JSON رویداد {drawerLog.id}
                </h3>
                <p className="text-[12px] text-text-muted">{drawerLog.eventFa}</p>
              </div>
              <button
                type="button"
                onClick={() => setDrawerLog(null)}
                className="w-8 h-8 rounded-lg hover:bg-surface flex items-center justify-center"
              >
                <span className="material-symbols-outlined text-[20px]">close</span>
              </button>
            </div>
            <div className="p-5 space-y-4">
              <pre
                dir="ltr"
                className="bg-[#1E1E24] text-amber-300 p-4 rounded-xl text-[12px] font-mono overflow-x-auto leading-relaxed"
              >
                {JSON.stringify(
                  {
                    logId: drawerLog.id,
                    timestamp: drawerLog.time,
                    service: drawerLog.service,
                    event: drawerLog.event,
                    severity: drawerLog.severity,
                    status: drawerLog.status,
                    maskedSession: drawerLog.maskedSession,
                    maskedIp: drawerLog.maskedIp,
                    details: drawerLog.details,
                  },
                  null,
                  2,
                )}
              </pre>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
