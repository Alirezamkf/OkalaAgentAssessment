"use client";

import { ExamDetailReportView } from "@/components/hr/ExamDetailReportView";
import { HrExamLayout } from "@/components/hr/HrExamLayout";

export default function HrReportPage() {
  return (
    <HrExamLayout>
      <ExamDetailReportView />
    </HrExamLayout>
  );
}