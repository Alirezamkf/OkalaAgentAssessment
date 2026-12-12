import React from "react";
import Image from "next/image";
import type { UserRole } from "../../types";

interface StaffHeaderProps {
  title: string;
  subtitle: string;
  userName: string;
  userRole: string;
  userSystemRole: UserRole | null;
  profileImage?: string | null;
  onLogout: () => void;
  onDashboard: () => void;
}

export const StaffHeader: React.FC<StaffHeaderProps> = ({
  title,
  subtitle,
  userName,
  userRole,
  userSystemRole,
  profileImage,
  onLogout,
  onDashboard,
}) => (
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
            {title}
          </span>
          <span className="text-[11px] font-medium text-text-muted">{subtitle}</span>
        </div>
      </div>

      <div className="flex items-center gap-3">
        {(userSystemRole === "HRManagement" ||
          userSystemRole === "HRAdmin") && (
          <button
            type="button"
            onClick={onDashboard}
            aria-label="داشبورد ارزیابی"
            title="داشبورد ارزیابی"
            className="flex h-10 w-10 items-center justify-center rounded-xl border border-transparent bg-transparent text-[#F01436] transition-colors duration-200 hover:border-[#F01436]/10 hover:bg-[#FFF0F2] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#F01436]"
          >
            <svg
              aria-hidden="true"
              className="h-5 w-5"
              viewBox="0 0 24 24"
              fill="none"
            >
              <rect
                x="3.75"
                y="3.75"
                width="16.5"
                height="16.5"
                rx="4"
                stroke="currentColor"
                strokeWidth="1.5"
              />
              <path
                d="m7.5 11 4.5-3.75L16.5 11M9 10.5v6h6v-6M11 16.5v-3h2v3"
                stroke="currentColor"
                strokeWidth="1.5"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
          </button>
        )}
        <div className="flex items-center gap-2.5 bg-surface px-3 py-1.5 rounded-full border border-border-hairline">
          {profileImage ? (
            <Image
              src={profileImage}
              alt={userName}
              width={16}
              height={16}
              unoptimized
              className="w-4 h-4 rounded-full object-cover"
            />
          ) : (
            <div className="w-2 h-2 rounded-full bg-success animate-pulse" />
          )}
          <div className="flex flex-col sm:flex-row sm:items-center sm:gap-1.5 text-right">
            <span className="text-[12.5px] font-bold text-text-main">{userName}</span>
            <span className="hidden sm:inline text-border-hairline">|</span>
            <span className="text-[11px] font-medium text-text-secondary">{userRole}</span>
          </div>
        </div>

        <button
          type="button"
          onClick={onLogout}
          className="w-9 h-9 rounded-full bg-surface hover:bg-primary-light hover:text-primary border border-border-hairline flex items-center justify-center text-text-secondary transition-colors"
          title="خروج از حساب کاربری"
        >
          <span className="material-symbols-outlined text-[19px]">logout</span>
        </button>
      </div>
    </div>
  </header>
);
