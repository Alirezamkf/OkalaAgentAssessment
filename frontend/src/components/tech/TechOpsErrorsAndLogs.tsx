import React, { useMemo, useState } from 'react';
import type {
  DiagnosticsQuery,
  OperationalCategory,
  OperationalEvent,
  OperationalService,
  OperationalSeverity,
} from '../../services/technical';
import type { EventsSlice } from '../../lib/technicalOps';
import {
  categoryLabelFa,
  eventServiceLabelFa,
  faDigits,
  formatTimestamp,
  pageWindow,
  severityBadgeClass,
  severityLabelFa,
} from '../../lib/technicalOps';

interface TechOpsErrorsAndLogsProps {
  mode: 'errors' | 'events';
  events: EventsSlice;
  onSetFilters: (filters: DiagnosticsQuery) => void;
  onSetPage: (offset: number) => void;
  onRefresh: () => void;
  isRefreshing: boolean;
}

const ERROR_TEXT: Record<string, string> = {
  unauthorized: 'نشست شما معتبر نیست. لطفاً دوباره وارد شوید.',
  forbidden: 'دسترسی به این بخش برای حساب شما مجاز نیست.',
  network: 'ارتباط با سرویس برقرار نشد.',
  service: 'سرویس رخدادها را برنگرداند.',
  'invalid-response': 'پاسخ دریافتی از سرویس معتبر نبود.',
};

const SEVERITY_OPTIONS: { value: OperationalSeverity; label: string }[] = [
  { value: 'error', label: 'خطا (Error)' },
  { value: 'warning', label: 'هشدار (Warning)' },
  { value: 'info', label: 'اطلاع (Info)' },
];

const SERVICE_OPTIONS: { value: OperationalService; label: string }[] = [
  { value: 'backend', label: 'Core Backend' },
  { value: 'postgresql', label: 'PostgreSQL' },
  { value: 'agent_service', label: 'Agent Service' },
];

const CATEGORY_OPTIONS: { value: OperationalCategory; label: string }[] = [
  { value: 'application_error', label: 'خطای برنامه' },
  { value: 'database_error', label: 'خطای پایگاه داده' },
  { value: 'agent_service_error', label: 'خطای سرویس Agent' },
  { value: 'authentication_failure', label: 'خطای احراز هویت' },
  { value: 'authorization_failure', label: 'خطای مجوز دسترسی' },
  { value: 'availability_transition', label: 'تغییر وضعیت دسترسی' },
];

function toIsoFromLocalInput(value: string): string | undefined {
  if (!value) return undefined;
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return undefined;
  return parsed.toISOString();
}

