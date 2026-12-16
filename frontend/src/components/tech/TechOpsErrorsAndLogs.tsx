import React, { useMemo, useState } from 'react';
import type { DiagnosticsQuery, OperationalCategory, OperationalEvent, OperationalService, OperationalSeverity } from '../../services/technical';
import type { EventsSlice } from '../../lib/technicalOps';
import { categoryLabelFa, eventServiceLabelFa, faDigits, formatTimestamp, pageWindow, severityBadgeClass, severityLabelFa } from '../../lib/technicalOps';

interface Props {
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
const SEVERITIES: OperationalSeverity[] = ['error', 'warning', 'info'];
const SERVICES: OperationalService[] = ['backend', 'postgresql', 'agent_service'];
const CATEGORIES: OperationalCategory[] = ['application_error', 'database_error', 'agent_service_error', 'authentication_failure', 'authorization_failure', 'availability_transition'];

function toIso(value: string): string | undefined {
  if (!value) return undefined;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString();
}

export const TechOpsErrorsAndLogs: React.FC<Props> = ({ mode, events, onSetFilters, onSetPage, onRefresh, isRefreshing }) => {
  const [severity, setSeverity] = useState<OperationalSeverity | ''>('');
  const [service, setService] = useState<OperationalService | ''>('');
  const [category, setCategory] = useState<OperationalCategory | ''>('');
  const [correlation, setCorrelation] = useState('');
  const [since, setSince] = useState('');
  const [until, setUntil] = useState('');
  const [clientSearch, setClientSearch] = useState('');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerId, setDrawerId] = useState<string | null>(null);

  const page = events.page;
  const query = events.query;
  const pagination = pageWindow(page);
  const filteredEvents = useMemo(() => (page?.events ?? []).filter((event) => {
    const text = clientSearch.trim().toLowerCase();
    return !text || [event.event_id, event.message, event.service, event.category, event.error_type ?? ''].some((part) => part.toLowerCase().includes(text));
  }), [page, clientSearch]);
  const selected: OperationalEvent | undefined = page?.events.find((event) => event.event_id === selectedId) ?? page?.events[0];
  const drawerEvent = page?.events.find((event) => event.event_id === drawerId);
  const filtersApplied = Boolean(query.severity || query.service || query.category || query.correlation_id || query.since || query.until);

  const applyFilters = () => {
    const next: DiagnosticsQuery = { limit: query.limit, offset: 0 };
    if (severity) next.severity = severity;
    if (service) next.service = service;
    if (category) next.category = category;
    if (correlation.trim()) next.correlation_id = correlation.trim();
    const from = toIso(since); const to = toIso(until);
    if (from) next.since = from;
    if (to) next.until = to;
    onSetFilters(next);
  };
  const resetFilters = () => {
    setSeverity(''); setService(''); setCategory(''); setCorrelation(''); setSince(''); setUntil(''); setClientSearch('');
    onSetFilters({ limit: query.limit, offset: 0 });
  };

