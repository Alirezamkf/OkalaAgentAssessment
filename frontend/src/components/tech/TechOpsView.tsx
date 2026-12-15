import React, { useState } from 'react';
import { useApp } from '../../context/AppContext';
import type { TechOpsTab } from '../../types';
import type { TechnicalServiceKey } from '../../services/technical';
import { useTechnicalOps } from '../../hooks/useTechnicalOps';
import { formatClock, statusLabelFa, statusDotClass } from '../../lib/technicalOps';
import { TechOpsErrorsAndLogs } from './TechOpsErrorsAndLogs';
import { TechOpsOverview } from './TechOpsOverview';
import { TechOpsServices } from './TechOpsServices';
import { StaffHeader } from '../common/StaffHeader';

const TECH_SIDEBAR_TABS: { id: TechOpsTab; label: string; icon: string }[] = [
  { id: 'overview', label: 'نمای کلی سامانه', icon: 'dashboard' },
  { id: 'services', label: 'وضعیت سرویس‌ها', icon: 'dns' },
  { id: 'errors', label: 'خطاهای عملیاتی', icon: 'bug_report' },
  { id: 'events', label: 'گزارش فنی و رخدادها', icon: 'receipt_long' },
];

export const TechOpsView: React.FC = () => {
  const { currentUser, techOpsTab, setTechOpsTab, logoutStaff, navigate } = useApp();
  const { state, refresh, setFilters, setPage, isRefreshing } = useTechnicalOps();
  const [selectedServiceKey, setSelectedServiceKey] =
    useState<TechnicalServiceKey>('agent_service');
  const displayName = currentUser
    ? `${currentUser.firstName} ${currentUser.lastName}`
    : '';
  const displayRole = currentUser?.roleTitle ?? 'TechnicalOps';

  const handleSelectServiceFromOverview = (key: TechnicalServiceKey) => {
    setSelectedServiceKey(key);
    setTechOpsTab('services');
  };

  const handleSelectErrorsFromOverview = () => setTechOpsTab('errors');

  const overall = state.health.data?.status ?? null;
  const healthFailed = state.health.status === 'error';
  const sidebarStatusLabel = overall
    ? statusLabelFa(overall)
    : healthFailed
      ? 'دریافت وضعیت ناموفق'
      : 'در حال دریافت';

  return (
    <div className="min-h-screen bg-surface text-text-main flex flex-col">
      <StaffHeader
        title="پنل تیم فنی اکالا"
        subtitle="مرکز پایش سلامت زیرساخت و رخدادهای عملیات (TechnicalOps)"
        userName={displayName}
        userRole={displayRole}
        userSystemRole={currentUser?.role ?? null}
        profileImage={currentUser?.profileImageReference}
        onLogout={logoutStaff}
        onDashboard={() => navigate("portal-home")}
      />

      {/* Mobile Tab Strip */}
      <div className="lg:hidden fixed top-16 left-0 right-0 z-30 bg-surface-card border-b border-border-hairline px-3 py-2 flex items-center gap-2 overflow-x-auto">
        {TECH_SIDEBAR_TABS.map((tab) => (
          <button
            key={tab.id}
            type="button"
            onClick={() => setTechOpsTab(tab.id)}
            className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-[12px] font-bold whitespace-nowrap ${
              techOpsTab === tab.id
                ? 'bg-[#28252E] text-white'
                : 'bg-surface text-text-secondary'
            }`}
          >
            <span className="material-symbols-outlined text-[16px]">{tab.icon}</span>
            <span>{tab.label}</span>
          </button>
        ))}
      </div>

      {/* Fixed Right Sidebar */}
      <aside className="hidden lg:flex fixed top-16 right-0 bottom-0 w-[250px] bg-surface-card border-l border-border-hairline z-30 flex-col justify-between p-4">
        <div className="space-y-1.5">
          <p className="px-3 py-2 text-[11px] font-bold text-text-muted">بخش‌های کنسول فنی</p>
          {TECH_SIDEBAR_TABS.map((tab) => {
            const active = techOpsTab === tab.id;
            return (
              <button
                key={tab.id}
                type="button"
                onClick={() => setTechOpsTab(tab.id)}
                className={`w-full flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-[13.5px] font-semibold transition-all whitespace-nowrap ${
                  active
                    ? 'bg-[#28252E] text-white shadow-sm'
                    : 'text-text-secondary hover:bg-surface hover:text-text-main'
                }`}
              >
                <span className="material-symbols-outlined text-[20px]">{tab.icon}</span>
                <span>{tab.label}</span>
              </button>
            );
          })}

          {/* Live status summary + manual refresh (no simulator) */}
          <div className="pt-5 mt-4 border-t border-border-hairline space-y-2.5">
            <p className="px-2 text-[11px] font-bold text-text-muted">وضعیت زنده سامانه</p>
            <div className="px-3 py-2.5 rounded-xl bg-surface border border-border-hairline space-y-1.5">
              <div className="flex items-center gap-2">
                <span
                  className={`w-2 h-2 rounded-full shrink-0 ${
                    overall
                      ? statusDotClass(overall)
                      : healthFailed
                        ? 'bg-error'
                        : 'bg-text-muted'
                  }`}
                />
                <span className="text-[12px] font-bold text-text-main">
                  {sidebarStatusLabel}
                </span>
              </div>
              <p className="text-[11px] text-text-muted">
                آخرین بررسی موفق:{' '}
                {formatClock(state.health.data?.checked_at ?? state.health.lastSuccessAt)}
              </p>
            </div>
            <button
              type="button"
              onClick={refresh}
              disabled={isRefreshing}
              className="w-full flex items-center justify-center gap-2 px-3 py-2 rounded-lg text-[12px] font-bold border border-border-hairline bg-surface text-text-main hover:bg-surface-card disabled:opacity-60 disabled:cursor-not-allowed transition-colors"
            >
              <span
                className={`material-symbols-outlined text-[16px] ${
                  isRefreshing ? 'animate-spin' : ''
                }`}
              >
                refresh
              </span>
              <span>{isRefreshing ? 'در حال به‌روزرسانی…' : 'به‌روزرسانی وضعیت'}</span>
            </button>
          </div>
        </div>

        <button
          type="button"
          onClick={() => navigate('login')}
          className="w-full flex items-center gap-2 px-3.5 py-2.5 rounded-xl border border-border-hairline text-[12.5px] font-semibold text-text-secondary hover:bg-surface hover:text-text-main transition-colors"
        >
          <span className="material-symbols-outlined text-[18px]">login</span>
          <span>بازگشت به صفحه ورود</span>
        </button>
      </aside>

      {/* Main Content */}
      <main className="flex-1 pt-28 lg:pt-20 lg:pr-[250px] pb-14">
        <div className="max-w-6xl mx-auto px-4 sm:px-6 lg:px-8 py-4">
          {techOpsTab === 'overview' && (
            <TechOpsOverview
              health={state.health}
              events={state.events}
              onSelectService={handleSelectServiceFromOverview}
              onSelectErrors={handleSelectErrorsFromOverview}
              onRefresh={refresh}
              isRefreshing={isRefreshing}
            />
          )}
          {techOpsTab === 'services' && (
            <TechOpsServices
              health={state.health}
              events={state.events}
              selectedServiceKey={selectedServiceKey}
              onSelectService={setSelectedServiceKey}
              onRefresh={refresh}
              isRefreshing={isRefreshing}
            />
          )}
          {(techOpsTab === 'errors' || techOpsTab === 'events') && (
            <TechOpsErrorsAndLogs
              mode={techOpsTab}
              events={state.events}
              onSetFilters={setFilters}
              onSetPage={setPage}
              onRefresh={refresh}
              isRefreshing={isRefreshing}
            />
          )}
        </div>
      </main>
    </div>
  );
};
