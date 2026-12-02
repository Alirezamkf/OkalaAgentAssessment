import React from 'react';
import { useApp } from '../../context/AppContext';
import type { TechServiceId } from '../../types';
import { toFa } from '../../utils/persian';

interface TechOpsOverviewProps {
  onSelectService: (id: TechServiceId) => void;
}

export const TechOpsOverview: React.FC<TechOpsOverviewProps> = ({ onSelectService }) => {
  const { healthPreset, techServices, operationalErrors, technicalLogs, setTechOpsTab } = useApp();

  const bannerConfig =
    healthPreset === 'all-healthy'
      ? {
          bg: 'bg-success-light/85 border-success/30',
          icon: 'check_circle',
          iconColor: 'text-success',
          title: 'تمامی سرویس‌های زیرساخت در وضعیت پایدار و سالم قرار دارند',
          desc: 'تأخیر شبکه، صف پیام‌ها و کلاستر پایگاه داده در محدوده استاندارد عملیاتی هستند.',
        }
      : healthPreset === 'backend-down'
        ? {
            bg: 'bg-[#FEF2F2] border-error/30',
            icon: 'gpp_bad',
            iconColor: 'text-error',
            title: 'هشدار بحرانی: اختلال در دسترسی سرویس Core Backend API',
            desc: 'گیت‌وی مرکزی با خطای 503 مواجه شده است و پایپ‌لاین Agent در وضعیت هشدار قرار دارد.',
          }
        : {
            bg: 'bg-[#FFF8EB] border-warning/35',
            icon: 'warning',
            iconColor: 'text-warning',
            title: 'هشدار عملکردی: تأخیر در پاسخ‌دهی سرویس Agent Service',
            desc: 'سایر سرویس‌های هسته، فرانت‌اند و دیتابیس سالم هستند؛ صف تحلیل هوش مصنوعی ۳۲ پردازش در انتظار دارد.',
          };

  return (
    <div className="space-y-6">
      {/* Status Banner */}
      <div className={`rounded-2xl border p-4 sm:p-5 flex items-start gap-3.5 ${bannerConfig.bg}`}>
        <span className={`material-symbols-outlined text-[26px] shrink-0 mt-0.5 ${bannerConfig.iconColor}`}>
          {bannerConfig.icon}
        </span>
        <div>
          <h2 className="text-[15.5px] font-extrabold text-text-main mb-1">{bannerConfig.title}</h2>
          <p className="text-[13px] text-text-secondary leading-relaxed">{bannerConfig.desc}</p>
        </div>
      </div>

      {/* Sparkline KPI Row */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        <div className="bg-surface-card rounded-2xl border border-border-hairline p-4 shadow-xs">
          <div className="flex items-center justify-between mb-2">
            <span className="text-[12px] font-medium text-text-muted">میانگین پاسخ هسته</span>
            <span className="text-[11px] font-bold text-success bg-success-light px-2 py-0.5 rounded">
              پایدار
            </span>
          </div>
          <p className="text-[22px] font-extrabold text-text-main tabular-nums mb-2">
            {healthPreset === 'backend-down' ? '۵,۰۰۰+ ms' : '۶۸ میلی‌ثانیه'}
          </p>
          <svg className="w-full h-8" viewBox="0 0 120 24" fill="none">
            <path
              d="M2 18 L20 14 L38 16 L56 10 L74 13 L92 8 L118 11"
              stroke="#18A566"
              strokeWidth="2"
              strokeLinecap="round"
            />
          </svg>
        </div>

        <div className="bg-surface-card rounded-2xl border border-border-hairline p-4 shadow-xs">
          <div className="flex items-center justify-between mb-2">
            <span className="text-[12px] font-medium text-text-muted">نرخ آپتایم ۳۰ روزه</span>
            <span className="text-[11px] font-bold text-info bg-info-light px-2 py-0.5 rounded">
              SLA ۹۹.۹٪
            </span>
          </div>
          <p className="text-[22px] font-extrabold text-text-main tabular-nums mb-2">
            {healthPreset === 'backend-down' ? '۹۸.۴۲٪' : '۹۹.۹۴٪'}
          </p>
          <svg className="w-full h-8" viewBox="0 0 120 24" fill="none">
            <path
              d="M2 8 L25 7 L50 8 L75 6 L100 7 L118 6"
              stroke="#1C6ED0"
              strokeWidth="2"
              strokeLinecap="round"
            />
          </svg>
        </div>

        <div className="bg-surface-card rounded-2xl border border-border-hairline p-4 shadow-xs">
          <div className="flex items-center justify-between mb-2">
            <span className="text-[12px] font-medium text-text-muted">خطاهای فعال عملیاتی</span>
            <span className="text-[11px] font-bold text-primary bg-primary-light px-2 py-0.5 rounded">
              نیازمند پایش
            </span>
          </div>
          <p className="text-[22px] font-extrabold text-primary tabular-nums mb-2">
            {toFa(operationalErrors.filter((e) => e.status !== 'رفع‌شده').length)} مورد باز
          </p>
          <svg className="w-full h-8" viewBox="0 0 120 24" fill="none">
            <path
              d="M2 20 L22 18 L44 19 L66 10 L88 14 L118 9"
              stroke="#EC1220"
              strokeWidth="2"
              strokeLinecap="round"
            />
          </svg>
        </div>

        <div className="bg-surface-card rounded-2xl border border-border-hairline p-4 shadow-xs">
          <div className="flex items-center justify-between mb-2">
            <span className="text-[12px] font-medium text-text-muted">لاگ‌های فنی ثبت‌شده</span>
            <span className="text-[11px] font-bold text-text-secondary bg-surface px-2 py-0.5 rounded">
              Anonymized
            </span>
          </div>
          <p className="text-[22px] font-extrabold text-text-main tabular-nums mb-2">
            {toFa(technicalLogs.length)} رویداد اخیر
          </p>
          <svg className="w-full h-8" viewBox="0 0 120 24" fill="none">
            <path
              d="M2 14 L24 11 L48 15 L72 9 L96 12 L118 7"
              stroke="#5A5563"
              strokeWidth="2"
              strokeLinecap="round"
            />
          </svg>
        </div>
      </div>

      {/* Clickable 4 Service Cards */}
      <div>
        <div className="flex items-center justify-between mb-3">
          <h3 className="text-[16px] font-bold text-text-main">
            نمای لحظه‌ای سلامت سرویس‌ها (برای جزئیات کلیک کنید)
          </h3>
          <button
            type="button"
            onClick={() => setTechOpsTab('services')}
            className="text-[12.5px] font-bold text-primary hover:underline"
          >
            مشاهده ماتریس کامل سرویس‌ها
          </button>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {techServices.map((svc) => {
            const badgeTone =
              svc.status === 'healthy'
                ? 'bg-success-light text-success'
                : svc.status === 'warning'
                  ? 'bg-warning-light text-warning'
                  : 'bg-[#FEF2F2] text-error';
            const dotTone =
              svc.status === 'healthy'
                ? 'bg-success'
                : svc.status === 'warning'
                  ? 'bg-warning animate-pulse'
                  : 'bg-error animate-ping';

            return (
              <div
                key={svc.id}
                role="button"
                tabIndex={0}
                onClick={() => onSelectService(svc.id)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') onSelectService(svc.id);
                }}
                className="bg-surface-card rounded-2xl border border-border-hairline hover:border-primary/40 p-5 shadow-xs hover:shadow-md transition-all cursor-pointer flex flex-col justify-between gap-4"
              >
                <div className="flex items-start justify-between gap-3">
                  <div className="flex items-center gap-3">
                    <div className="w-11 h-11 rounded-xl bg-surface border border-border-hairline text-text-main flex items-center justify-center shrink-0">
                      <span className="material-symbols-outlined text-[22px]">{svc.icon}</span>
                    </div>
                    <div>
                      <h4 className="text-[15px] font-extrabold text-text-main" dir="ltr">
                        {svc.name}
                      </h4>
                      <p className="text-[12px] text-text-secondary">{svc.faTitle}</p>
                    </div>
                  </div>

                  <span
                    className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-[11.5px] font-bold whitespace-nowrap ${badgeTone}`}
                  >
                    <span className={`w-1.5 h-1.5 rounded-full ${dotTone}`} />
                    {svc.statusText}
                  </span>
                </div>

                <p className="text-[12.5px] text-text-secondary leading-relaxed">{svc.subtext}</p>

                <div className="grid grid-cols-3 gap-2 pt-3 border-t border-border-hairline text-[11.5px]">
                  <div>
                    <span className="text-text-muted block">{svc.metric1Label}</span>
                    <span className="font-bold text-text-main tabular-nums">{svc.metric1Value}</span>
                  </div>
                  <div>
                    <span className="text-text-muted block">{svc.metric2Label}</span>
                    <span className="font-bold text-text-main tabular-nums">{svc.metric2Value}</span>
                  </div>
                  <div>
                    <span className="text-text-muted block">{svc.metric3Label}</span>
                    <span className="font-bold text-text-main tabular-nums">{svc.metric3Value}</span>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
};