  return (
    <div className="space-y-5" dir="rtl">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div><h2 className="text-[20px] font-extrabold text-text-main">{mode === 'errors' ? 'خطاهای عملیاتی سامانه' : 'گزارش فنی و رخدادهای عملیاتی'}</h2><p className="text-[13px] text-text-secondary">رخدادهای واقعی در بافر تشخیصی Backend؛ فیلتر و صفحه‌بندی از API</p></div>
        <button type="button" onClick={onRefresh} disabled={isRefreshing} className="h-9 px-3.5 rounded-xl border border-border-hairline bg-surface-card hover:bg-surface hover:border-primary/30 hover:text-primary focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary text-[12px] font-bold disabled:opacity-60 disabled:pointer-events-none inline-flex items-center gap-1.5 transition-colors"><span className={`material-symbols-outlined text-[16px] ${isRefreshing ? 'animate-spin' : ''}`}>refresh</span>به‌روزرسانی</button>
      </div>

      <section className="bg-surface-card rounded-2xl border border-border-hairline p-4 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 shadow-xs">
        <select aria-label="فیلتر شدت" value={severity} onChange={(event) => setSeverity(event.target.value as OperationalSeverity | '')} className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px] focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"><option value="">همه سطوح شدت</option>{SEVERITIES.map((item) => <option key={item} value={item}>{severityLabelFa(item)}</option>)}</select>
        <select aria-label="فیلتر سرویس" value={service} onChange={(event) => setService(event.target.value as OperationalService | '')} className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px] focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"><option value="">همه سرویس‌ها</option>{SERVICES.map((item) => <option key={item} value={item}>{eventServiceLabelFa(item)}</option>)}</select>
        <select aria-label="فیلتر دسته‌بندی" value={category} onChange={(event) => setCategory(event.target.value as OperationalCategory | '')} className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px] focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15"><option value="">همه دسته‌بندی‌ها</option>{CATEGORIES.map((item) => <option key={item} value={item}>{categoryLabelFa(item)}</option>)}</select>
        <select aria-label="وضعیت رسیدگی" disabled className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12.5px] text-text-muted disabled:opacity-60 disabled:cursor-not-allowed"><option>وضعیت رسیدگی در Backend موجود نیست</option></select>
        <input aria-label="شناسه همبستگی" value={correlation} onChange={(event) => setCorrelation(event.target.value)} onKeyDown={(event) => { if (event.key === 'Enter') applyFilters(); }} placeholder="شناسه همبستگی (Correlation ID)" dir="ltr" className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12px] focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15" />
        <label className="text-[11px] text-text-muted">از زمان<input type="datetime-local" value={since} onChange={(event) => setSince(event.target.value)} className="w-full h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12px] focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15" /></label>
        <label className="text-[11px] text-text-muted">تا زمان<input type="datetime-local" value={until} onChange={(event) => setUntil(event.target.value)} className="w-full h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12px] focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15" /></label>
        <div className="flex gap-2"><button type="button" onClick={applyFilters} className="h-9 px-4 rounded-xl bg-primary hover:bg-primary-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary text-white text-[12.5px] font-bold transition-colors">اعمال فیلتر</button><button type="button" onClick={resetFilters} disabled={!filtersApplied && !severity && !service && !category && !correlation && !since && !until} className="h-9 px-3 rounded-xl border border-border-hairline bg-surface hover:bg-surface-card hover:border-primary/30 hover:text-primary focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary text-[12px] font-bold disabled:opacity-50 disabled:pointer-events-none transition-colors">پاک‌کردن</button></div>
      </section>

      {events.status === 'error' && <div role="alert" className="rounded-2xl border border-error/30 bg-[#FEF2F2] p-5 flex items-center justify-between gap-3"><p className="text-[13px] text-error">{ERROR_TEXT[events.error ?? 'service'] ?? ERROR_TEXT.service}</p><button type="button" onClick={onRefresh} className="font-bold text-[12px] text-error hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-error">تلاش دوباره</button></div>}
      {events.status === 'loading' && !page && <div className="bg-surface-card rounded-2xl border border-border-hairline p-6 space-y-3" aria-busy="true">{[0, 1, 2, 3, 4].map((item) => <div key={item} className="h-10 rounded-lg bg-surface animate-pulse" />)}</div>}

      {page && mode === 'errors' && <section className="bg-surface-card rounded-2xl border border-border-hairline shadow-sm overflow-hidden">
        <div className="p-4 border-b border-border-hairline flex items-center justify-between gap-3"><div><h3 className="text-[15px] font-bold text-text-main">رخدادهای ثبت‌شده ({faDigits(page.total)})</h3><p className="text-[11.5px] text-text-muted">وضعیت فعال/حل‌شده و تغییر چرخه رسیدگی از API ارائه نمی‌شود.</p></div><input value={clientSearch} onChange={(event) => setClientSearch(event.target.value)} placeholder="جستجو در صفحه فعلی" className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12px] focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/15" /></div>
        <EventTable events={filteredEvents} onSelect={(id) => { setSelectedId(id); setDrawerId(id); }} selectedId={selected?.event_id ?? null} />
        <Pagination page={page} pagination={pagination} onSetPage={onSetPage} />
      </section>}

      {page && mode === 'events' && <>
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
          <section className="lg:col-span-6 bg-surface-card rounded-2xl border border-border-hairline shadow-xs overflow-hidden flex flex-col">
            <div className="p-4 border-b border-border-hairline"><h3 className="text-[14.5px] font-bold text-text-main">رخدادهای عملیاتی ({faDigits(page.total)})</h3><p className="text-[11.5px] text-text-muted">جدیدترین رخدادهای موجود در بافر Backend</p></div>
            <div className="divide-y divide-border-hairline">{filteredEvents.map((event) => <button key={event.event_id} type="button" onClick={() => setSelectedId(event.event_id)} className={`w-full text-right p-4 hover:bg-surface/60 ${selected?.event_id === event.event_id ? 'bg-primary-light/30' : ''}`}><div className="flex items-center justify-between gap-2 mb-1"><span className="font-mono text-[11px] text-primary" dir="ltr">{event.event_id}</span><span className={`px-2 py-0.5 rounded-full text-[11px] font-bold ${severityBadgeClass(event.severity)}`}>{severityLabelFa(event.severity)}</span></div><p className="text-[13px] font-bold text-text-main" dir="ltr">{event.message}</p><div className="flex justify-between gap-2 mt-1 text-[11px] text-text-secondary"><span>{eventServiceLabelFa(event.service)} · {categoryLabelFa(event.category)}</span><time>{formatTimestamp(event.timestamp)}</time></div></button>)}{filteredEvents.length === 0 && <p className="text-center text-text-muted py-12">رخدادی با این فیلترها نیست.</p>}</div>
            <Pagination page={page} pagination={pagination} onSetPage={onSetPage} />
          </section>
          <section className="lg:col-span-6 bg-surface-card rounded-2xl border border-border-hairline shadow-xs p-5 space-y-4">
            {selected ? <><div className="flex items-start justify-between gap-3 pb-3 border-b border-border-hairline"><div><span className="font-mono text-[11.5px] font-bold text-primary" dir="ltr">{selected.event_id}</span><h3 className="text-[15px] font-extrabold text-text-main mt-0.5" dir="ltr">{selected.message}</h3><p className="text-[12px] text-text-muted mt-0.5">{eventServiceLabelFa(selected.service)} · {formatTimestamp(selected.timestamp)}</p></div><span className={`px-2.5 py-1 rounded-full text-[11px] font-bold ${severityBadgeClass(selected.severity)}`}>{severityLabelFa(selected.severity)}</span></div><div className="grid grid-cols-2 gap-3 text-[12px]">{detailField('دسته‌بندی', categoryLabelFa(selected.category))}{detailField('کد HTTP', selected.http_status === null ? '—' : faDigits(selected.http_status))}{detailField('نوع خطا', selected.error_type ?? '—')}{detailField('اثر انگشت همبستگی', selected.correlation_fingerprint ?? '—', true)}</div><div className="bg-surface rounded-xl p-4 text-[12px]"><p className="font-bold text-text-main mb-1">وضعیت رسیدگی</p><p className="text-text-secondary">API برای رخدادها وضعیت چرخه یا عملیات پیگیری ارائه نمی‌کند.</p></div><pre dir="ltr" className="bg-[#1E1E24] text-sky-300 p-4 rounded-xl text-[11px] font-mono overflow-x-auto leading-relaxed">{JSON.stringify(selected, null, 2)}</pre></> : <p className="text-center text-text-muted py-12">یک رخداد را برای بازرسی انتخاب کنید.</p>}
          </section>
        </div>
        <section className="bg-surface-card rounded-2xl border border-border-hairline shadow-sm overflow-hidden"><div className="p-4 sm:p-5 border-b border-border-hairline flex flex-col sm:flex-row sm:items-center justify-between gap-3"><div><h3 className="text-[15px] font-bold text-text-main">رخدادهای ممیزی ثبت‌شده ({faDigits(page.total)})</h3><p className="text-[12px] text-text-muted">فقط فیلدهای مجاز پاسخ diagnostics؛ log payload خام در دسترس نیست.</p></div><input value={clientSearch} onChange={(event) => setClientSearch(event.target.value)} placeholder="جستجو در صفحه فعلی" className="h-9 px-3 rounded-xl border border-border-hairline bg-surface text-[12px]" /></div><EventTable events={filteredEvents} onSelect={(id) => { setSelectedId(id); setDrawerId(id); }} selectedId={selected?.event_id ?? null} /><Pagination page={page} pagination={pagination} onSetPage={onSetPage} /></section>
      </>}

      {drawerEvent && <EventDrawer event={drawerEvent} onClose={() => setDrawerId(null)} />}
    </div>
  );
};

