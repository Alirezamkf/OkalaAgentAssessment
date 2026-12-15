import React from 'react';
import type { TechnicalServiceKey } from '../../services/technical';
import type { HealthSlice, EventsSlice } from '../../lib/technicalOps';
import {
  buildOverviewBanner,
  buildServiceCards,
  describeDetail,
  faDigits,
  formatLatency,
  formatTimestamp,
  statusBadgeClass,
  statusDotClass,
  statusLabelFa,
} from '../../lib/technicalOps';

interface TechOpsOverviewProps {
  health: HealthSlice;
  events: EventsSlice;
  onSelectService: (key: TechnicalServiceKey) => void;
  onRefresh: () => void;
  isRefreshing: boolean;
}

const ERROR_TEXT: Record<string, string> = {
  unauthorized: 'نشست شما معتبر نیست. لطفاً دوباره وارد شوید.',
  forbidden: 'دسترسی به این بخش برای حساب شما مجاز نیست.',
  network: 'ارتباط با سرویس برقرار نشد.',
  service: 'سرویس وضعیت را برنگرداند.',
  'invalid-response': 'پاسخ دریافتی از سرویس معتبر نبود.',
};

export const TechOpsOverview: React.FC<TechOpsOverviewProps> = ({
  health,
  events,
  onSelectService,
  onRefresh,
  isRefreshing,
}) => {
  const banner = buildOverviewBanner(health.data);
  const cards = buildServiceCards(health.data);
  const unhealthyCount = cards.filter((c) => c.health.status !== 'healthy').length;

  return (
    <div className="space-y-6">
      {/* Status Banner */}
      <div className={`rounded-2xl border p-4 sm:p-5 flex items-start gap-3.5 ${banner.bg}`}>
        <span className={`material-symbols-outlined text-[26px] shrink-0 mt-0.5 ${banner.iconColor}`}>
          {banner.icon}
        </span>
        <div className="flex-1 min-w-0">
          <h2 className="text-[15.5px] font-extrabold text-text-main mb-1">{banner.title}</h2>
          <p className="text-[13px] text-text-secondary leading-relaxed">{banner.desc}</p>
          {health.data && (
            <p className="text-[11.5px] text-text-muted mt-2">
              زمان آخرین بررسی موفق: {formatTimestamp(health.data.checked_at)} • مدت اجرای بررسی:{' '}
              {faDigits(health.data.duration_ms.toFixed(0))} میلی‌ثانیه
            </p>
          )}
        </div>
        <button
          type="button"
          onClick={onRefresh}
          disabled={isRefreshing}
          className="shrink-0 h-9 px-3.5 rounded-xl border border-border-hairline bg-surface-card hover:bg-surface text-[12px] font-bold text-text-main disabled:opacity-60 disabled:cursor-not-allowed inline-flex items-center gap-1.5"
        >
          <span className={`material-symbols-outlined text-[16px] ${isRefreshing ? 'animate-spin' : ''}`}>
            refresh
          </span>
          <span>به‌روزرسانی</span>
        </button>
      </div>

      {/* Health failure state */}
      {health.status === 'error' && (
        <div className="rounded-2xl border border-error/30 bg-[#FEF2F2] p-4 sm:p-5 flex items-start gap-3.5">
          <span className="material-symbols-outlined text-[24px] text-error shrink-0 mt-0.5">
            cloud_off
          </span>
          <div>
            <h3 className="text-[14.5px] font-extrabold text-text-main mb-1">
              دریافت وضعیت سلامت ناموفق بود
            </h3>
            <p className="text-[12.5px] text-text-secondary">
              {ERROR_TEXT[health.error ?? 'service'] ?? ERROR_TEXT.service}
            </p>
          </div>
        </div>
      )}

      {/* Initial loading state */}
      {health.status === 'loading' && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4" aria-busy="true">
          {[0, 1, 2, 3].map((index) => (
            <div
              key={index}
              className="bg-surface-card rounded-2xl border border-border-hairline p-5 animate-pulse h-[150px]"
            />
          ))}
        </div>
      )}

      {/* Real, derived summary figures only */}
      {health.data && (
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
          <div className="bg-surface-card rounded-2xl border border-border-hairline p-4 shadow-xs">
            <span className="text-[12px] font-medium text-text-muted block mb-1.5">
              وضعیت کلی سامانه
            </span>
            <div className="flex items-center gap-2">
              <span className={`w-2.5 h-2.5 rounded-full ${statusDotClass(health.data.status)}`} />
              <span className="text-[19px] font-extrabold text-text-main">
                {statusLabelFa(health.data.status)}
              </span>
            </div>
          </div>

          <div className="bg-surface-card rounded-2xl border border-border-hairline p-4 shadow-xs">
            <span className="text-[12px] font-medium text-text-muted block mb-1.5">
              بررسی‌های غیرسالم
            </span>
            <p className="text-[19px] font-extrabold text-text-main tabular-nums">
              {faDigits(unhealthyCount)} از {faDigits(cards.length)}
            </p>
          </div>

          <div className="bg-surface-card rounded-2xl border border-border-hairline p-4 shadow-xs">
            <span className="text-[12px] font-medium text-text-muted block mb-1.5">
              رخدادهای ثبت‌شده در بافر تشخیصی
            </span>
            <p className="text-[19px] font-extrabold text-text-main tabular-nums">
              {events.page
                ? `${faDigits(events.page.total)} رخداد`
                : events.status === 'error'
                  ? 'نامشخص'
                  : 'در حال دریافت…'}
            </p>
          </div>
        </div>
      )}

      {/* Service Cards */}
      {health.data && (
        <div>
          <div className="flex items-center justify-between mb-3">
            <h3 className="text-[16px] font-bold text-text-main">
              وضعیت لحظه‌ای بررسی‌های زیرساخت
            </h3>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            {cards.map(({ key, descriptor, health: serviceHealth }) => {
              const detailText = describeDetail(serviceHealth.detail);
              return (
                <div
                  key={key}
                  role="button"
                  tabIndex={0}
                  onClick={() => onSelectService(key)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') onSelectService(key);
                  }}
                  className="bg-surface-card rounded-2xl border border-border-hairline hover:border-primary/40 p-5 shadow-xs hover:shadow-md transition-all cursor-pointer flex flex-col justify-between gap-4"
                >
                  <div className="flex items-start justify-between gap-3">
                    <div className="flex items-center gap-3">
                      <div className="w-11 h-11 rounded-xl bg-surface border border-border-hairline text-text-main flex items-center justify-center shrink-0">
                        <span className="material-symbols-outlined text-[22px]">
                          {descriptor.icon}
                        </span>
                      </div>
                      <div>
                        <h4 className="text-[15px] font-extrabold text-text-main" dir="ltr">
                          {descriptor.name}
                        </h4>
                        <p className="text-[12px] text-text-secondary">{descriptor.faTitle}</p>
                      </div>
                    </div>

                    <span
                      className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-[11.5px] font-bold whitespace-nowrap ${statusBadgeClass(
                        serviceHealth.status,
                      )}`}
                    >
                      <span className={`w-1.5 h-1.5 rounded-full ${statusDotClass(serviceHealth.status)}`} />
                      {statusLabelFa(serviceHealth.status)}
                    </span>
                  </div>

                  <p className="text-[12.5px] text-text-secondary leading-relaxed">
                    {detailText ?? descriptor.description}
                  </p>

                  <div className="grid grid-cols-2 gap-2 pt-3 border-t border-border-hairline text-[11.5px]">
                    <div>
                      <span className="text-text-muted block">زمان پاسخ</span>
                      <span className="font-bold text-text-main tabular-nums">
                        {formatLatency(serviceHealth.latency_ms)}
                      </span>
                    </div>
                    <div>
                      <span className="text-text-muted block">کد تشخیصی</span>
                      <span className="font-mono font-bold text-text-main" dir="ltr">
                        {serviceHealth.detail ?? '—'}
                      </span>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
};
