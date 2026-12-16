import React from 'react';
import type { TechnicalServiceKey } from '../../services/technical';
import type { EventsSlice, HealthSlice } from '../../lib/technicalOps';
import {
  buildServiceCards,
  categoryLabelFa,
  eventServiceLabelFa,
  faDigits,
  formatTimestamp,
  severityBadgeClass,
  severityLabelFa,
  statusBadgeClass,
  statusDotClass,
  statusLabelFa,
} from '../../lib/technicalOps';

interface TechOpsOverviewProps {
  health: HealthSlice;
  events: EventsSlice;
  onSelectService: (key: TechnicalServiceKey) => void;
  onSelectErrors: () => void;
  onRefresh: () => void;
  isRefreshing: boolean;
}

export const TechOpsOverview: React.FC<TechOpsOverviewProps> = ({
  health,
  events,
  onSelectService,
  onSelectErrors,
  onRefresh,
  isRefreshing,
}) => {
  const cards = buildServiceCards(health.data);
  const overall = health.data?.status;
  const banner = overall === 'healthy'
    ? { tone: 'bg-success-light/85 border-success/30', icon: 'check_circle', color: 'text-success', title: 'وضعیت بررسی فعلی سالم است', description: 'این نتیجه از بررسی زنده بک‌اند به دست آمده است.' }
    : overall === 'degraded'
      ? { tone: 'bg-[#FFF8EB] border-warning/35', icon: 'warning', color: 'text-warning', title: 'در بررسی فعلی اختلال یا کندی گزارش شده است', description: 'وضعیت هر بررسی در کارت‌های سرویس نمایش داده شده است.' }
      : overall === 'unhealthy'
        ? { tone: 'bg-[#FEF2F2] border-error/30', icon: 'gpp_bad', color: 'text-error', title: 'بررسی فعلی وضعیت ناسالم گزارش کرده است', description: 'جزئیات قابل ارائه بک‌اند در ماتریس سرویس‌ها موجود است.' }
        : { tone: 'bg-surface-card border-border-hairline', icon: 'monitor_heart', color: 'text-text-muted', title: 'وضعیت زنده در دسترس نیست', description: 'برای دریافت snapshot واقعی، وضعیت را به‌روزرسانی کنید.' };

  const unavailable = 'از API فعلی ارائه نمی‌شود';
  const eventPage = events.page;

  return (
    <div className="space-y-6" dir="rtl">
      <div className={`rounded-2xl border p-4 sm:p-5 flex items-start gap-3.5 ${banner.tone}`}>
        <span className={`material-symbols-outlined text-[26px] shrink-0 mt-0.5 ${banner.color}`}>{banner.icon}</span>
        <div className="flex-1 min-w-0">
          <h2 className="text-[15.5px] font-extrabold text-text-main mb-1">{banner.title}</h2>
          <p className="text-[13px] text-text-secondary leading-relaxed">{banner.description}</p>
          {health.data && <p className="text-[11.5px] text-text-muted mt-2">آخرین بررسی: {formatTimestamp(health.data.checked_at)} · مدت بررسی: {faDigits(health.data.duration_ms.toFixed(0))} میلی‌ثانیه</p>}
          {health.status === 'error' && <p role="alert" className="text-[12px] text-error mt-2">دریافت وضعیت بک‌اند ناموفق بود. داده زنده‌ای برای نمایش نداریم.</p>}
        </div>
        <button type="button" onClick={onRefresh} disabled={isRefreshing} className="shrink-0 h-9 px-3.5 rounded-xl border border-border-hairline bg-surface-card hover:bg-surface hover:border-primary/30 hover:text-primary focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary text-[12px] font-bold disabled:opacity-60 disabled:pointer-events-none inline-flex items-center gap-1.5 transition-colors">
          <span className={`material-symbols-outlined text-[16px] ${isRefreshing ? 'animate-spin' : ''}`}>refresh</span>به‌روزرسانی
        </button>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        <KpiCard title="مدت بررسی سلامت فعلی" value={health.data ? `${faDigits(health.data.duration_ms.toFixed(0))} ms` : '—'} note="مدت یک snapshot؛ میانگین تاریخی نیست" />
        <KpiCard title="آپتایم ۳۰ روزه" value="—" note={unavailable} />
        <KpiCard title="خطاهای فعال / باز" value="—" note="بک‌اند وضعیت چرخه خطا ندارد" />
        <KpiCard title="رخدادهای منطبق با فیلتر" value={eventPage ? faDigits(eventPage.total) : '—'} note={eventPage ? 'شمارش صفحه‌بندی‌شده API' : events.status === 'error' ? 'دریافت رخداد ناموفق' : 'در انتظار داده واقعی'} />
      </div>

      <section>
        <div className="flex items-center justify-between mb-3">
          <h3 className="text-[16px] font-bold text-text-main">نمای لحظه‌ای سلامت سرویس‌ها</h3>
          <button type="button" onClick={onRefresh} disabled={isRefreshing} className="text-[12.5px] font-bold text-primary hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary disabled:opacity-50 disabled:pointer-events-none">بررسی دوباره</button>
        </div>
        {health.status === 'loading' && !health.data ? <LoadingCards /> : health.data ? (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            {cards.map(({ key, descriptor, health: item }) => (
              <button key={key} type="button" onClick={() => onSelectService(key)} className="text-right bg-surface-card rounded-2xl border border-border-hairline hover:border-primary/40 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary p-5 shadow-xs hover:shadow-md transition-all flex flex-col gap-4">
                <div className="w-full flex items-start justify-between gap-3">
                  <div className="flex items-center gap-3"><span className="w-11 h-11 rounded-xl bg-surface border border-border-hairline flex items-center justify-center"><span className="material-symbols-outlined text-[22px]">{descriptor.icon}</span></span><span><span className="block text-[15px] font-extrabold text-text-main" dir="ltr">{descriptor.name}</span><span className="text-[12px] text-text-secondary">{descriptor.faTitle}</span></span></div>
                  <span className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-[11.5px] font-bold ${statusBadgeClass(item.status)}`}><span className={`w-1.5 h-1.5 rounded-full ${statusDotClass(item.status)}`} />{statusLabelFa(item.status)}</span>
                </div>
                <p className="text-[12.5px] text-text-secondary leading-relaxed">{descriptor.description}</p>
                <div className="grid grid-cols-2 gap-2 pt-3 border-t border-border-hairline text-[11.5px]"><span><span className="text-text-muted block">زمان پاسخ بررسی</span><b className="text-text-main">{item.latency_ms === null ? unavailable : `${faDigits(item.latency_ms.toFixed(1))} ms`}</b></span><span><span className="text-text-muted block">کد تشخیصی</span><b className="font-mono text-text-main" dir="ltr">{item.detail ?? '—'}</b></span></div>
              </button>
            ))}
          </div>
        ) : <EmptyState text="اطلاعات سرویس‌ها از بک‌اند دریافت نشده است." />}
      </section>

      <section className="bg-surface-card rounded-2xl border border-border-hairline shadow-xs overflow-hidden">
        <div className="p-4 sm:p-5 border-b border-border-hairline flex items-center justify-between gap-3"><div><h3 className="text-[15px] font-bold text-text-main">رخدادهای عملیاتی اخیر</h3><p className="text-[12px] text-text-muted">داده‌های واقعی endpoint تشخیصی؛ بدون وضعیت رسیدگی یا لاگ خام</p></div><button type="button" onClick={onSelectErrors} className="text-[12px] font-bold text-primary hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary whitespace-nowrap">مشاهده رخدادها</button></div>
        {events.status === 'loading' && !eventPage ? <div className="p-5 text-sm text-text-muted">در حال دریافت رخدادها…</div> : events.status === 'error' ? <div role="alert" className="p-5 text-sm text-error">دریافت رخدادهای عملیاتی ممکن نشد.</div> : eventPage?.events.length ? <div className="divide-y divide-border-hairline">{eventPage.events.slice(0, 5).map((event) => <button key={event.event_id} type="button" onClick={onSelectErrors} className="w-full text-right p-4 hover:bg-surface/60 flex flex-wrap items-center gap-3"><span className={`px-2 py-0.5 rounded-full text-[11px] font-bold ${severityBadgeClass(event.severity)}`}>{severityLabelFa(event.severity)}</span><span className="font-mono text-[11px] text-text-muted" dir="ltr">{formatTimestamp(event.timestamp)}</span><span className="font-semibold text-text-main">{eventServiceLabelFa(event.service)}</span><span className="text-text-secondary">{categoryLabelFa(event.category)}</span><span className="text-text-main truncate flex-1" dir="ltr">{event.message}</span></button>)}</div> : <EmptyState text="رخدادی برای نمایش در بافر فعلی بک‌اند موجود نیست." />}
      </section>
    </div>
  );
};

const KpiCard: React.FC<{ title: string; value: string; note: string }> = ({ title, value, note }) => (
  <div className="bg-surface-card rounded-2xl border border-border-hairline p-4 shadow-xs min-h-28"><div className="flex items-center justify-between gap-2 mb-3"><span className="text-[12px] font-medium text-text-muted">{title}</span><span className="material-symbols-outlined text-[18px] text-text-muted">analytics</span></div><p className="text-[22px] font-extrabold text-text-main tabular-nums" dir="auto">{value}</p><p className="text-[10.5px] text-text-muted mt-1">{note}</p></div>
);

const LoadingCards = () => <div className="grid grid-cols-1 md:grid-cols-2 gap-4" aria-busy="true">{[0, 1, 2, 3].map((index) => <div key={index} className="h-36 rounded-2xl border border-border-hairline bg-surface-card animate-pulse" />)}</div>;
const EmptyState: React.FC<{ text: string }> = ({ text }) => <p className="p-8 text-center text-[13px] text-text-muted">{text}</p>;