function EventTable({ events, onSelect, selectedId }: { events: OperationalEvent[]; onSelect: (id: string) => void; selectedId: string | null }) {
  return <div className="overflow-x-auto"><table className="w-full min-w-[900px] text-right border-collapse text-[12px]"><thead><tr className="bg-surface/75 border-b border-border-hairline text-text-secondary"><th className="py-3 px-3">زمان</th><th className="py-3 px-3">سرویس</th><th className="py-3 px-3">دسته‌بندی</th><th className="py-3 px-3 text-center">شدت</th><th className="py-3 px-3">پیام</th><th className="py-3 px-3 text-center">HTTP</th><th className="py-3 px-3">نوع خطا</th><th className="py-3 px-3">اثر انگشت همبستگی</th></tr></thead><tbody className="divide-y divide-border-hairline">{events.length ? events.map((event) => <tr key={event.event_id} onClick={() => onSelect(event.event_id)} className={`hover:bg-surface/60 cursor-pointer ${selectedId === event.event_id ? 'bg-primary-light/30' : ''}`}><td className="py-3 px-3 whitespace-nowrap">{formatTimestamp(event.timestamp)}</td><td className="py-3 px-3">{eventServiceLabelFa(event.service)}</td><td className="py-3 px-3">{categoryLabelFa(event.category)}</td><td className="py-3 px-3 text-center"><span className={`px-2 py-0.5 rounded-full text-[11px] font-bold ${severityBadgeClass(event.severity)}`}>{severityLabelFa(event.severity)}</span></td><td className="py-3 px-3" dir="ltr">{event.message}</td><td className="py-3 px-3 text-center">{event.http_status === null ? '—' : faDigits(event.http_status)}</td><td className="py-3 px-3 font-mono" dir="ltr">{event.error_type ?? '—'}</td><td className="py-3 px-3 font-mono" dir="ltr">{event.correlation_fingerprint ?? '—'}</td></tr>) : <tr><td colSpan={8} className="py-12 text-center text-text-muted">رخدادی با فیلترهای انتخاب‌شده در این صفحه نیست.</td></tr>}</tbody></table></div>;
}

