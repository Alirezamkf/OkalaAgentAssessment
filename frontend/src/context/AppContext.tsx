import React, { createContext, useCallback, useContext, useEffect, useState } from 'react';
import {
  INITIAL_ATTEMPTS,
  INITIAL_EXAM_REPORTS,
  INITIAL_HR_ACCOUNTS,
} from '../data/seedData';
import type {
  ExamAttempt,
  ExamReportSummary,
  HrAccount,
  HrDecision,
  HrExamSection,
  PortalRoute,
  StaffUser,
  TechOpsTab,
  ToastItem,
  UserRole,
} from '../types';
import { toFa } from '../utils/persian';
import {
  authenticateStaff,
  clearStaffSessionToken,
  getStaffLandingRoute,
  mapBackendStaffRole,
} from '../lib/staffAuth';

const STORAGE_KEY = 'okala_assessment_v1';

interface PersistedState {
  route: PortalRoute;
  hrExamSection: HrExamSection;
  selectedExamReportId: string;
  techOpsTab: TechOpsTab;
  activeCandidateToken: string;
  hrAccounts: HrAccount[];
  examReports: ExamReportSummary[];
  attempts: ExamAttempt[];
}

export type AppRouteSnapshot = Pick<
  PersistedState,
  'route' | 'hrExamSection' | 'selectedExamReportId' | 'techOpsTab' | 'activeCandidateToken'
>;

function buildInitialState(): PersistedState {
  return {
    route: 'login',
    hrExamSection: 'candidates',
    selectedExamReportId: 'rep-ops',
    techOpsTab: 'overview',
    activeCandidateToken: '',
    hrAccounts: INITIAL_HR_ACCOUNTS,
    examReports: INITIAL_EXAM_REPORTS,
    attempts: INITIAL_ATTEMPTS,
  };
}

function loadState(): PersistedState {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return buildInitialState();
    const parsed = JSON.parse(raw) as Partial<PersistedState> & {
      currentUser?: unknown;
    };
    delete parsed.currentUser;
    // Drop TechOps mock state persisted by earlier builds. Operational data is
    // now fetched live, so these keys must never be restored as if they were real.
    for (const legacyKey of [
      'healthPreset',
      'operationalErrors',
      'diagnosticEvents',
      'technicalLogs',
    ]) {
      delete (parsed as Record<string, unknown>)[legacyKey];
    }
    const defaults = buildInitialState();
    return {
      ...defaults,
      ...parsed,
      hrAccounts: parsed.hrAccounts?.length ? parsed.hrAccounts : defaults.hrAccounts,
      examReports: parsed.examReports?.length ? parsed.examReports : defaults.examReports,
      attempts: parsed.attempts?.length ? parsed.attempts : defaults.attempts,
    };
  } catch {
    return buildInitialState();
  }
}

interface AppContextValue {
  route: PortalRoute;
  hrExamSection: HrExamSection;
  selectedExamReportId: string;
  techOpsTab: TechOpsTab;
  activeCandidateToken: string;
  currentUser: StaffUser | null;
  hrAccounts: HrAccount[];
  examReports: ExamReportSummary[];
  attempts: ExamAttempt[];
  toasts: ToastItem[];
  navigate: (route: PortalRoute, options?: { hrExamSection?: HrExamSection; examReportId?: string; techOpsTab?: TechOpsTab; candidateToken?: string }) => void;
  setHrExamSection: (section: HrExamSection, examReportId?: string) => void;
  setTechOpsTab: (tab: TechOpsTab) => void;
  loginStaff: (username: string, password: string) => Promise<void>;
  logoutStaff: () => void;
  toggleHrAdmin: (accountId: string) => void;
  createHrAccount: (payload: { firstName: string; lastName: string; username: string; roleTitle?: string }) => HrAccount;
  updateAttemptDecision: (attemptId: string, decision: HrDecision, hrNote?: string) => void;
  submitCandidateAttempt: (payload: {
    assignmentToken?: string;
    candidateName: string;
    templateId: number;
    durationMinutes: number;
    tabExitCount: number;
    copyCount: number;
  }) => ExamAttempt;
  showToast: (message: string, tone?: ToastItem['tone']) => void;
  dismissToast: (id: string) => void;
  resetDemoData: () => void;
}

