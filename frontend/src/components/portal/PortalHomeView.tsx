import React, { useState } from 'react';
import { useApp } from '../../context/AppContext';
import { toFa } from '../../utils/persian';

export const PortalHomeView: React.FC = () => {
  const { currentUser, navigate, logoutStaff, assignments, templates, attempts } = useApp();
  const [tiltCard, setTiltCard] = useState<'manage' | 'exam' | null>(null);
  const [mouseTilt, setMouseTilt] = useState<{ rx: number; ry: number }>({ rx: 0, ry: 0 });

  const displayName = currentUser
    ? `${currentUser.firstName} ${currentUser.lastName}`
    : 'سارا حسینی';
  const displayRole =
    currentUser?.role === 'HRManagement'
      ? 'مدیر ارشد منابع انسانی'
      : currentUser?.roleTitle ?? 'مدیر ارشد منابع انسانی';

  const activeCandidatesCount = 37 + assignments.length;
  const activeExamsCount = Math.max(
    7,
    assignments.filter((a) => a.status === 'in_progress' || a.status === 'pending').length + 4,
  );
  const pendingReviewCount = Math.max(
    18,
    attempts.filter((a) => a.hrDecision === 'نیازمند بررسی').length + 15,
  );
  const templateCount = templates.length;

  const handleCardMouseMove = (card: 'manage' | 'exam', e: React.MouseEvent<HTMLDivElement>) => {
    const rect = e.currentTarget.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const y = e.clientY - rect.top;
    const rx = ((y - rect.height / 2) / rect.height) * -4;
    const ry = ((x - rect.width / 2) / rect.width) * 4;
    setTiltCard(card);
    setMouseTilt({ rx, ry });
  };

  const resetTilt = () => {
    setTiltCard(null);
    setMouseTilt({ rx: 0, ry: 0 });
  };

  return (
    <div className="min-h-screen flex flex-col bg-surface text-text-main relative overflow-x-hidden">
      {/* Ambient Mesh Background & Subtle Isometric Grid */}
      <div
        className="fixed inset-0 pointer-events-none z-0 overflow-hidden"
        style={{
          background:
            'radial-gradient(circle at 12% 18%, rgba(236, 18, 32, 0.04) 0%, transparent 45%), radial-gradient(circle at 88% 82%, rgba(56, 53, 65, 0.05) 0%, transparent 50%), #F7F7F9',
        }}
      >
        <div
          className="absolute -top-[10%] -right-[5%] w-[600px] h-[600px] rounded-full opacity-50"
          style={{
            filter: 'blur(90px)',
            background: 'radial-gradient(circle, rgba(236, 18, 32, 0.14) 0%, transparent 70%)',
          }}
        />
        <div
          className="absolute -bottom-[15%] -left-[5%] w-[650px] h-[650px] rounded-full opacity-40"
          style={{
            filter: 'blur(90px)',
            background: 'radial-gradient(circle, rgba(40, 37, 46, 0.12) 0%, transparent 70%)',
          }}
        />
        <svg
          className="w-full h-full opacity-[0.03]"
          xmlns="http://www.w3.org/2000/svg"
          width="100%"
          height="100%"
        >
          <defs>
            <pattern id="iso-grid-portal" width="60" height="60" patternUnits="userSpaceOnUse">
              <path d="M 60 0 L 0 0 0 60" fill="none" stroke="#28252E" strokeWidth="1" />
            </pattern>
          </defs>
          <rect width="100%" height="100%" fill="url(#iso-grid-portal)" />
        </svg>
      </div>

      {/* Fixed Header */}
      <header className="w-full border-b border-border-hairline bg-surface-card/85 backdrop-blur-md fixed top-0 left-0 right-0 z-40">
        <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 h-16 flex items-center justify-between">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 rounded-xl bg-primary flex items-center justify-center shadow-sm shadow-primary/20">
              <svg className="w-6 h-6 text-white" viewBox="0 0 24 24" fill="none">
                <path
                  d="M12 2L3 7v10l9 5 9-5V7l-9-5z"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
                <path
                  d="M3 7l9 5 9-5M12 22V12"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              </svg>
            </div>
            <div className="flex flex-col">
              <span className="text-[15px] font-bold text-text-main tracking-tight leading-tight">
                پرتال منابع انسانی اکالا
              </span>
              <span className="text-[11px] font-medium text-text-muted">
                سامانه یکپارچه ارزیابی هوشمند
              </span>
            </div>
          </div>

          <div className="flex items-center gap-3">
            <div className="flex items-center gap-2.5 bg-surface px-3 py-1.5 rounded-full border border-border-hairline">
              <div className="w-2 h-2 rounded-full bg-success animate-pulse" />
              <div className="flex flex-col sm:flex-row sm:items-center sm:gap-1.5 text-right">
                <span className="text-[12.5px] font-bold text-text-main">{displayName}</span>
                <span className="hidden sm:inline text-border-hairline">|</span>
                <span className="text-[11px] font-medium text-text-secondary">{displayRole}</span>
              </div>
            </div>

            <button
              type="button"
              onClick={logoutStaff}
              className="w-9 h-9 rounded-full bg-surface hover:bg-primary-light hover:text-primary border border-border-hairline flex items-center justify-center text-text-secondary transition-colors"
              title="خروج از حساب کاربری"
            >
              <span className="material-symbols-outlined text-[19px]">logout</span>
            </button>
          </div>
        </div>
      </header>

      {/* Main Content Container */}
      <main className="flex-1 w-full max-w-6xl mx-auto px-4 sm:px-6 lg:px-8 pt-28 pb-16 relative z-10">
        {/* Hero Greeting */}
        <section className="text-center max-w-2xl mx-auto mb-12 sm:mb-14">
          <div className="inline-flex items-center gap-2 bg-primary-light/85 border border-primary/15 text-primary px-3.5 py-1.5 rounded-full text-[12px] font-bold mb-4">
            <span className="material-symbols-outlined text-[16px]">verified</span>
            <span>سامانه ارزیابی و مدیریت عملکرد افق کوروش</span>
          </div>
          <h1 className="text-[28px] sm:text-[34px] font-extrabold text-text-main tracking-tight mb-3">
            خوش آمدید، {displayName}
          </h1>
          <p className="text-[14.5px] sm:text-[15.5px] text-text-secondary font-medium leading-relaxed">
            بخش مورد نظر خود را برای مدیریت دسترسی ارزیابان یا طراحی و پایش آزمون‌های استخدامی انتخاب کنید.
          </p>
        </section>

        {/* Two Large 3D Isometric Portal Cards */}
        <section className="grid grid-cols-1 lg:grid-cols-2 gap-7 mb-10">
          {/* Card 1: مدیریت (HR Management) */}
          <div
            role="button"
            tabIndex={0}
            onClick={() => navigate('hr-management')}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') navigate('hr-management');
            }}
            onMouseMove={(e) => handleCardMouseMove('manage', e)}
            onMouseLeave={resetTilt}
            style={{
              transform:
                tiltCard === 'manage'
                  ? `perspective(1200px) rotateX(${mouseTilt.rx}deg) rotateY(${mouseTilt.ry}deg) translateY(-6px)`
                  : 'perspective(1200px) rotateX(0deg) rotateY(0deg) translateY(0px)',
              transition:
                tiltCard === 'manage'
                  ? 'transform 0.08s ease-out, border-color 0.25s ease, box-shadow 0.25s ease'
                  : 'transform 0.4s cubic-bezier(0.22, 1, 0.36, 1), border-color 0.25s ease, box-shadow 0.25s ease',
            }}
            className="group cursor-pointer bg-surface-card rounded-[24px] border border-border-hairline hover:border-primary/40 hover:shadow-[0_24px_48px_-12px_rgba(40,37,46,0.12)] p-7 sm:p-8 flex flex-col justify-between relative overflow-hidden"
          >
            <div className="flex flex-col sm:flex-row items-center gap-6">
              {/* Animated Isometric SVG Illustration */}
              <div className="w-40 h-40 shrink-0 rounded-2xl bg-gradient-to-br from-[#FFF5F5] to-[#FFE8E9] border border-primary/10 flex items-center justify-center relative">
                <svg className="w-32 h-32" viewBox="0 0 140 140" fill="none">
                  <g className="animate-pulse-ring" style={{ transformOrigin: '70px 70px' }}>
                    <circle
                      cx="70"
                      cy="70"
                      r="52"
                      stroke="#EC1220"
                      strokeOpacity="0.18"
                      strokeWidth="1.5"
                      strokeDasharray="6 4"
                    />
                  </g>
                  {/* Base Platform */}
                  <path
                    d="M70 105L26 82L70 59L114 82L70 105Z"
                    fill="#FFFFFF"
                    stroke="#E1DFE7"
                    strokeWidth="2"
                  />
                  <path d="M26 82L70 105V113L26 90V82Z" fill="#ECEAEF" />
                  <path d="M114 82L70 105V113L114 90V82Z" fill="#DFDCE5" />
                  {/* Floating Red Cube */}
                  <g className="animate-float-cube">
                    <path d="M70 30L94 42.5L70 55L46 42.5L70 30Z" fill="#FF5A65" />
                    <path d="M46 42.5L70 55V81L46 68.5V42.5Z" fill="#EC1220" />
                    <path d="M94 42.5L70 55V81L94 68.5V42.5Z" fill="#C40D19" />
                    <path
                      d="M62 42L68 47L79 37"
                      stroke="white"
                      strokeWidth="2.5"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                  </g>
                  {/* Secondary Cubes */}
                  <g className="animate-float-cube-delayed">
                    <rect x="26" y="42" width="16" height="16" rx="4" fill="#383541" />
                    <circle cx="34" cy="50" r="3" fill="#FFF" />
                    <rect x="98" y="46" width="16" height="16" rx="4" fill="#FFFFFF" stroke="#E1DFE7" strokeWidth="1.5" />
                    <path d="M103 54H109" stroke="#EC1220" strokeWidth="2" strokeLinecap="round" />
                  </g>
                </svg>
              </div>

              <div className="flex-1 text-center sm:text-right">
                <div className="inline-flex items-center gap-1.5 bg-primary-light text-primary px-2.5 py-1 rounded-md text-[11px] font-bold mb-2.5">
                  <span className="material-symbols-outlined text-[14px]">admin_panel_settings</span>
                  <span>مدیریت دسترسی‌ها</span>
                </div>
                <h2 className="text-[24px] font-extrabold text-text-main mb-2 group-hover:text-primary transition-colors">
                  مدیریت
                </h2>
                <p className="text-[13.5px] text-text-secondary leading-relaxed mb-4">
                  تعریف حساب‌های کاربری همکاران منابع انسانی، تنظیم سطوح دسترسی ادمین (HRAdmin) و مدیریت ساختار ارزیابی سازمان.
                </p>
                <div className="flex flex-wrap items-center justify-center sm:justify-start gap-2 text-[11.5px] font-medium text-text-muted">
                  <span className="bg-surface px-2.5 py-1 rounded-md border border-border-hairline">
                    تخصیص نقش ادمین
                  </span>
                  <span className="bg-surface px-2.5 py-1 rounded-md border border-border-hairline">
                    تعریف کاربر HR
                  </span>
                </div>
              </div>
            </div>

            <div className="mt-6 pt-4 border-t border-border-hairline flex items-center justify-between">
              <span className="text-[12.5px] font-semibold text-text-muted">
                مخصوص سطح HRManagement
              </span>
              <span className="inline-flex items-center gap-1.5 text-[13.5px] font-bold text-primary group-hover:-translate-x-1 transition-transform">
                <span>ورود به بخش مدیریت</span>
                <span className="material-symbols-outlined text-[18px]">arrow_back</span>
              </span>
            </div>
          </div>

          {/* Card 2: آزمون (HR Exam Workspace) */}
          <div
            role="button"
            tabIndex={0}
            onClick={() => navigate('hr-exam', { hrExamSection: 'candidates' })}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ')
                navigate('hr-exam', { hrExamSection: 'candidates' });
            }}
            onMouseMove={(e) => handleCardMouseMove('exam', e)}
            onMouseLeave={resetTilt}
            style={{
              transform:
                tiltCard === 'exam'
                  ? `perspective(1200px) rotateX(${mouseTilt.rx}deg) rotateY(${mouseTilt.ry}deg) translateY(-6px)`
                  : 'perspective(1200px) rotateX(0deg) rotateY(0deg) translateY(0px)',
              transition:
                tiltCard === 'exam'
                  ? 'transform 0.08s ease-out, border-color 0.25s ease, box-shadow 0.25s ease'
                  : 'transform 0.4s cubic-bezier(0.22, 1, 0.36, 1), border-color 0.25s ease, box-shadow 0.25s ease',
            }}
            className="group cursor-pointer bg-surface-card rounded-[24px] border border-border-hairline hover:border-text-main/40 hover:shadow-[0_24px_48px_-12px_rgba(40,37,46,0.12)] p-7 sm:p-8 flex flex-col justify-between relative overflow-hidden"
          >
            <div className="flex flex-col sm:flex-row items-center gap-6">
              {/* Animated Isometric SVG Illustration */}
              <div className="w-40 h-40 shrink-0 rounded-2xl bg-gradient-to-br from-[#F4F3F6] to-[#E8E6EE] border border-border-hairline flex items-center justify-center relative">
                <svg className="w-32 h-32" viewBox="0 0 140 140" fill="none">
                  {/* Base Isometric Shadow */}
                  <ellipse cx="70" cy="108" rx="44" ry="12" fill="#D5D2DD" fillOpacity="0.45" />
                  {/* Floating Isometric Tablet */}
                  <g className="animate-float-tablet">
                    <rect
                      x="32"
                      y="24"
                      width="76"
                      height="82"
                      rx="10"
                      fill="#FFFFFF"
                      stroke="#383541"
                      strokeWidth="2.5"
                    />
                    <rect x="42" y="34" width="38" height="6" rx="3" fill="#EC1220" />
                    <rect x="42" y="47" width="56" height="5" rx="2.5" fill="#E1DFE7" />
                    <rect x="42" y="57" width="44" height="5" rx="2.5" fill="#E1DFE7" />
                    {/* Progress Bars */}
                    <rect x="42" y="70" width="16" height="22" rx="3" fill="#F2F1F5" />
                    <rect x="42" y="79" width="16" height="13" rx="3" fill="#EC1220" />
                    <rect x="64" y="70" width="16" height="22" rx="3" fill="#F2F1F5" />
                    <rect x="64" y="74" width="16" height="18" rx="3" fill="#383541" />
                    <rect x="86" y="70" width="12" height="22" rx="3" fill="#F2F1F5" />
                    <rect x="86" y="83" width="12" height="9" rx="3" fill="#18A566" />
                  </g>
                  {/* Proctoring Sensor Dot */}
                  <g className="animate-pulse-wave" style={{ transformOrigin: '104px 30px' }}>
                    <circle cx="104" cy="30" r="8" fill="#18A566" fillOpacity="0.2" />
                    <circle cx="104" cy="30" r="4" fill="#18A566" />
                  </g>
                </svg>
              </div>

              <div className="flex-1 text-center sm:text-right">
                <div className="inline-flex items-center gap-1.5 bg-[#F0EFF4] text-text-main px-2.5 py-1 rounded-md text-[11px] font-bold mb-2.5">
                  <span className="material-symbols-outlined text-[14px]">fact_check</span>
                  <span>میز کار ارزیابی آنلاین</span>
                </div>
                <h2 className="text-[24px] font-extrabold text-text-main mb-2 group-hover:text-primary transition-colors">
                  آزمون
                </h2>
                <p className="text-[13.5px] text-text-secondary leading-relaxed mb-4">
                  ارسال لینک اختصاصی به داوطلبان، طراحی و ویرایش قالب‌های آزمون تخصصی، و تحلیل گزارش‌های نظارتی با کمک دستیار هوشمند.
                </p>
                <div className="flex flex-wrap items-center justify-center sm:justify-start gap-2 text-[11.5px] font-medium text-text-muted">
                  <span className="bg-surface px-2.5 py-1 rounded-md border border-border-hairline">
                    مدیریت داوطلب‌ها
                  </span>
                  <span className="bg-surface px-2.5 py-1 rounded-md border border-border-hairline">
                    قالب‌ها و نتایج
                  </span>
                </div>
              </div>
            </div>

            <div className="mt-6 pt-4 border-t border-border-hairline flex items-center justify-between">
              <span className="text-[12.5px] font-semibold text-text-muted">
                مدیریت چرخه کامل آزمون
              </span>
              <span className="inline-flex items-center gap-1.5 text-[13.5px] font-bold text-text-main group-hover:text-primary group-hover:-translate-x-1 transition-all">
                <span>ورود به میز کار آزمون</span>
                <span className="material-symbols-outlined text-[18px]">arrow_back</span>
              </span>
            </div>
          </div>
        </section>

        <nav className="portal-animation-lab" aria-label="نمونه‌های انیمیشن داشبورد">
          <span>مقایسهٔ انیمیشن‌ها:</span>
          <a href="/animation-lab/svg-orbital">مدارهای SVG</a>
          <a href="/animation-lab/particle-network">شبکهٔ ذرات</a>
          <a href="/animation-lab/css-3d-orbit">مدار سه‌بعدی CSS</a>
          <a href="/animation-lab/canvas-particles">ذرات Canvas</a>
        </nav>

        {/* 4 Bento KPI Cards */}
        <section className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4 mb-10">
          <div className="bg-surface-card rounded-2xl p-5 border border-border-hairline shadow-sm flex items-center justify-between">
            <div>
              <p className="text-[12px] font-medium text-text-muted mb-1">داوطلبان فعال</p>
              <p className="text-[24px] font-extrabold text-text-main tabular-nums">
                {toFa(activeCandidatesCount)}
              </p>
            </div>
            <div className="w-11 h-11 rounded-xl bg-primary-light text-primary flex items-center justify-center">
              <span className="material-symbols-outlined text-[24px]">groups</span>
            </div>
          </div>

          <div className="bg-surface-card rounded-2xl p-5 border border-border-hairline shadow-sm flex items-center justify-between">
            <div>
              <p className="text-[12px] font-medium text-text-muted mb-1">آزمون‌های در حال اجرا</p>
              <p className="text-[24px] font-extrabold text-text-main tabular-nums">
                {toFa(activeExamsCount)}
              </p>
            </div>
            <div className="w-11 h-11 rounded-xl bg-success-light text-success flex items-center justify-center">
              <span className="material-symbols-outlined text-[24px]">play_circle</span>
            </div>
          </div>

          <div className="bg-surface-card rounded-2xl p-5 border border-border-hairline shadow-sm flex items-center justify-between">
            <div>
              <p className="text-[12px] font-medium text-text-muted mb-1">نتایج نیازمند بررسی</p>
              <p className="text-[24px] font-extrabold text-text-main tabular-nums">
                {toFa(pendingReviewCount)}
              </p>
            </div>
            <div className="w-11 h-11 rounded-xl bg-warning-light text-warning flex items-center justify-center">
              <span className="material-symbols-outlined text-[24px]">rate_review</span>
            </div>
          </div>

          <div className="bg-surface-card rounded-2xl p-5 border border-border-hairline shadow-sm flex items-center justify-between">
            <div>
              <p className="text-[12px] font-medium text-text-muted mb-1">قالب‌های استاندارد</p>
              <p className="text-[24px] font-extrabold text-text-main tabular-nums">
                {toFa(templateCount)}
              </p>
            </div>
            <div className="w-11 h-11 rounded-xl bg-info-light text-info flex items-center justify-center">
              <span className="material-symbols-outlined text-[24px]">description</span>
            </div>
          </div>
        </section>

        {/* SSL Enterprise Footer */}
        <footer className="text-center border-t border-border-hairline pt-6 flex flex-col sm:flex-row items-center justify-between gap-3 text-[12px] text-text-muted">
          <div className="flex items-center gap-2">
            <span className="material-symbols-outlined text-success text-[16px]">lock</span>
            <span>ارتباط امن سازمانی SSL — تمامی نشست‌ها و تغییرات دسترسی ثبت و ممیزی می‌شوند.</span>
          </div>
          <button
            type="button"
            onClick={() => navigate('tech-ops')}
            className="text-text-secondary hover:text-primary font-semibold transition-colors whitespace-nowrap"
          >
            پایش فنی زیرساخت
          </button>
        </footer>
      </main>
    </div>
  );
};
