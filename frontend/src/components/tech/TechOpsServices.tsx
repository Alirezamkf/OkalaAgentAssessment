import React from 'react';
import type { TechnicalServiceKey } from '../../services/technical';
import type { HealthSlice } from '../../lib/technicalOps';
import {
  buildServiceCards,
  describeDetail,
  formatLatency,
  formatTimestamp,
  statusBadgeClass,
  statusBarClass,
  statusDotClass,
  statusLabelFa,
  faDigits,
} from '../../lib/technicalOps';

interface TechOpsServicesProps {
  health: HealthSlice;
  selectedServiceKey: TechnicalServiceKey;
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

export const TechOpsServices: React.FC<TechOpsServicesProps> = ({
  health,
  selectedServiceKey,
  onSelectService,
  onRefresh,
  isRefreshing,
}) => {
  const cards = buildServiceCards(health.data);
  const activeCard = cards.find((c) => c.key === selectedServiceKey) ?? cards[0];

  if (health.status === 'error') {
    return (
      <div className="rounded-2xl border border-error/30 bg-[#FEF2F2] p-5 flex items-start gap-3.5">
        <span className="material-symbols-outlined text-[24px] text-error shrink-0 mt-0.5">
          cloud_off
        </span>
        <div className="flex-1">
          <h3 className="text-[14.5px] font-extrabold text-text-main mb-1">
            دریافت وضعیت سرویس‌ها ناموفق بود
          </h3>
          <p className="text-[12.5px] text-text-secondary">
            {ERROR_TEXT[health.error ?? 'service'] ?? ERROR_TEXT.service}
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
    );
  }

  if (health.status === 'loading' || !activeCard) {
    return (
      <div className="space-y-4" aria-busy="true">
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
          {[0, 1, 2, 3].map((index) => (
            <div
              key={index}
              className="h-[76px] rounded-2xl border border-border-hairline bg-surface-card animate-pulse"
            />
          ))}
        </div>
        <div className="h-[320px] rounded-2xl border border-border-hairline bg-surface-card animate-pulse" />
      </div>
    );
  }

  const active = activeCard.health;
  const detailText = describeDetail(active.detail);

  return (
    <div className="space-y-6">
      {/* Service Selector Strip */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
        {cards.map(({ key, descriptor, health: serviceHealth }) => {
          const isSelected = key === activeCard.key;
          return (
            <button
              key={key}
              type="button"
              onClick={() => onSelectService(key)}
              className={`p-4 rounded-2xl border text-right transition-all flex items-center justify-between gap-2 ${
                isSelected
                  ? 'bg-surface-card border-primary ring-2 ring-primary/15 shadow-sm'
                  : 'bg-surface-card/75 border-border-hairline hover:bg-surface-card'
              }`}
            >
              <div className="min-w-0">
                <p className="text-[13.5px] font-extrabold text-text-main truncate" dir="ltr">
                  {descriptor.name}
                </p>
                <p className="text-[11.5px] text-text-muted truncate">{descriptor.faTitle}</p>
              </div>
              <span className={`w-2.5 h-2.5 rounded-full shrink-0 ${statusDotClass(serviceHealth.status)}`} />
            </button>
          );
        })}
      </div>

      {/* Selected Service Deep Dive */}
      <section className="bg-surface-card rounded-2xl border border-border-hairline shadow-sm p-5 sm:p-6 space-y-6">
        <div className="flex flex-col md:flex-row md:items-center justify-between gap-4 pb-5 border-b border-border-hairline">
          <div className="flex items-start gap-3.5">
            <div className="w-12 h-12 rounded-2xl bg-primary-light text-primary flex items-center justify-center shrink-0">
              <span className="material-symbols-outlined text-[26px]">
                {activeCard.descriptor.icon}
              </span>
            </div>
            <div>
              <div className="flex flex-wrap items-center gap-2.5">
                <h2 className="text-[18px] font-extrabold text-text-main" dir="ltr">
                  {activeCard.descriptor.name}
                </h2>
                <span
                  className={`px-2.5 py-0.5 rounded-full text-[11.5px] font-bold ${statusBadgeClass(active.status)}`}
                >
                  {statusLabelFa(active.status)}
                </span>
              </div>
              <p className="text-[13px] text-text-secondary mt-1">
                {activeCard.descriptor.description}
              </p>
            </div>
          </div>

          <div className="bg-surface rounded-xl px-4 py-2.5 border border-border-hairline text-[12px] shrink-0">
            <span className="text-text-muted block">زمان آخرین بررسی</span>
            <span className="font-mono font-bold text-text-main">
              {formatTimestamp(health.data?.checked_at ?? null)}
            </span>
          </div>
        </div>

        {/* Reported values only */}
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
          <div className="bg-surface rounded-xl p-4 border border-border-hairline">
            <p className="text-[12px] text-text-muted mb-1">وضعیت</p>
            <p className="text-[19px] font-extrabold text-text-main">
              {statusLabelFa(active.status)}
            </p>
          </div>
          <div className="bg-surface rounded-xl p-4 border border-border-hairline">
            <p className="text-[12px] text-text-muted mb-1">زمان پاسخ</p>
            <p className="text-[19px] font-extrabold text-text-main tabular-nums">
              {formatLatency(active.latency_ms)}
            </p>
          </div>
          <div className="bg-surface rounded-xl p-4 border border-border-hairline">
            <p className="text-[12px] text-text-muted mb-1">کد تشخیصی</p>
            <p className="text-[15px] font-mono font-bold text-text-main break-all" dir="ltr">
              {active.detail ?? '—'}
            </p>
          </div>
        </div>

        {detailText && (
          <div className="bg-surface rounded-xl p-4 border border-border-hairline text-[12.5px] text-text-secondary">
            {detailText}
          </div>
        )}

        {/* Latency bar, only when the Backend measured one */}
        {active.latency_ms !== null && (
          <div className="space-y-2">
            <div className="flex items-center justify-between text-[12px]">
              <span className="font-bold text-text-main">زمان پاسخ اندازه‌گیری‌شده</span>
              <span className="font-mono text-text-muted">{formatLatency(active.latency_ms)}</span>
            </div>
            <div className="h-2 rounded-full bg-white overflow-hidden border border-border-hairline">
              <div
                className={`h-full rounded-full ${statusBarClass(active.status)}`}
                style={{ width: `${Math.min(100, Math.max(4, active.latency_ms / 20))}%` }}
              />
            </div>
            <p className="text-[11px] text-text-muted">
              آستانه‌های هشدار توسط Backend تعیین می‌شوند؛ مقدار بالاتر از آستانه وضعیت را هشدار می‌کند.
            </p>
          </div>
        )}

        <div className="pt-4 border-t border-border-hairline flex flex-wrap items-center justify-between gap-2">
          <span className="text-[11.5px] text-text-muted">
            مدت کل اجرای آخرین بررسی: {faDigits(health.data ? health.data.duration_ms.toFixed(0) : '۰')} میلی‌ثانیه
          </span>
          <button
            type="button"
            onClick={onRefresh}
            disabled={isRefreshing}
            className="h-9 px-3.5 rounded-xl border border-border-hairline bg-surface hover:bg-surface-card text-[12px] font-bold text-text-main disabled:opacity-60 inline-flex items-center gap-1.5"
          >
            <span className={`material-symbols-outlined text-[16px] ${isRefreshing ? 'animate-spin' : ''}`}>
              refresh
            </span>
            <span>به‌روزرسانی</span>
          </button>
        </div>
      </section>
    </div>
  );
};