function Pagination({ page, pagination, onSetPage }: { page: NonNullable<EventsSlice['page']>; pagination: ReturnType<typeof pageWindow>; onSetPage: (offset: number) => void }) {
  return <div className="p-4 border-t border-border-hairline flex items-center justify-between gap-3 text-[12px]"><span className="text-text-secondary">نمایش {faDigits(pagination.from)} تا {faDigits(pagination.to)} از {faDigits(pagination.total)} رخداد منطبق</span><div className="flex gap-2"><button type="button" onClick={() => onSetPage(Math.max(0, page.offset - page.limit))} disabled={!pagination.hasPrevious} className="h-8 px-3 rounded-lg border border-border-hairline bg-surface font-bold disabled:opacity-40">قبلی</button><button type="button" onClick={() => onSetPage(page.offset + page.limit)} disabled={!pagination.hasNext} className="h-8 px-3 rounded-lg border border-border-hairline bg-surface font-bold disabled:opacity-40">بعدی</button></div></div>;
}

function detailField(label: string, value: string, ltr = false) { return <div className="bg-surface p-3 rounded-xl border border-border-hairline"><span className="text-text-muted block">{label}</span><span className="font-mono font-bold text-text-main break-all" dir={ltr ? 'ltr' : undefined}>{value}</span></div>; }

function EventDrawer({ event, onClose }: { event: OperationalEvent; onClose: () => void }) {
  return <div className="fixed inset-0 z-50 bg-black/45 backdrop-blur-[2px] flex justify-end" role="presentation" onClick={onClose}><section role="dialog" aria-modal="true" aria-label="جزئیات رخداد" className="w-full max-w-xl bg-surface-card h-full shadow-2xl border-r border-border-hairline flex flex-col overflow-hidden" onClick={(click) => click.stopPropagation()}><div className="p-5 border-b border-border-hairline flex items-center justify-between bg-surface/70"><div><span className="font-mono text-[11px] text-primary" dir="ltr">{event.event_id}</span><h3 className="text-[16px] font-extrabold text-text-main mt-0.5">جزئیات رخداد</h3></div><button type="button" aria-label="بستن" onClick={onClose} className="w-8 h-8 rounded-lg hover:bg-surface flex items-center justify-center"><span className="material-symbols-outlined text-[20px]">close</span></button></div><div className="flex-1 overflow-y-auto p-5 space-y-4"><div className="grid grid-cols-2 gap-3 text-[12px]">{detailField('سرویس', eventServiceLabelFa(event.service))}{detailField('زمان', formatTimestamp(event.timestamp))}{detailField('شدت', severityLabelFa(event.severity))}{detailField('دسته‌بندی', categoryLabelFa(event.category))}{detailField('کد HTTP', event.http_status === null ? '—' : String(event.http_status))}{detailField('نوع خطا', event.error_type ?? '—')}{detailField('اثر انگشت همبستگی', event.correlation_fingerprint ?? '—', true)}</div><p className="text-[13px] text-text-main" dir="ltr">{event.message}</p><pre dir="ltr" className="bg-[#1E1E24] text-emerald-300 p-4 rounded-xl text-[11.5px] font-mono overflow-x-auto leading-relaxed">{JSON.stringify(event, null, 2)}</pre><p className="text-[11px] text-text-muted">این جزئیات فقط داده‌های endpoint diagnostics هستند و payload خام log نیستند.</p></div></section></div>;
}
