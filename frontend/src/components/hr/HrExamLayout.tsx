import React from 'react';
import { useApp } from '../../context/AppContext';
import type { HrExamSection } from '../../types';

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
      {/* Fixed Header */}
      <header className="hr-exams-layout__header">
        <div className="hr-exams-layout__brand">
          <div className="hr-exams-layout__logo">
            <span className="material-symbols-outlined hr-exams-layout__logo-icon">fact_check</span>
          </div>
          <div className="hr-exams-layout__brand-copy">
            <span className="hr-exams-layout__title">
              میز کار آزمون اکالا
            </span>
            <span className="hr-exams-layout__subtitle">سامانه ارزیابی تخصصی و نظارت</span>
          </div>
        </div>

        <div className="hr-exams-layout__actions">
          <button
            type="button"
            onClick={() => navigate('portal-home')}
            className="hr-exams-layout__home-button"
          >
            <span className="material-symbols-outlined hr-exams-layout__home-icon">home</span>
            <span>بازگشت به خانه</span>
          </button>

          <div className="hr-exams-layout__profile">
            <span className="hr-exams-layout__profile-status" />
            <span className="hr-exams-layout__profile-name">{displayName}</span>
            <span className="hr-exams-layout__profile-divider">|</span>
            <span className="hr-exams-layout__profile-role">{displayRole}</span>
          </div>

          <button
            type="button"
            onClick={logoutStaff}
            className="hr-exams-layout__logout-button"
            title="خروج"
          >
            <span className="material-symbols-outlined hr-exams-layout__logout-icon">logout</span>
          </button>
        </div>
      </header>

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
