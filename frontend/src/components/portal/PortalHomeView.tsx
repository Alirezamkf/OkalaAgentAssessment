import React, { useState } from "react";
import { useApp } from "../../context/AppContext";
import { toFa } from "../../utils/persian";
import SvgOrbitalAnimation from "./SvgOrbitalAnimation";
import CanvasParticleAnimation from "./CanvasParticleAnimation";
import { StaffHeader } from "../common/StaffHeader";
import "@/styles/portal-management.css";
import "@/styles/portal-exam.css";
import "@/styles/portal-card-interactions.css";

export const PortalHomeView: React.FC = () => {
  const { currentUser, navigate, logoutStaff, attempts } = useApp();
  const [tiltCard, setTiltCard] = useState<"manage" | "exam" | null>(null);
  const [mouseTilt, setMouseTilt] = useState<{ rx: number; ry: number }>({
    rx: 0,
    ry: 0,
  });

  const displayName = currentUser
    ? `${currentUser.firstName} ${currentUser.lastName}`
    : "سارا حسینی";
  const displayRole =
    currentUser?.role === "HRManagement"
      ? "مدیر ارشد منابع انسانی"
      : (currentUser?.roleTitle ?? "مدیر ارشد منابع انسانی");

  // These dashboard counters remain presentational placeholders. They were
  // previously inflated by the seed assignment list, which is no longer a
  // source of truth; the real exam and candidate figures live in the
  // candidates section, which reads them from the Backend.
  const activeCandidatesCount = 37;
  const activeExamsCount = 7;
  const pendingReviewCount = Math.max(
    18,
    attempts.filter((a) => a.hrDecision === "نیازمند بررسی").length + 15,
  );

  const handleCardMouseMove = (
    card: "manage" | "exam",
    e: React.MouseEvent<HTMLDivElement>,
  ) => {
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
            "radial-gradient(circle at 12% 18%, rgba(236, 18, 32, 0.04) 0%, transparent 45%), radial-gradient(circle at 88% 82%, rgba(56, 53, 65, 0.05) 0%, transparent 50%), #F7F7F9",
        }}
      >
        <div
          className="absolute -top-[10%] -right-[5%] w-[600px] h-[600px] rounded-full opacity-50"
          style={{
            filter: "blur(90px)",
            background:
              "radial-gradient(circle, rgba(236, 18, 32, 0.14) 0%, transparent 70%)",
          }}
        />
        <div
          className="absolute -bottom-[15%] -left-[5%] w-[650px] h-[650px] rounded-full opacity-40"
          style={{
            filter: "blur(90px)",
            background:
              "radial-gradient(circle, rgba(40, 37, 46, 0.12) 0%, transparent 70%)",
          }}
        />
        <svg
          className="w-full h-full opacity-[0.03]"
          xmlns="http://www.w3.org/2000/svg"
          width="100%"
          height="100%"
        >
          <defs>
            <pattern
              id="iso-grid-portal"
              width="60"
              height="60"
              patternUnits="userSpaceOnUse"
            >
              <path
                d="M 60 0 L 0 0 0 60"
                fill="none"
                stroke="#28252E"
                strokeWidth="1"
              />
            </pattern>
          </defs>
          <rect width="100%" height="100%" fill="url(#iso-grid-portal)" />
        </svg>
      </div>

      <StaffHeader
        title="پرتال منابع انسانی اکالا"
        subtitle="سامانه یکپارچه ارزیابی هوشمند"
        userName={displayName}
        userRole={displayRole}
        userSystemRole={currentUser?.role ?? null}
        profileImage={currentUser?.profileImageReference}
        onLogout={logoutStaff}
        onDashboard={() => navigate("portal-home")}
      />

      {/* Main Content Container */}
      <main className="flex-1 w-full max-w-6xl mx-auto px-4 sm:px-6 lg:px-8 pt-28 pb-16 relative z-10">
        {/* Hero Greeting */}
        <section className="text-center max-w-2xl mx-auto mb-12 sm:mb-14">
          {/* <div className="inline-flex items-center gap-2 bg-primary-light/85 border border-primary/15 text-primary px-3.5 py-1.5 rounded-full text-[12px] font-bold mb-4">
            <span className="material-symbols-outlined text-[16px]">verified</span>
            <span>سامانه ارزیابی و مدیریت عملکرد افق کوروش</span>
          </div> */}
          <h1 className="text-[28px] sm:text-[34px] font-extrabold text-text-main tracking-tight mb-3">
            خوش آمدید، {displayName}
          </h1>
          {/* <p className="text-[14.5px] sm:text-[15.5px] text-text-secondary font-medium leading-relaxed">
            بخش مورد نظر خود را برای مدیریت دسترسی ارزیابان یا طراحی و پایش
            آزمون‌های استخدامی انتخاب کنید.
          </p> */}
        </section>

        {/* Two Large 3D Isometric Portal Cards */}
        <section className="grid grid-cols-1 lg:grid-cols-2 gap-7 mb-10">
          <section
            className="portal-management"
            aria-labelledby="portal-management-title"
            role="group"
            tabIndex={0}
            onClick={() => navigate("hr-management")}
            onKeyDown={(event) => {
              if (
                event.key === "Enter" &&
                event.target === event.currentTarget
              ) {
                event.preventDefault();
                navigate("hr-management");
              }
            }}
          >
            <header className="portal-management__heading">
              <span className="material-symbols-outlined" aria-hidden="true">
                admin_panel_settings
              </span>
              <div>
                <h2 id="portal-management-title">مدیریت</h2>
                <p>مدیریت دسترسی و حساب‌های منابع انسانی</p>
              </div>
            </header>

            <div
              className="portal-management__visual"
              role="img"
              aria-label="انیمیشن مداری مدیریت منابع انسانی"
            >
              <SvgOrbitalAnimation
                palette="management"
                words={["تخصیص ادمین HR", "تعریف HR"]}
              />
              <div className="portal-management__core">
                <strong>مدیریت</strong>
                <span>منابع انسانی</span>
              </div>
            </div>

            <div className="portal-management__actions">
              <button
                type="button"
                className="portal-management__action"
                onClick={(event) => {
                  event.stopPropagation();
                  navigate("hr-management");
                }}
              >
                <span className="material-symbols-outlined" aria-hidden="true">
                  admin_panel_settings
                </span>
                <strong>تخصیص ادمین HR</strong>
                <small>مدیریت سطح دسترسی HRAdmin</small>
                <span
                  className="material-symbols-outlined portal-management__arrow"
                  aria-hidden="true"
                >
                  arrow_back
                </span>
              </button>
              <button
                type="button"
                className="portal-management__action"
                onClick={(event) => {
                  event.stopPropagation();
                  navigate("hr-management");
                }}
              >
                <span className="material-symbols-outlined" aria-hidden="true">
                  person_add
                </span>
                <strong>تعریف HR</strong>
                <small>ایجاد حساب کاربری منابع انسانی</small>
                <span
                  className="material-symbols-outlined portal-management__arrow"
                  aria-hidden="true"
                >
                  arrow_back
                </span>
              </button>
            </div>
          </section>
          <section
            className="portal-exam"
            aria-labelledby="portal-exam-title"
            role="group"
            tabIndex={0}
            onClick={() => navigate("hr-exam")}
            onKeyDown={(event) => {
              if (
                event.key === "Enter" &&
                event.target === event.currentTarget
              ) {
                event.preventDefault();
                navigate("hr-exam");
              }
            }}
          >
            <header className="portal-exam__heading">
              <span className="material-symbols-outlined" aria-hidden="true">
                fact_check
              </span>
              <div>
                <h2 id="portal-exam-title">آزمون</h2>
                <p>مدیریت چرخهٔ ارزیابی و نتایج</p>
              </div>
            </header>

            <div
              className="portal-exam__visual"
              role="img"
              aria-label="انیمیشن شبکهٔ ذرات برای آزمون"
            >
              <CanvasParticleAnimation
                words={["مدیریت داوطلب", "قالب‌های آزمون", "نتایج"]}
              />
              <div className="portal-exam__core">
                <strong>آزمون</strong>
                <span>ارزیابی هوشمند</span>
              </div>
            </div>

            <nav
              className="portal-exam__actions"
              aria-label="دسترسی‌های بخش آزمون"
            >
              <button
                type="button"
                className="portal-exam__action"
                onClick={(event) => {
                  event.stopPropagation();
                  navigate("hr-exam", { hrExamSection: "candidates" });
                }}
              >
                <span className="material-symbols-outlined" aria-hidden="true">
                  groups
                </span>
                <strong>مدیریت داوطلب</strong>
                <small>فهرست و وضعیت داوطلبان</small>
              </button>
              <button
                type="button"
                className="portal-exam__action"
                onClick={(event) => {
                  event.stopPropagation();
                  navigate("hr-exam", { hrExamSection: "templates" });
                }}
              >
                <span className="material-symbols-outlined" aria-hidden="true">
                  article
                </span>
                <strong>قالب‌های آزمون</strong>
                <small>طراحی و ویرایش آزمون‌ها</small>
              </button>
              <button
                type="button"
                className="portal-exam__action"
                onClick={(event) => {
                  event.stopPropagation();
                  navigate("hr-exam", { hrExamSection: "results" });
                }}
              >
                <span className="material-symbols-outlined" aria-hidden="true">
                  analytics
                </span>
                <strong>نتایج</strong>
                <small>گزارش عملکرد و ارزیابی</small>
              </button>
            </nav>
          </section>
        </section>

        {/* <nav
          className="portal-animation-lab"
          aria-label="نمونه‌های انیمیشن داشبورد"
        >
          <span>مقایسهٔ انیمیشن‌ها:</span>
          <a href="/animation-lab/svg-orbital">مدارهای SVG</a>
          <a href="/animation-lab/particle-network">شبکهٔ ذرات</a>
          <a href="/animation-lab/css-3d-orbit">مدار سه‌بعدی CSS</a>
          <a href="/animation-lab/canvas-particles">ذرات Canvas</a>
        </nav> */}

        {/* 4 Bento KPI Cards */}
        {/* <section className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4 mb-10">
          <div className="bg-surface-card rounded-2xl p-5 border border-border-hairline shadow-sm flex items-center justify-between">
            <div>
              <p className="text-[12px] font-medium text-text-muted mb-1">
                داوطلبان فعال
              </p>
              <p className="text-[24px] font-extrabold text-text-main tabular-nums">
                {toFa(activeCandidatesCount)}
              </p>
            </div>
            <div className="w-11 h-11 rounded-xl bg-primary-light text-primary flex items-center justify-center">
              <span className="material-symbols-outlined text-[24px]">
                groups
              </span>
            </div>
          </div>

          <div className="bg-surface-card rounded-2xl p-5 border border-border-hairline shadow-sm flex items-center justify-between">
            <div>
              <p className="text-[12px] font-medium text-text-muted mb-1">
                آزمون‌های در حال اجرا
              </p>
              <p className="text-[24px] font-extrabold text-text-main tabular-nums">
                {toFa(activeExamsCount)}
              </p>
            </div>
            <div className="w-11 h-11 rounded-xl bg-success-light text-success flex items-center justify-center">
              <span className="material-symbols-outlined text-[24px]">
                play_circle
              </span>
            </div>
          </div>

          <div className="bg-surface-card rounded-2xl p-5 border border-border-hairline shadow-sm flex items-center justify-between">
            <div>
              <p className="text-[12px] font-medium text-text-muted mb-1">
                نتایج نیازمند بررسی
              </p>
              <p className="text-[24px] font-extrabold text-text-main tabular-nums">
                {toFa(pendingReviewCount)}
              </p>
            </div>
            <div className="w-11 h-11 rounded-xl bg-warning-light text-warning flex items-center justify-center">
              <span className="material-symbols-outlined text-[24px]">
                rate_review
              </span>
            </div>
          </div>

          <div className="bg-surface-card rounded-2xl p-5 border border-border-hairline shadow-sm flex items-center justify-between">
            <div>
              <p className="text-[12px] font-medium text-text-muted mb-1">
                قالب‌های استاندارد
              </p>
              <p className="text-[24px] font-extrabold text-text-main tabular-nums">
                {toFa(0)}
              </p>
            </div>
            <div className="w-11 h-11 rounded-xl bg-info-light text-info flex items-center justify-center">
              <span className="material-symbols-outlined text-[24px]">
                description
              </span>
            </div>
          </div>
        </section> */}

        {/* SSL Enterprise Footer */}
        {/* <footer className="text-center border-t border-border-hairline pt-6 flex flex-col sm:flex-row items-center justify-between gap-3 text-[12px] text-text-muted">
          <div className="flex items-center gap-2">
            <span className="material-symbols-outlined text-success text-[16px]">
              lock
            </span>
            <span>
              ارتباط امن سازمانی SSL — تمامی نشست‌ها و تغییرات دسترسی ثبت و
              ممیزی می‌شوند.
            </span>
          </div>
          <button
            type="button"
            onClick={() => navigate("tech-ops")}
            className="text-text-secondary hover:text-primary font-semibold transition-colors whitespace-nowrap"
          >
            پایش فنی زیرساخت
          </button>
        </footer> */}
      </main>
    </div>
  );
};
