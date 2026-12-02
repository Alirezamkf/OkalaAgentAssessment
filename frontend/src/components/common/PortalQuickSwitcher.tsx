import React, { useState } from 'react';
import { useApp } from '../../context/AppContext';
import type { PortalRoute } from '../../types';

const ROUTE_LINKS: { route: PortalRoute; label: string; icon: string; section?: 'candidates' | 'templates' | 'results' }[] = [
  { route: 'login', label: 'ورود همکاران', icon: 'login' },
  { route: 'portal-home', label: 'درگاه اصلی HR', icon: 'home' },
  { route: 'hr-management', label: 'مدیریت ادمین‌ها', icon: 'manage_accounts' },
  { route: 'hr-exam', label: 'داوطلب‌ها و آزمون', icon: 'assignment', section: 'candidates' },
  { route: 'hr-exam', label: 'قالب‌های آزمون', icon: 'library_books', section: 'templates' },
  { route: 'hr-exam', label: 'نتایج و تحلیل AI', icon: 'analytics', section: 'results' },
  { route: 'tech-ops', label: 'کنسول تیم فنی', icon: 'terminal' },
  { route: 'candidate', label: 'پورتال داوطلب', icon: 'person_pin' },
];

export const PortalQuickSwitcher: React.FC = () => {
  const { route, hrExamSection, navigate, resetDemoData } = useApp();
  const [open, setOpen] = useState(false);

  return (
    <div className="common-quick-switcher">
      {open && (
        <div className="common-quick-switcher__panel">
          <div className="common-quick-switcher__header">
            <span className="common-quick-switcher__title">جابجایی سریع بین بخش‌ها</span>
            <button
              type="button"
              onClick={() => {
                resetDemoData();
                setOpen(false);
              }}
              className="common-quick-switcher__reset"
            >
              بازنشانی
            </button>
          </div>
          {ROUTE_LINKS.map((item) => {
            const active =
              route === item.route && (item.section ? hrExamSection === item.section : true);
            return (
              <button
                key={`${item.route}-${item.label}`}
                type="button"
                onClick={() => {
                  navigate(item.route, item.section ? { hrExamSection: item.section } : undefined);
                  setOpen(false);
                }}
                className={`common-quick-switcher__item ${
                  active
                    ? 'common-quick-switcher__item--active'
                    : 'common-quick-switcher__item--idle'
                }`}
              >
                <span className="material-symbols-outlined common-quick-switcher__icon">{item.icon}</span>
                <span>{item.label}</span>
              </button>
            );
          })}
        </div>
      )}

      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="common-quick-switcher__trigger"
        title="جابجایی سریع بین پورتال‌ها"
      >
        <span className="material-symbols-outlined common-quick-switcher__trigger-icon">
          {open ? 'close' : 'apps'}
        </span>
        <span>راهنمای صفحات</span>
      </button>
    </div>
  );
};