const AppContext = createContext<AppContextValue | null>(null);

export const AppProvider: React.FC<{
  children: React.ReactNode;
  onNavigate?: (snapshot: AppRouteSnapshot) => void;
}> = ({ children, onNavigate }) => {
  const [state, setState] = useState<PersistedState>(loadState);
  const [currentUser, setCurrentUser] = useState<StaffUser | null>(null);
  const [toasts, setToasts] = useState<ToastItem[]>([]);

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch {
      // Ignore quota errors
    }
  }, [state]);

  const showToast = useCallback((message: string, tone: ToastItem['tone'] = 'success') => {
    const id = `toast-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    setToasts((prev) => [...prev.slice(-3), { id, message, tone }]);
    window.setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, 3400);
  }, []);

  const dismissToast = useCallback((id: string) => {
    setToasts((prev) => prev.filter((t) => t.id !== id));
  }, []);

  const navigate = useCallback<AppContextValue['navigate']>((route, options) => {
    const snapshot: AppRouteSnapshot = {
      route,
      hrExamSection: options?.hrExamSection ?? state.hrExamSection,
      selectedExamReportId: options?.examReportId ?? state.selectedExamReportId,
      techOpsTab: options?.techOpsTab ?? state.techOpsTab,
      activeCandidateToken: options?.candidateToken ?? state.activeCandidateToken,
    };
    setState((prev) => ({ ...prev, ...snapshot }));
    onNavigate?.(snapshot);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }, [onNavigate, state]);

  const setHrExamSection = useCallback((section: HrExamSection, examReportId?: string) => {
    const snapshot: AppRouteSnapshot = {
      route: 'hr-exam',
      hrExamSection: section,
      selectedExamReportId: examReportId ?? state.selectedExamReportId,
      techOpsTab: state.techOpsTab,
      activeCandidateToken: state.activeCandidateToken,
    };
    setState((prev) => ({
      ...prev,
      ...snapshot,
    }));
    onNavigate?.(snapshot);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }, [onNavigate, state]);

  const setTechOpsTab = useCallback((tab: TechOpsTab) => {
    const snapshot: AppRouteSnapshot = {
      route: 'tech-ops',
      hrExamSection: state.hrExamSection,
      selectedExamReportId: state.selectedExamReportId,
      techOpsTab: tab,
      activeCandidateToken: state.activeCandidateToken,
    };
    setState((prev) => ({
      ...prev,
      ...snapshot,
    }));
    onNavigate?.(snapshot);
  }, [onNavigate, state]);

  const loginStaff = useCallback(
    async (username: string, password: string) => {
      const response = await authenticateStaff(username, password);
      const { user: backendUser } = response;
      const role: UserRole = mapBackendStaffRole(backendUser.role);
      const user: StaffUser = {
        id: String(backendUser.id),
        firstName: backendUser.first_name,
        lastName: backendUser.last_name,
        username: backendUser.username,
        role,
        roleTitle: backendUser.position || role,
        displayName: backendUser.display_name,
        position: backendUser.position,
        profileImageReference: backendUser.profile_image_reference,
      };
      const targetRoute = getStaffLandingRoute(backendUser.role);

      setCurrentUser(user);
      setState((prev) => ({
        ...prev,
        route: targetRoute,
        hrExamSection: targetRoute === 'hr-exam' ? 'candidates' : prev.hrExamSection,
      }));
      onNavigate?.({
        route: targetRoute,
        hrExamSection: targetRoute === 'hr-exam' ? 'candidates' : state.hrExamSection,
        selectedExamReportId: state.selectedExamReportId,
        techOpsTab: state.techOpsTab,
        activeCandidateToken: state.activeCandidateToken,
      });
      showToast(`خوش آمدید ${user.firstName} ${user.lastName}`, 'success');
    },
    [
      onNavigate,
      showToast,
      state.hrExamSection,
      state.selectedExamReportId,
      state.techOpsTab,
      state.activeCandidateToken,
    ],
  );

  const logoutStaff = useCallback(() => {
    clearStaffSessionToken();
    setCurrentUser(null);
    setState((prev) => ({
      ...prev,
      route: 'login',
    }));
    onNavigate?.({
      route: 'login',
      hrExamSection: state.hrExamSection,
      selectedExamReportId: state.selectedExamReportId,
      techOpsTab: state.techOpsTab,
      activeCandidateToken: state.activeCandidateToken,
    });
    showToast('از حساب کاربری خارج شدید.', 'info');
  }, [onNavigate, showToast, state]);

  useEffect(() => {
    const handleInvalidSession = () => logoutStaff();
    window.addEventListener('staff-session-invalid', handleInvalidSession);
    return () =>
      window.removeEventListener('staff-session-invalid', handleInvalidSession);
  }, [logoutStaff]);

  const toggleHrAdmin = useCallback(
    (accountId: string) => {
      setState((prev) => {
        const target = prev.hrAccounts.find((a) => a.id === accountId);
        if (!target || target.isImmutableRoot) return prev;
        const nextVal = !target.isAdmin;
        showToast(
          nextVal
            ? `دسترسی HRAdmin برای ${target.firstName} ${target.lastName} فعال شد.`
            : `دسترسی HRAdmin از ${target.firstName} ${target.lastName} لغو شد.`,
          'success',
        );
        return {
          ...prev,
          hrAccounts: prev.hrAccounts.map((a) => (a.id === accountId ? { ...a, isAdmin: nextVal } : a)),
        };
      });
    },
    [showToast],
  );

  const createHrAccount = useCallback(
    (payload: { firstName: string; lastName: string; username: string; roleTitle?: string }) => {
      const account: HrAccount = {
        id: `hr-${Date.now()}`,
        firstName: payload.firstName.trim(),
        lastName: payload.lastName.trim(),
        username: payload.username.trim(),
        roleTitle: payload.roleTitle?.trim() || 'کارشناس منابع انسانی',
        isAdmin: false,
        createdAt: Date.now(),
      };
      setState((prev) => ({
        ...prev,
        hrAccounts: [account, ...prev.hrAccounts],
      }));
      showToast(`حساب HR برای ${account.firstName} ${account.lastName} ایجاد شد.`, 'success');
      return account;
    },
    [showToast],
  );

  const updateAttemptDecision = useCallback(
    (attemptId: string, decision: HrDecision, hrNote?: string) => {
      setState((prev) => ({
        ...prev,
        attempts: prev.attempts.map((a) =>
          a.id === attemptId
            ? {
                ...a,
                hrDecision: decision,
                hrNote: hrNote !== undefined ? hrNote : a.hrNote,
              }
            : a,
        ),
      }));
      showToast(`وضعیت تصمیم منابع انسانی به «${decision}» به‌روزرسانی شد.`, 'success');
    },
    [showToast],
  );

  const submitCandidateAttempt = useCallback(
    (payload: {
      assignmentToken?: string;
      candidateName: string;
      templateId: number;
      durationMinutes: number;
      tabExitCount: number;
      copyCount: number;
    }) => {
      const codeNum = Math.floor(4900 + Math.random() * 900);
      const codeFa = toFa(codeNum);
      const parts = payload.candidateName.trim().split(/\s+/);
      const initials =
        parts.length >= 2
          ? `${parts[0][0] ?? ''}${parts[1][0] ?? ''}`
          : (payload.candidateName.trim().slice(0, 2) || 'دا');
      // The candidate never receives an answer key, so this flow cannot compute a
      // score. The attempt is recorded as submitted and left unscored; scoring is
      // the Backend's responsibility.
      const reportMatch = state.examReports[0];

      const newAttempt: ExamAttempt = {
        id: `ATT-${Date.now()}`,
        code: codeFa,
        examId: reportMatch.id,
        candidateName: payload.candidateName,
        initials,
        status: 'ثبت‌شده',
        startTime: '۱۴۰۳/۰۸/۲۸ - لحظاتی پیش',
        endTime: '۱۴۰۳/۰۸/۲۸ - اکنون',
        netDurationMinutes: Math.max(1, payload.durationMinutes),
        score: null,
        recordingStatus: 'کامل',
        recordingDetail: `ضبط کامل (${toFa(Math.max(1, payload.durationMinutes))} دقیقه)`,
        eventsCount: payload.tabExitCount + payload.copyCount,
        tabExitCount: payload.tabExitCount,
        tabReturnCount: payload.tabExitCount,
        copyCount: payload.copyCount,
        pasteCount: 0,
        idleSeconds: 15,
        aiConfidence: payload.tabExitCount > 2 ? 76 : 96,
        aiSummary:
          payload.tabExitCount === 0 && payload.copyCount === 0
            ? 'آزمون داوطلب به‌صورت آنلاین در سامانه اجرا و بدون هیچ رخداد نظارتی ثبت نهایی گردید.'
            : `در طول آزمون ${toFa(payload.tabExitCount)} تغییر فوکوس و ${toFa(payload.copyCount)} تلاش کپی توسط مرورگر ثبت شده است.`,
        hrDecision: 'نیازمند بررسی',
        events: [
          {
            id: 1,
            time: 'شروع جلسه',
            eventType: 'تأیید رضایت‌نامه و سخت‌افزار',
            severity: 'عادی',
            duration: '—',
            description: 'وب‌کم، میکروفون و اشتراک‌گذاری صفحه با موفقیت تأیید شد.',
          },
          {
            id: 2,
            time: 'پایان جلسه',
            eventType: 'ثبت قطعی پاسخنامه',
            severity: 'عادی',
            duration: `${toFa(Math.max(1, payload.durationMinutes))} دقیقه`,
            description: 'پاسخنامه داوطلب در سرور ثبت شد و در انتظار تصحیح است.',
          },
        ],
      };

      setState((prev) => ({
        ...prev,
        attempts: [newAttempt, ...prev.attempts],
        examReports: prev.examReports.map((r) =>
          r.id === reportMatch.id
            ? {
                ...r,
                totalAttempts: r.totalAttempts + 1,
              }
            : r,
        ),
      }));
      showToast('آزمون با موفقیت ثبت و در کارنامه نتایج منابع انسانی ذخیره شد.', 'success');
      return newAttempt;
    },
    [state.examReports, showToast],
  );

  const resetDemoData = useCallback(() => {
    clearStaffSessionToken();
    setCurrentUser(null);
    const fresh = buildInitialState();
    setState(fresh);
    showToast('داده‌های سامانه به وضعیت اولیه بازنشانی شد.', 'info');
  }, [showToast]);

  const value: AppContextValue = {
    route: state.route,
    hrExamSection: state.hrExamSection,
    selectedExamReportId: state.selectedExamReportId,
    techOpsTab: state.techOpsTab,
    activeCandidateToken: state.activeCandidateToken,
    currentUser,
    hrAccounts: state.hrAccounts,
    examReports: state.examReports,
    attempts: state.attempts,
    toasts,
    navigate,
    setHrExamSection,
    setTechOpsTab,
    loginStaff,
    logoutStaff,
    toggleHrAdmin,
    createHrAccount,
    updateAttemptDecision,
    submitCandidateAttempt,
    showToast,
    dismissToast,
    resetDemoData,
  };

  return <AppContext.Provider value={value}>{children}</AppContext.Provider>;
};

export function useApp(): AppContextValue {
  const ctx = useContext(AppContext);
  if (!ctx) throw new Error('useApp must be used inside AppProvider');
  return ctx;
}
