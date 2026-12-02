"use client";

import { Suspense } from "react";
import { useSearchParams } from "next/navigation";
import { CandidatesView } from "@/components/hr/CandidatesView";
import { HrExamLayout } from "@/components/hr/HrExamLayout";
import { ResultsView } from "@/components/hr/ResultsView";
import { TemplatesView } from "@/components/hr/TemplatesView";

function ExamSection() {
  const section = useSearchParams().get("section");
  return (
    <HrExamLayout>
      {section === "results" ? (
        <ResultsView />
      ) : section === "candidates" ? (
        <CandidatesView />
      ) : (
        <TemplatesView />
      )}
    </HrExamLayout>
  );
}

export default function HrExamsPage() {
  return (
    <Suspense fallback={null}>
      <ExamSection />
    </Suspense>
  );
}