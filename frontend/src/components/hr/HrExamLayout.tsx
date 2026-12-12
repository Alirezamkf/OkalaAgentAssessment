import React from 'react';
import { useApp } from '../../context/AppContext';
import type { HrExamSection } from '../../types';
import { StaffHeader } from '../common/StaffHeader';

interface HrExamLayoutProps {
  children: React.ReactNode;
}

const SIDEBAR_ITEMS: { id: HrExamSection; label: string; icon: string; badge?: string }[] = [
  { id: 'candidates', label: 'مدیریت داوطلب‌ها', icon: 'group' },
  { id: 'templates', label: 'مدیریت قالب آزمون', icon: 'library_books' },
  { id: 'results', label: 'نتایج و تحلیل هوشمند', icon: 'analytics' },
];

export const HrExamLayout: React.FC<HrExamLayoutProps> = ({ children }) => {
  const { currentUser, hrExamSection, setHrExamSection, navigate, logoutStaff } = useApp();

  const displayName = currentUser
    ? `${currentUser.firstName} ${currentUser.lastName}`
    : 'سارا حسینی';
  const displayRole = currentUser?.roleTitle ?? 'HRManagement';

  const isSectionActive = (id: HrExamSection) => {
    if (id === 'results' && hrExamSection === 'exam-report') return true;
    return hrExamSection === id;
  };

  return (
    <div className="hr-exams-layout">
      <StaffHeader
        title="میز کار آزمون اکالا"
        subtitle="سامانه ارزیابی تخصصی و نظارت"
        userName={displayName}
        userRole={displayRole}
        userSystemRole={currentUser?.role ?? null}
        profileImage={currentUser?.profileImageReference}
        onLogout={logoutStaff}
        onDashboard={() => navigate("portal-home")}
      />

      {/* Mobile Nav Strip */}
      <div className="hr-exams-layout__mobile-nav">
        {SIDEBAR_ITEMS.map((item) => {
          const active = isSectionActive(item.id);
          return (
            <button
              key={item.id}
              type="button"
              onClick={() => setHrExamSection(item.id)}
              className={`hr-exams-layout__mobile-item ${
                active
                  ? 'hr-exams-layout__mobile-item--active'
                  : 'hr-exams-layout__mobile-item--idle'
              }`}
            >
              <span className="material-symbols-outlined hr-exams-layout__mobile-icon">{item.icon}</span>
              <span>{item.label}</span>
            </button>
          );
        })}
        <button
          type="button"
          onClick={() => navigate('portal-home')}
          className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg bg-surface px-3 py-1.5 text-[12px] font-bold text-text-secondary"
        >
          <span className="material-symbols-outlined text-[16px]">home</span>
          <span>بازگشت به خانه</span>
        </button>
      </div>

      {/* Fixed Desktop Right Sidebar */}
      <aside className="hr-exams-layout__sidebar">
        <div className="hr-exams-layout__sidebar-main">
          <p className="hr-exams-layout__sidebar-heading">
            منوی عملیات آزمون
          </p>
          {SIDEBAR_ITEMS.map((item) => {
            const active = isSectionActive(item.id);
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setHrExamSection(item.id)}
                className={`hr-exams-layout__sidebar-item ${
                  active
                    ? 'hr-exams-layout__sidebar-item--active'
                    : 'hr-exams-layout__sidebar-item--idle'
                }`}
              >
                <span
                  className={`material-symbols-outlined hr-exams-layout__sidebar-icon ${
                    active
                      ? 'hr-exams-layout__sidebar-icon--active'
                      : 'hr-exams-layout__sidebar-icon--idle'
                  }`}
                >
                  {item.icon}
                </span>
                <span>{item.label}</span>
              </button>
            );
          })}
        </div>

        <div className="hr-exams-layout__sidebar-footer">
          <button
            type="button"
            onClick={() => navigate('portal-home')}
            className="mb-2 flex w-full items-center gap-2 rounded-xl border border-border-hairline px-3.5 py-2.5 text-[12.5px] font-semibold text-text-secondary transition-colors hover:bg-surface hover:text-text-main"
          >
            <span className="material-symbols-outlined text-[18px]">home</span>
            <span>بازگشت به خانه</span>
          </button>
          <button
            type="button"
            onClick={() => navigate('candidate')}
            className="hr-exams-layout__candidate-preview"
          >
            <span className="hr-exams-layout__candidate-preview-label">
              <span className="material-symbols-outlined hr-exams-layout__candidate-preview-icon">
                open_in_new
              </span>
              <span>پیش‌نمایش پورتال داوطلب</span>
            </span>
          </button>

          {currentUser?.role === 'HRManagement' && (
            <button
              type="button"
              onClick={() => navigate('hr-management')}
              className="hr-exams-layout__management-link"
            >
              <span className="material-symbols-outlined hr-exams-layout__management-icon">manage_accounts</span>
              <span>پنل مدیریت ادمین‌ها</span>
            </button>
          )}
        </div>
      </aside>

      {/* Main Content Area */}
      <main className="hr-exams-layout__content">
        <div className="hr-exams-layout__content-inner">{children}</div>
      </main>
    </div>
  );
};