export const TechOpsErrorsAndLogs: React.FC<TechOpsErrorsAndLogsProps> = ({
  mode,
  events,
  onSetFilters,
  onSetPage,
  onRefresh,
  isRefreshing,
}) => {
  const [severity, setSeverity] = useState<OperationalSeverity | ''>('');
  const [service, setService] = useState<OperationalService | ''>('');
  const [category, setCategory] = useState<OperationalCategory | ''>('');
  const [correlationInput, setCorrelationInput] = useState('');
  const [sinceInput, setSinceInput] = useState('');
  const [untilInput, setUntilInput] = useState('');
  const [selectedEventId, setSelectedEventId] = useState<string | null>(null);

  const applied = events.query;
  const page = events.page;
  const windowInfo = pageWindow(page);
  const selectedEvent: OperationalEvent | undefined = useMemo(
    () => page?.events.find((event) => event.event_id === selectedEventId),
    [page, selectedEventId],
  );

  const applyFilters = () => {
    const next: DiagnosticsQuery = {
      limit: applied.limit,
      offset: 0,
    };
    if (severity) next.severity = severity;
    if (service) next.service = service;
    if (category) next.category = category;
    const trimmedCorrelation = correlationInput.trim();
    if (trimmedCorrelation) next.correlation_id = trimmedCorrelation;
    const since = toIsoFromLocalInput(sinceInput);
    if (since) next.since = since;
    const until = toIsoFromLocalInput(untilInput);
    if (until) next.until = until;
    onSetFilters(next);
  };

  const resetFilters = () => {
    setSeverity('');
    setService('');
    setCategory('');
    setCorrelationInput('');
    setSinceInput('');
    setUntilInput('');
    onSetFilters({ limit: applied.limit, offset: 0 });
  };

  const hasFilters =
    severity !== '' ||
    service !== '' ||
    category !== '' ||
    correlationInput.trim() !== '' ||
    sinceInput !== '' ||
    untilInput !== '';

  const isInitialLoading = events.status === 'loading' && !page;
  const isError = events.status === 'error';

  return (
    <div className="space-y-5">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div>
          <h2 className="text-[20px] font-extrabold text-text-main">
            {mode === 'errors' ? 'خطاهای عملیاتی سامانه' : 'گزارش فنی و رخدادهای عملیاتی'}
          </h2>
          <p className="text-[13px] text-text-secondary">
            رخدادهای واقعی ثبت‌شده در بافر تشخیصی Backend، با فیلتر سمت سرور و صفحه‌بندی
          </p>
        </div>

        <button
          type="button"
          onClick={onRefresh}
          disabled={isRefreshing}
          className="h-9 px-3.5 rounded-xl border border-border-hairline bg-surface-card hover:bg-surface text-[12px] font-bold text-text-main self-start whitespace-nowrap disabled:opacity-60 inline-flex items-center gap-1.5"
        >
          <span className={`material-symbols-outlined text-[16px] ${isRefreshing ? 'animate-spin' : ''}`}>
            refresh
          </span>
          <span>{isRefreshing ? 'در حال به‌روزرسانی…' : 'به‌روزرسانی'}</span>
        </button>
      </div>

      {/* Filters */}
      <div className="bg-surface-card rounded-2xl border border-border-hairline p-4 space-y-3 shadow-xs">
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
          <select
            aria-label="فیلتر شدت"
            value={severity}
            onChange={(e) => setSeverity(e.target.value as OperationalSeverity | '')}
            className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px]"
          >
            <option value="">همه سطوح شدت</option>
            {SEVERITY_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>

          <select
            aria-label="فیلتر سرویس"
            value={service}
            onChange={(e) => setService(e.target.value as OperationalService | '')}
            className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px]"
          >
            <option value="">همه سرویس‌ها</option>
            {SERVICE_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>

          <select
            aria-label="فیلتر دسته‌بندی"
            value={category}
            onChange={(e) => setCategory(e.target.value as OperationalCategory | '')}
            className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px]"
          >
            <option value="">همه دسته‌بندی‌ها</option>
            {CATEGORY_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>

          <div className="relative">
            <span className="material-symbols-outlined absolute right-3 top-1/2 -translate-y-1/2 text-text-muted text-[18px]">
              search
            </span>
            <input
              type="text"
              aria-label="جستجو با شناسه همبستگی"
              value={correlationInput}
              onChange={(e) => setCorrelationInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') applyFilters();
              }}
              placeholder="شناسه همبستگی (Correlation ID)"
              dir="ltr"
              className="w-full h-9 pr-9 pl-3 rounded-xl border border-border-hairline bg-surface text-[12.5px] focus:bg-white focus:outline-none focus:border-primary"
            />
          </div>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 items-end">
          <label className="block">
            <span className="text-[11px] text-text-muted block mb-1">از زمان</span>
            <input
              type="datetime-local"
              value={sinceInput}
              onChange={(e) => setSinceInput(e.target.value)}
              className="w-full h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12px]"
            />
          </label>
          <label className="block">
            <span className="text-[11px] text-text-muted block mb-1">تا زمان</span>
            <input
              type="datetime-local"
              value={untilInput}
              onChange={(e) => setUntilInput(e.target.value)}
              className="w-full h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12px]"
            />
          </label>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={applyFilters}
              className="h-9 px-4 rounded-xl bg-primary text-white text-[12.5px] font-bold hover:opacity-90 whitespace-nowrap shrink-0"
            >
              اعمال فیلتر
            </button>
            <button
              type="button"
              onClick={resetFilters}
              disabled={!hasFilters && !applied.severity && !applied.service && !applied.category}
              className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px] font-bold text-text-main disabled:opacity-50 whitespace-nowrap shrink-0"
            >
              حذف فیلترها
            </button>
          </div>
          <p className="text-[11px] text-text-muted leading-relaxed">
            شناسه همبستگی همان‌طور که وارد شده به Backend ارسال و در همان‌جا هش شده و مقایسه می‌شود.
          </p>
        </div>
      </div>

      {/* Error state */}
      {isError && (
        <div className="rounded-2xl border border-error/30 bg-[#FEF2F2] p-5 flex items-start gap-3.5">
          <span className="material-symbols-outlined text-[24px] text-error shrink-0 mt-0.5">
            cloud_off
          </span>
          <div className="flex-1">
            <h3 className="text-[14.5px] font-extrabold text-text-main mb-1">
              دریافت رخدادهای عملیاتی ناموفق بود
            </h3>
            <p className="text-[12.5px] text-text-secondary">
              {ERROR_TEXT[events.error ?? 'service'] ?? ERROR_TEXT.service}
            </p>
          </div>
          <button
            type="button"
            onClick={onRefresh}
            disabled={isRefreshing}
            className="shrink-0 h-9 px-3.5 rounded-xl border border-border-hairline bg-surface-card text-[12px] font-bold text-text-main disabled:opacity-60"
          >
            تلاش مجدد
          </button>
        </div>
      )}

      {/* Initial loading */}
      {isInitialLoading && (
        <div className="bg-surface-card rounded-2xl border border-border-hairline p-6 space-y-3" aria-busy="true">
          {[0, 1, 2, 3, 4].map((index) => (
            <div key={index} className="h-10 rounded-lg bg-surface animate-pulse" />
          ))}
        </div>
      )}

      {/* Events table */}
      {!isError && !isInitialLoading && (
        <div className="bg-surface-card rounded-2xl border border-border-hairline shadow-sm overflow-hidden">
          {page && page.events.length === 0 ? (
            <div className="py-16 px-6 text-center space-y-2.5">
              <div className="w-14 h-14 rounded-2xl bg-success-light text-success flex items-center justify-center mx-auto">
                <span className="material-symbols-outlined text-[30px]">verified</span>
              </div>
              <h3 className="text-[16px] font-bold text-text-main">
                رخدادی با این فیلترها یافت نشد
              </h3>
              <p className="text-[13px] text-text-secondary max-w-md mx-auto">
                در بازه و فیلتر انتخاب‌شده هیچ رخداد عملیاتی ثبت نشده است. برای دیدن همه رخدادها
                فیلترها را حذف کنید.
              </p>
            </div>
          ) : (
            <>
              <div className="overflow-x-auto">
                <table className="w-full min-w-[900px] text-right border-collapse text-[12px]">
                  <thead>
                    <tr className="bg-surface/75 border-b border-border-hairline text-text-secondary">
                      <th className="py-3.5 px-2.5 whitespace-nowrap">زمان</th>
                      <th className="py-3.5 px-2.5 whitespace-nowrap">سرویس</th>
                      <th className="py-3.5 px-2.5 whitespace-nowrap">دسته‌بندی</th>
                      <th className="py-3.5 px-2.5 text-center whitespace-nowrap">شدت</th>
                      <th className="py-3.5 px-2.5">پیام</th>
                      <th className="py-3.5 px-2.5 text-center whitespace-nowrap">HTTP</th>
                      <th className="py-3.5 px-2.5 whitespace-nowrap">نوع خطا</th>
                      <th className="py-3.5 px-2.5 whitespace-nowrap">اثر انگشت همبستگی</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-border-hairline">
                    {(page?.events ?? []).map((event) => (
                      <tr
                        key={event.event_id}
                        onClick={() => setSelectedEventId(event.event_id)}
                        className={`hover:bg-surface/60 cursor-pointer transition-colors ${
                          selectedEventId === event.event_id ? 'bg-primary-light/30' : ''
                        }`}
                      >
                        <td className="py-3.5 px-2.5 font-mono text-text-secondary tabular-nums align-top whitespace-nowrap">
                          {formatTimestamp(event.timestamp)}
                        </td>
                        <td className="py-3.5 px-2.5 font-semibold align-top whitespace-nowrap">
                          {eventServiceLabelFa(event.service)}
                        </td>
                        <td className="py-3.5 px-2.5 align-top whitespace-nowrap">
                          {categoryLabelFa(event.category)}
                        </td>
                        <td className="py-3.5 px-2.5 text-center align-top">
                          <span
                            className={`px-2 py-0.5 rounded-full text-[11px] font-bold whitespace-nowrap ${severityBadgeClass(
                              event.severity,
                            )}`}
                          >
                            {severityLabelFa(event.severity)}
                          </span>
                        </td>
                        <td className="py-3.5 px-2.5 text-text-main align-top" dir="ltr">
                          <span className="block break-words text-left">{event.message}</span>
                        </td>
                        <td className="py-3.5 px-2.5 text-center font-mono tabular-nums align-top whitespace-nowrap">
                          {event.http_status !== null ? faDigits(event.http_status) : '—'}
                        </td>
                        <td className="py-3.5 px-2.5 font-mono text-[11px] align-top break-words" dir="ltr">
                          <span className="block text-left">{event.error_type ?? '—'}</span>
                        </td>
                        <td className="py-3.5 px-2.5 font-mono text-[10.5px] text-text-muted align-top whitespace-nowrap" dir="ltr">
                          {event.correlation_fingerprint ?? '—'}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              {/* Pagination */}
              {page && (
                <div className="p-4 border-t border-border-hairline flex flex-col sm:flex-row items-center justify-between gap-3 text-[12px]">
                  <span className="text-text-secondary">
                    نمایش {faDigits(windowInfo.from)} تا {faDigits(windowInfo.to)} از{' '}
                    {faDigits(windowInfo.total)} رخداد
                  </span>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => onSetPage(Math.max(0, (page.offset ?? 0) - page.limit))}
                      disabled={!windowInfo.hasPrevious}
                      className="h-8 px-3 rounded-lg border border-border-hairline bg-surface text-[12px] font-bold text-text-main disabled:opacity-40"
                    >
                      قبلی
                    </button>
                    <button
                      type="button"
                      onClick={() => onSetPage((page.offset ?? 0) + page.limit)}
                      disabled={!windowInfo.hasNext}
                      className="h-8 px-3 rounded-lg border border-border-hairline bg-surface text-[12px] font-bold text-text-main disabled:opacity-40"
                    >
                      بعدی
                    </button>
                  </div>
                </div>
              )}
            </>
          )}
        </div>
      )}

      {/* Selected event detail */}
      {selectedEvent && (
        <section className="bg-surface-card rounded-2xl border border-border-hairline shadow-xs p-5 space-y-4">
          <div className="flex items-start justify-between gap-3 pb-3 border-b border-border-hairline">
            <div>
              <span className="font-mono text-[11.5px] font-bold text-primary" dir="ltr">
                {selectedEvent.event_id}
              </span>
              <h3 className="text-[15px] font-extrabold text-text-main mt-0.5" dir="ltr">
                {selectedEvent.message}
              </h3>
              <p className="text-[12px] text-text-muted mt-0.5">
                {eventServiceLabelFa(selectedEvent.service)} • {formatTimestamp(selectedEvent.timestamp)}
              </p>
            </div>
            <span
              className={`px-2.5 py-1 rounded-full text-[11.5px] font-bold whitespace-nowrap ${severityBadgeClass(
                selectedEvent.severity,
              )}`}
            >
              {severityLabelFa(selectedEvent.severity)}
            </span>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 text-[12px]">
            <div className="bg-surface p-3 rounded-xl border border-border-hairline">
              <span className="text-text-muted block">دسته‌بندی</span>
              <span className="font-bold text-text-main">{categoryLabelFa(selectedEvent.category)}</span>
            </div>
            <div className="bg-surface p-3 rounded-xl border border-border-hairline">
              <span className="text-text-muted block">کد وضعیت HTTP</span>
              <span className="font-mono font-bold text-text-main">
                {selectedEvent.http_status !== null ? faDigits(selectedEvent.http_status) : '—'}
              </span>
            </div>
            <div className="bg-surface p-3 rounded-xl border border-border-hairline">
              <span className="text-text-muted block">نوع خطا</span>
              <span className="font-mono font-bold text-text-main" dir="ltr">
                {selectedEvent.error_type ?? '—'}
              </span>
            </div>
            <div className="bg-surface p-3 rounded-xl border border-border-hairline">
              <span className="text-text-muted block">اثر انگشت همبستگی</span>
              <span className="font-mono text-[11px] font-bold text-text-main break-all" dir="ltr">
                {selectedEvent.correlation_fingerprint ?? '—'}
              </span>
            </div>
          </div>

          <pre
            dir="ltr"
            className="bg-[#1E1E24] text-sky-300 p-4 rounded-xl text-[11px] font-mono overflow-x-auto leading-relaxed"
          >
            {JSON.stringify(selectedEvent, null, 2)}
          </pre>
        </section>
      )}
    </div>
  );
};
