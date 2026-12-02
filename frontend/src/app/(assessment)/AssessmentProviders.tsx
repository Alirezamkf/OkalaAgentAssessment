"use client";

import { Suspense, useCallback, useEffect, useRef } from "react";
import {
  usePathname,
  useRouter,
  useSearchParams,
} from "next/navigation";
import {
  AppProvider,
  useApp,
  type AppRouteSnapshot,
} from "@/context/AppContext";
import { PortalQuickSwitcher } from "@/components/common/PortalQuickSwitcher";
import { ToastContainer } from "@/components/common/ToastContainer";
import type { HrExamSection, PortalRoute, TechOpsTab } from "@/types";

type ParsedRoute = {
  route: PortalRoute;
  snapshot: AppRouteSnapshot;
};

function hrefForSnapshot(snapshot: AppRouteSnapshot): string {
  switch (snapshot.route) {
    case "login":
      return "/portal/login";
    case "portal-home":
      return "/hr/dashboard";
    case "hr-management":
      return "/hr/management";
    case "hr-exam":
      if (snapshot.hrExamSection === "candidates") return "/hr/candidates";
      if (snapshot.hrExamSection === "exam-report") {
        return `/hr/reports/${encodeURIComponent(snapshot.selectedExamReportId)}`;
      }
      return `/hr/exams?section=${snapshot.hrExamSection}`;
    case "tech-ops":
      return `/developer/dashboard?tab=${snapshot.techOpsTab}`;
    case "candidate":
      return `/exam/inv/${encodeURIComponent(snapshot.activeCandidateToken)}`;
  }
}

function parseRoute(
  pathname: string,
  search: string,
  current: AppRouteSnapshot,
): ParsedRoute | null {
  const params = new URLSearchParams(search);
  const base = { ...current };

  if (pathname === "/portal/login") {
    return { route: "login", snapshot: { ...base, route: "login" } };
  }
  if (pathname === "/hr/dashboard") {
    return { route: "portal-home", snapshot: { ...base, route: "portal-home" } };
  }
  if (pathname === "/hr/management") {
    return { route: "hr-management", snapshot: { ...base, route: "hr-management" } };
  }
  if (pathname === "/hr/candidates") {
    return {
      route: "hr-exam",
      snapshot: { ...base, route: "hr-exam", hrExamSection: "candidates" },
    };
  }
  if (pathname === "/hr/exams") {
    const section = params.get("section");
    const hrExamSection: HrExamSection =
      section === "results" ? "results" : section === "candidates" ? "candidates" : "templates";
    return {
      route: "hr-exam",
      snapshot: { ...base, route: "hr-exam", hrExamSection },
    };
  }

  const reportMatch = pathname.match(/^\/hr\/reports\/([^/]+)$/);
  if (reportMatch) {
    let reportId = reportMatch[1];
    try {
      reportId = decodeURIComponent(reportId);
    } catch {
      return null;
    }
    return {
      route: "hr-exam",
      snapshot: {
        ...base,
        route: "hr-exam",
        hrExamSection: "exam-report",
        selectedExamReportId: reportId,
      },
    };
  }

  if (pathname === "/developer/dashboard") {
    const tab = params.get("tab");
    const techOpsTab: TechOpsTab =
      tab === "services" || tab === "errors" || tab === "events" ? tab : "overview";
    return {
      route: "tech-ops",
      snapshot: { ...base, route: "tech-ops", techOpsTab },
    };
  }

  const invitationMatch = pathname.match(/^\/exam\/inv\/([^/]+)$/);
  if (invitationMatch) {
    let invitationId = invitationMatch[1];
    try {
      invitationId = decodeURIComponent(invitationId);
    } catch {
      return null;
    }
    return {
      route: "candidate",
      snapshot: {
        ...base,
        route: "candidate",
        activeCandidateToken: invitationId,
      },
    };
  }

  return null;
}

function landingForRole(role: string): string {
  if (role === "TechnicalOps") return "/developer/dashboard";
  if (role === "HRManagement" || role === "HRAdmin") return "/hr/dashboard";
  return "/hr/candidates";
}

function deniedPath(pathname: string, route: PortalRoute, role: string | null): string | null {
  if (!pathname.startsWith("/hr/") && !pathname.startsWith("/developer/")) return null;
  if (!role || route === "login") return "/portal/login";

  if (pathname.startsWith("/developer/")) {
    return role === "TechnicalOps" ? null : landingForRole(role);
  }

  if (role === "HRManagement") return null;
  if (pathname === "/hr/management") return landingForRole(role);
  if (pathname === "/hr/dashboard") {
    return role === "HRAdmin" ? null : landingForRole(role);
  }
  if (role === "HR" || role === "HRAdmin") return null;
  return landingForRole(role);
}

function sameSnapshot(left: AppRouteSnapshot, right: AppRouteSnapshot): boolean {
  return (
    left.route === right.route &&
    left.hrExamSection === right.hrExamSection &&
    left.selectedExamReportId === right.selectedExamReportId &&
    left.techOpsTab === right.techOpsTab &&
    left.activeCandidateToken === right.activeCandidateToken
  );
}

function RouteSync({ pathname, search }: { pathname: string; search: string }) {
  const router = useRouter();
  const app = useApp();
  const navigateRef = useRef(app.navigate);
  const stateRef = useRef<AppRouteSnapshot>({
    route: app.route,
    hrExamSection: app.hrExamSection,
    selectedExamReportId: app.selectedExamReportId,
    techOpsTab: app.techOpsTab,
    activeCandidateToken: app.activeCandidateToken,
  });
  const userRoleRef = useRef(app.currentUser?.role ?? null);

  useEffect(() => {
    navigateRef.current = app.navigate;
    stateRef.current = {
      route: app.route,
      hrExamSection: app.hrExamSection,
      selectedExamReportId: app.selectedExamReportId,
      techOpsTab: app.techOpsTab,
      activeCandidateToken: app.activeCandidateToken,
    };
    userRoleRef.current = app.currentUser?.role ?? null;
  }, [
    app.activeCandidateToken,
    app.currentUser?.role,
    app.hrExamSection,
    app.navigate,
    app.route,
    app.selectedExamReportId,
    app.techOpsTab,
  ]);

  useEffect(() => {
    const target = parseRoute(pathname, search, stateRef.current);
    if (!target) return;

    const redirectPath = deniedPath(pathname, stateRef.current.route, userRoleRef.current);
    if (redirectPath) {
      router.replace(redirectPath);
      return;
    }

    if (!sameSnapshot(stateRef.current, target.snapshot)) {
      navigateRef.current(target.route, {
        hrExamSection: target.snapshot.hrExamSection,
        examReportId: target.snapshot.selectedExamReportId,
        techOpsTab: target.snapshot.techOpsTab,
        candidateToken: target.snapshot.activeCandidateToken,
      });
    }
  }, [pathname, router, search]);

  return null;
}

function AssessmentNavigation({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const search = searchParams.toString();
  const currentHref = search ? `${pathname}?${search}` : pathname;

  const onNavigate = useCallback(
    (snapshot: AppRouteSnapshot) => {
      const targetHref = hrefForSnapshot(snapshot);
      if (targetHref !== currentHref) router.push(targetHref);
    },
    [currentHref, router],
  );

  return (
    <AppProvider onNavigate={onNavigate}>
      <RouteSync pathname={pathname} search={search} />
      {children}
      <ToastContainer />
      <PortalQuickSwitcher />
    </AppProvider>
  );
}

export default function AssessmentProviders({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <Suspense fallback={null}>
      <AssessmentNavigation>{children}</AssessmentNavigation>
    </Suspense>
  );
}
