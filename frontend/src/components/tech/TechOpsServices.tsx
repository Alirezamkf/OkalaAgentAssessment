import React from 'react';
import type { TechnicalServiceKey } from '../../services/technical';
import type { EventsSlice, HealthSlice } from '../../lib/technicalOps';
import {
  buildServiceCards,
  eventServiceLabelFa,
  faDigits,
  formatTimestamp,
  severityBadgeClass,
  severityLabelFa,
  statusBadgeClass,
  statusDotClass,
  statusLabelFa,
} from '../../lib/technicalOps';

interface TechOpsServicesProps {
  health: HealthSlice;
  events: EventsSlice;
  selectedServiceKey: TechnicalServiceKey;
  onSelectService: (key: TechnicalServiceKey) => void;
  onRefresh: () => void;
  isRefreshing: boolean;
}

const UNAVAILABLE = 'در API فعلی موجود نیست';

export const TechOpsServices: React.FC<TechOpsServicesProps> = ({ health, events, selectedServiceKey, onSelectService, onRefresh, isRefreshing }) => {
  const cards = buildServiceCards(health.data);
  const selected = cards.find((card) => card.key === selectedServiceKey) ?? cards[0];
  const eventService = selected?.key === 'agent_connection' ? null : selected?.key;
  const relatedEvents = events.page?.events.filter((event) => eventService !== null && event.service === eventService) ?? [];

  if (health.status === 'error') return <div role="alert" className="rounded-2xl border border-error/30 bg-[#FEF2F2] p-5 text-sm text-error">دریافت وضعیت زنده سرویس‌ها ناموفق بود. داده‌ای برای نمایش نداریم.</div>;
  if (health.status === 'loading' && !health.data) return <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3" aria-busy="true">{[0, 1, 2, 3].map((item) => <div key={item} className="h-20 rounded-2xl border border-border-hairline bg-surface-card animate-pulse" />)}</div>;
  if (!selected) return <p className="p-8 text-center text-text-muted">وضعیت سرویس‌ها از بک‌اند دریافت نشده است.</p>;

  return (
    <div className="space-y-6" dir="rtl">
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
        {cards.map(({ key, descriptor, health: item }) => <button key={key} type="button" onClick={() => onSelectService(key)} className={`p-4 rounded-2xl border text-right transition-all focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary flex items-center justify-between gap-2 ${key === selected.key ? 'bg-primary-light/50 border-primary ring-2 ring-primary/15 shadow-sm' : 'bg-surface-card/75 border-border-hairline hover:bg-surface-card hover:border-primary/30'}`}><span className="min-w-0"><span className="block text-[13.5px] font-extrabold text-text-main truncate" dir="ltr">{descriptor.name}</span><span className="text-[11.5px] text-text-muted truncate">{descriptor.faTitle}</span></span><span className={`w-2.5 h-2.5 rounded-full shrink-0 ${statusDotClass(item.status)}`} /></button>)}
      </div>

      <section className="bg-surface-card rounded-2xl border border-border-hairline shadow-sm p-5 sm:p-6 space-y-6">
        <div className="flex flex-col md:flex-row md:items-center justify-between gap-4 pb-5 border-b border-border-hairline">
          <div className="flex items-start gap-3.5"><div className="w-12 h-12 rounded-2xl bg-primary-light text-primary flex items-center justify-center shrink-0"><span className="material-symbols-outlined text-[26px]">{selected.descriptor.icon}</span></div><div><div className="flex flex-wrap items-center gap-2.5"><h2 className="text-[18px] font-extrabold text-text-main" dir="ltr">{selected.descriptor.name}</h2><span className="px-2.5 py-0.5 rounded-md bg-surface border border-border-hairline text-[11.5px] font-semibold text-text-secondary">Version: {UNAVAILABLE}</span><span className={`px-2.5 py-0.5 rounded-full text-[11.5px] font-bold ${statusBadgeClass(selected.health.status)}`}>{statusLabelFa(selected.health.status)}</span></div><p className="text-[13px] text-text-secondary mt-1">{selected.descriptor.description}</p></div></div>
          <div className="bg-surface rounded-xl px-4 py-2.5 border border-border-hairline text-[12px] shrink-0"><span className="text-text-muted block">آخرین بررسی زنده</span><span className="font-mono font-bold text-text-main">{formatTimestamp(health.data?.checked_at ?? null)}</span></div>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
          <Metric title="وضعیت بررسی" value={statusLabelFa(selected.health.status)} />
          <Metric title="زمان پاسخ آخرین بررسی" value={selected.health.latency_ms === null ? UNAVAILABLE : `${faDigits(selected.health.latency_ms.toFixed(1))} ms`} />
          <Metric title="کد تشخیصی بک‌اند" value={selected.health.detail ?? '—'} code />
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          <div className="space-y-3"><h3 className="text-[14.5px] font-bold text-text-main">وابستگی‌های سرویس</h3><div className="bg-surface rounded-xl p-4 border border-border-hairline text-[12px] text-text-secondary"><p className="font-bold text-text-main mb-1">نقشه وابستگی در دسترس نیست</p><p>رابط سلامت چهار بررسی مستقل را برمی‌گرداند و رابطه وابستگی، وضعیت نمونه‌های اجرا یا سلامت سرویس‌های وابسته را ارائه نمی‌کند.</p></div></div>
          <div className="space-y-3"><h3 className="text-[14.5px] font-bold text-text-main">رخدادهای اخیر سرویس</h3>{events.status === 'error' ? <p role="alert" className="bg-[#FEF2F2] rounded-xl p-4 text-[12px] text-error">دریافت رخدادها ناموفق بود.</p> : events.status === 'loading' && !events.page ? <p className="p-4 text-[12px] text-text-muted">در حال دریافت رخدادها…</p> : relatedEvents.length ? <div className="space-y-3">{relatedEvents.slice(0, 5).map((event) => <article key={event.event_id} className="bg-surface rounded-xl p-4 border border-border-hairline space-y-2"><div className="flex items-center justify-between gap-2"><span className={`px-2 py-0.5 rounded font-mono text-[11px] font-bold ${severityBadgeClass(event.severity)}`}>{severityLabelFa(event.severity)}</span><time className="text-[11px] font-mono text-text-muted">{formatTimestamp(event.timestamp)}</time></div><p className="text-[13px] font-bold text-text-main" dir="ltr">{event.message}</p><p className="text-[11.5px] text-text-muted">{eventServiceLabelFa(event.service)} · {event.category}</p></article>)}</div> : <div className="bg-surface rounded-xl p-4 border border-border-hairline text-[12px] text-text-secondary">در صفحه فعلی رخدادی برای این سرویس نیست. API تاریخچه مستقل سلامت سرویس را ارائه نمی‌کند.</div>}</div>
        </div>

        <div className="pt-4 border-t border-border-hairline flex flex-wrap items-center justify-between gap-2"><span className="text-[11.5px] text-text-muted">مدت اجرای بررسی: {health.data ? `${faDigits(health.data.duration_ms.toFixed(0))} ms` : '—'} · تعداد نمونه‌های اجرا: {UNAVAILABLE}</span><button type="button" onClick={onRefresh} disabled={isRefreshing} className="h-9 px-3.5 rounded-xl border border-border-hairline bg-surface hover:bg-surface-card hover:border-primary/30 hover:text-primary focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary text-[12px] font-bold text-text-main disabled:opacity-60 disabled:pointer-events-none inline-flex items-center gap-1.5 transition-colors"><span className={`material-symbols-outlined text-[16px] ${isRefreshing ? 'animate-spin' : ''}`}>refresh</span>به‌روزرسانی</button></div>
      </section>
    </div>
  );
};

const Metric: React.FC<{ title: string; value: string; code?: boolean }> = ({ title, value, code }) => <div className="bg-surface rounded-xl p-4 border border-border-hairline"><p className="text-[12px] text-text-muted mb-1">{title}</p><p className={`${code ? 'text-[14px] font-mono break-all' : 'text-[19px] font-extrabold'} text-text-main`} dir={code ? 'ltr' : undefined}>{value}</p></div>;
