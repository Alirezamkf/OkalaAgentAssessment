import type { Metadata } from "next";
import type { ReactNode } from "react";
import "@/styles/auth/staff-login.css";
import "@/styles/components/common.css";
import "@/styles/hr/assessment.css";
import "@/styles/hr/candidates.css";
import "@/styles/hr/results.css";
import "@/styles/index.css";
import AssessmentProviders from "./AssessmentProviders";

export const metadata: Metadata = {
  title: "سامانه ارزیابی هوشمند اکالا | Okala Assessment",
  description:
    "پلتفرم جامع ارزیابی هوشمند، مدیریت آزمون‌های تخصصی، کارنامه نظارتی داوطلبان و پایش زیرساخت اکالا",
  openGraph: {
    title: "سامانه ارزیابی هوشمند اکالا | Okala Assessment",
    description:
      "پلتفرم جامع ارزیابی هوشمند، مدیریت آزمون‌های تخصصی، کارنامه نظارتی داوطلبان و پایش زیرساخت اکالا",
    type: "website",
  },
  twitter: { card: "summary_large_image" },
};

export default function AssessmentLayout({ children }: { children: ReactNode }) {
  return (
    <>
      <link rel="preconnect" href="https://fonts.googleapis.com" />
      <link
        rel="preconnect"
        href="https://fonts.gstatic.com"
        crossOrigin="anonymous"
      />
      <link
        rel="stylesheet"
        href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600;700&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=Vazirmatn:wght@300;400;500;600;700;800&display=swap"
        precedence="default"
      />
      <link
        rel="stylesheet"
        href="https://fonts.googleapis.com/css2?family=Material+Symbols+Outlined:opsz,wght,FILL,GRAD@20..48,100..700,0..1,-50..200"
        precedence="default"
      />
      <div className="assessment-root" lang="fa" dir="rtl">
        <AssessmentProviders>{children}</AssessmentProviders>
      </div>
    </>
  );
}