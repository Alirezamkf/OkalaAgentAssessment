import React from 'react';
import { useApp } from '../../context/AppContext';
import type { TechServiceId } from '../../types';

interface TechOpsServicesProps {
  selectedServiceId: TechServiceId;
  onSelectService: (id: TechServiceId) => void;
}

export const TechOpsServices: React.FC<TechOpsServicesProps> = ({
  selectedServiceId,
  onSelectService,
}) => {
  const { techServices } = useApp();
  const activeService =
    techServices.find((s) => s.id === selectedServiceId) ?? techServices[0];

  return (
    <div className="space-y-6">
      {/* Service Selector Strip */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
        {techServices.map((svc) => {
          const isSelected = svc.id === activeService.id;
          const dotTone =
            svc.status === 'healthy'
              ? 'bg-success'
              : svc.status === 'warning'
                ? 'bg-warning'
                : 'bg-error';
          return (
            <button
              key={svc.id}
              type="button"
              onClick={() => onSelectService(svc.id)}
              className={`p-4 rounded-2xl border text-right transition-all flex items-center justify-between gap-2 ${
                isSelected
                  ? 'bg-surface-card border-primary ring-2 ring-primary/15 shadow-sm'
                  : 'bg-surface-card/75 border-border-hairline hover:bg-surface-card'
              }`}
            >
              <div className="min-w-0">
                <p className="text-[13.5px] font-extrabold text-text-main truncate" dir="ltr">
                  {svc.name}
                </p>
                <p className="text-[11.5px] text-text-muted truncate">{svc.faTitle}</p>
              </div>
              <span className={`w-2.5 h-2.5 rounded-full shrink-0 ${dotTone}`} />
            </button>
          );
        })}
      </div>

      {/* Selected Service Deep Dive */}
      <section className="bg-surface-card rounded-2xl border border-border-hairline shadow-sm p-5 sm:p-6 space-y-6">
        <div className="flex flex-col md:flex-row md:items-center justify-between gap-4 pb-5 border-b border-border-hairline">
          <div className="flex items-start gap-3.5">
            <div className="w-12 h-12 rounded-2xl bg-primary-light text-primary flex items-center justify-center shrink-0">
              <span className="material-symbols-outlined text-[26px]">{activeService.icon}</span>
            </div>
            <div>
              <div className="flex flex-wrap items-center gap-2.5">
                <h2 className="text-[18px] font-extrabold text-text-main" dir="ltr">
                  {activeService.name}
                </h2>
                <span className="px-2.5 py-0.5 rounded-md bg-surface border border-border-hairline text-[11.5px] font-semibold text-text-secondary">
                  {activeService.version}
                </span>
                <span
                  className={`px-2.5 py-0.5 rounded-full text-[11.5px] font-bold ${
                    activeService.status === 'healthy'
                      ? 'bg-success-light text-success'
                      : activeService.status === 'warning'
                        ? 'bg-warning-light text-warning'
                        : 'bg-[#FEF2F2] text-error'
                  }`}
                >
                  {activeService.statusText}
                </span>
              </div>
              <p className="text-[13px] text-text-secondary mt-1">{activeService.description}</p>
            </div>
          </div>

          <div className="bg-surface rounded-xl px-4 py-2.5 border border-border-hairline text-[12px] shrink-0">
            <span className="text-text-muted block">کلاستر / پاد فعال</span>
            <span className="font-mono font-bold text-text-main">{activeService.podName}</span>
          </div>
        </div>

        {/* 3 Live Metrics */}
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
          <div className="bg-surface rounded-xl p-4 border border-border-hairline">
            <p className="text-[12px] text-text-muted mb-1">{activeService.metric1Label}</p>
            <p className="text-[19px] font-extrabold text-text-main tabular-nums">
              {activeService.metric1Value}
            </p>
          </div>
          <div className="bg-surface rounded-xl p-4 border border-border-hairline">
            <p className="text-[12px] text-text-muted mb-1">{activeService.metric2Label}</p>
            <p className="text-[19px] font-extrabold text-text-main tabular-nums">
              {activeService.metric2Value}
            </p>
          </div>
          <div className="bg-surface rounded-xl p-4 border border-border-hairline">
            <p className="text-[12px] text-text-muted mb-1">{activeService.metric3Label}</p>
            <p className="text-[19px] font-extrabold text-text-main tabular-nums">
              {activeService.metric3Value}
            </p>
          </div>
        </div>

        {/* Dependencies Health + Recent Service Health Errors */}
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          <div className="space-y-3">
            <h3 className="text-[14.5px] font-bold text-text-main">
              وضعیت وابستگی‌های ارتباطی سرویس
            </h3>
            <div className="space-y-3">
              {activeService.dependencies.map((dep) => {
                const barTone =
                  dep.statusTone === 'success'
                    ? 'bg-success'
                    : dep.statusTone === 'warning'
                      ? 'bg-warning'
                      : 'bg-error';
                const badgeTone =
                  dep.statusTone === 'success'
                    ? 'text-success'
                    : dep.statusTone === 'warning'
                      ? 'text-warning'
                      : 'text-error';

                return (
                  <div
                    key={dep.title}
                    className="bg-surface rounded-xl p-3.5 border border-border-hairline space-y-2"
                  >
                    <div className="flex items-center justify-between text-[12.5px]">
                      <div>
                        <p className="font-bold text-text-main">{dep.title}</p>
                        <p className="text-[11px] text-text-muted">{dep.channel}</p>
                      </div>
                      <div className="text-left">
                        <span className={`font-bold text-[12px] block ${badgeTone}`}>
                          {dep.status}
                        </span>
                        <span className="text-[11px] font-mono text-text-muted">{dep.latency}</span>
                      </div>
                    </div>
                    <div className="h-2 rounded-full bg-white overflow-hidden border border-border-hairline">
                      <div
                        className={`h-full rounded-full ${barTone}`}
                        style={{ width: `${dep.fillPct}%` }}
                      />
                    </div>
                  </div>
                );
              })}
            </div>
          </div>

          <div className="space-y-3">
            <h3 className="text-[14.5px] font-bold text-text-main">
              رخدادهای اخیر سلامت سرویس
            </h3>
            <div className="space-y-3">
              {activeService.recentHealthErrors.map((err, idx) => (
                <div
                  key={`${err.time}-${idx}`}
                  className="bg-surface rounded-xl p-4 border border-border-hairline space-y-2"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span
                      className={`px-2 py-0.5 rounded font-mono text-[11px] font-bold ${
                        err.badgeTone === 'error'
                          ? 'bg-[#FEF2F2] text-error'
                          : 'bg-warning-light text-warning'
                      }`}
                    >
                      {err.badge}
                    </span>
                    <span className="text-[11.5px] font-mono text-text-muted tabular-nums">
                      {err.time}
                    </span>
                  </div>
                  <p className="text-[13px] font-bold text-text-main">{err.message}</p>
                  <div className="flex flex-wrap items-center justify-between gap-2 text-[11.5px] pt-1">
                    <span className="font-mono text-text-muted">{err.source}</span>
                    <span
                      className={`px-2 py-0.5 rounded font-semibold ${
                        err.reactionTone === 'warning'
                          ? 'bg-warning-light text-warning'
                          : 'bg-info-light text-info'
                      }`}
                    >
                      {err.reaction}
                    </span>
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>
      </section>
    </div>
  );
};
