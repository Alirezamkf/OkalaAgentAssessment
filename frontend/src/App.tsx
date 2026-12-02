import React from "react";
import { StaffLoginView } from "./components/auth/StaffLoginView";
import { CandidatePortalView } from "./components/candidate/CandidatePortalView";
import { PortalQuickSwitcher } from "./components/common/PortalQuickSwitcher";
import { ToastContainer } from "./components/common/ToastContainer";
import { CandidatesView } from "./components/hr/CandidatesView";
import { ExamDetailReportView } from "./components/hr/ExamDetailReportView";
import { HrExamLayout } from "./components/hr/HrExamLayout";
import { HrManagementView } from "./components/hr/HrManagementView";
import { ResultsView } from "./components/hr/ResultsView";
import { TemplatesView } from "./components/hr/TemplatesView";
import { PortalHomeView } from "./components/portal/PortalHomeView";
import { TechOpsView } from "./components/tech/TechOpsView";
import { AppProvider, useApp } from "./context/AppContext";
import { useCallback, useState } from "react";
import { ScreenEquipmentCheck } from "./components/candidate/ScreenEquipmentCheck";
import { ScreenExamReadiness } from "./components/candidate/ScreenExamReadiness";
import { ScreenExamWorkspace } from "./components/candidate/ScreenExamWorkspace";
//import { ToastContainer, ToastMessage } from "./components/candidate/Toast";

const MainRouter: React.FC = () => {
  const { route, hrExamSection } = useApp();

  return (
    <>
      {route === "login" && <StaffLoginView />}
      {route === "portal-home" && <PortalHomeView />}
      {route === "hr-management" && <HrManagementView />}
      {route === "hr-exam" && (
        <HrExamLayout>
          {hrExamSection === "candidates" && <CandidatesView />}
          {hrExamSection === "templates" && <TemplatesView />}
          {hrExamSection === "results" && <ResultsView />}
          {hrExamSection === "exam-report" && <ExamDetailReportView />}
        </HrExamLayout>
      )}
      {route === "tech-ops" && <TechOpsView />}
      {route === "candidate" && <CandidatePortalView />}

      <ToastContainer />
      <PortalQuickSwitcher />
    </>
  );
};

export default function App() {
  return (
    <AppProvider>
      <MainRouter />
    </AppProvider>
  );
}
