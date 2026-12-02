"use client";

import { CandidatesView } from "@/components/hr/CandidatesView";
import { HrExamLayout } from "@/components/hr/HrExamLayout";

export default function HrCandidatesPage() {
  return (
    <HrExamLayout>
      <CandidatesView />
    </HrExamLayout>
  );
}