"use client";

import Link from "next/link";
import { HrManagementView } from "@/components/hr/HrManagementView";

export default function HrManagementPage() {
  return (
    <>
      <div className="px-6 pt-4" dir="rtl">
        <Link
          href="/hr/telegram"
          className="inline-flex rounded-lg border border-gray-300 px-4 py-2 text-sm font-medium"
        >
          اتصال حساب به تلگرام
        </Link>
      </div>
      <HrManagementView />
    </>
  );
}
