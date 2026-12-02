import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import {
  INITIAL_ATTEMPTS,
  INITIAL_CANDIDATE_ASSIGNMENTS,
  INITIAL_DIAGNOSTIC_EVENTS,
  INITIAL_EXAM_REPORTS,
  INITIAL_HR_ACCOUNTS,
  INITIAL_OPERATIONAL_ERRORS,
  INITIAL_TECH_SERVICES,
  INITIAL_TECHNICAL_LOGS,
  INITIAL_TEMPLATES,
} from '../data/seedData';
import type {
  CandidateAssignment,
  DiagnosticEventItem,
  ExamAttempt,
  ExamReportSummary,
  ExamTemplate,
  HealthPreset,
  HrAccount,
  HrDecision,
  HrExamSection,
  OperationalErrorItem,
  PortalRoute,
  StaffUser,
  TechnicalLogItem,
  TechOpsTab,
  TechServiceInfo,
  ToastItem,
  UserRole,
} from '../types';
import { toFa } from '../utils/persian';

const STORAGE_KEY = 'okala_assessment_v1';

interface PersistedState {
  route: PortalRoute;
  hrExamSection: HrExamSection;
  selectedExamReportId: string;
  techOpsTab: TechOpsTab;
  activeCandidateToken: string;
  currentUser: StaffUser | null;
  hrAccounts: HrAccount[];
  templates: ExamTemplate[];
  assignments: CandidateAssignment[];
  examReports: ExamReportSummary[];
  attempts: ExamAttempt[];
  healthPreset: HealthPreset;
  operationalErrors: OperationalErrorItem[];
  diagnosticEvents: DiagnosticEventItem[];
  technicalLogs: TechnicalLogItem[];
}

export type AppRouteSnapshot = Pick<
  PersistedState,
  'route' | 'hrExamSection' | 'selectedExamReportId' | 'techOpsTab' | 'activeCandidateToken'
>;

function getDefaultUser(role: UserRole = 'HRManagement'): StaffUser {
  if (role === 'TechnicalOps') {
    return {
      id: 'tech-1',
      firstName: 'آرش',
      lastName: 'کاظمی',
      username: 'tech_ops_lead',
      role: 'TechnicalOps',
      roleTitle: 'مدیر فنی عملیات',
    };
  }
  if (role === 'HR') {
    return {
      id: 'hr-3',
      firstName: 'مریم',
      lastName: 'صادقی',
      username: 'm.sadeghi',
      role: 'HR',
      roleTitle: 'کارشناس سنجش شایستگی',
    };
  }
  return {
    id: 'hr-1',
    firstName: 'سارا',
    lastName: 'حسینی',
    username: 's.hosseini',
    role: 'HRManagement',
    roleTitle: 'HRManagement',
  };
}

function buildInitialState(): PersistedState {
  return {
    route: 'login',
    hrExamSection: 'candidates',
    selectedExamReportId: 'rep-ops',
    techOpsTab: 'overview',
    activeCandidateToken: INITIAL_CANDIDATE_ASSIGNMENTS[0].inviteToken,
    currentUser: getDefaultUser('HRManagement'),
    hrAccounts: INITIAL_HR_ACCOUNTS,
    templates: INITIAL_TEMPLATES,
    assignments: INITIAL_CANDIDATE_ASSIGNMENTS,
    examReports: INITIAL_EXAM_REPORTS,
    attempts: INITIAL_ATTEMPTS,
    healthPreset: 'agent-lag',
    operationalErrors: INITIAL_OPERATIONAL_ERRORS,
    diagnosticEvents: INITIAL_DIAGNOSTIC_EVENTS,
    technicalLogs: INITIAL_TECHNICAL_LOGS,
  };
}

function loadState(): PersistedState {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return buildInitialState();
    const parsed = JSON.parse(raw) as Partial<PersistedState>;
    const defaults = buildInitialState();
    return {
      ...defaults,
      ...parsed,
      hrAccounts: parsed.hrAccounts?.length ? parsed.hrAccounts : defaults.hrAccounts,
      templates: parsed.templates?.length ? parsed.templates : defaults.templates,
      assignments: parsed.assignments?.length ? parsed.assignments : defaults.assignments,
      examReports: parsed.examReports?.length ? parsed.examReports : defaults.examReports,
      attempts: parsed.attempts?.length ? parsed.attempts : defaults.attempts,
      operationalErrors: parsed.operationalErrors?.length ? parsed.operationalErrors : defaults.operationalErrors,
      diagnosticEvents: parsed.diagnosticEvents?.length ? parsed.diagnosticEvents : defaults.diagnosticEvents,
      technicalLogs: parsed.technicalLogs?.length ? parsed.technicalLogs : defaults.technicalLogs,
    };
  } catch {
    return buildInitialState();
  }
}

function applyPresetToServices(preset: HealthPreset): TechServiceInfo[] {
  const base = INITIAL_TECH_SERVICES.map((s) => ({
    ...s,
    dependencies: s.dependencies.map((d) => ({ ...d })),
    recentHealthErrors: s.recentHealthErrors.map((e) => ({ ...e })),
  }));

  if (preset === 'all-healthy') {
    return base.map((s) => {
      if (s.id === 'agent') {
        return {
          ...s,
          status: 'healthy',
          statusText: 'سالم',
          subtext: 'پایپ‌لاین ارزیابی بدون تاخیر فعال است',
          metric1Label: 'زمان پاسخ‌دهی (Lag):',
          metric1Value: '۹۲ میلی‌ثانیه',
          metric3Value: '۰ پردازش در انتظار',
          dependencies: s.dependencies.map((d) => ({
            ...d,
            status: 'پایدار',
            statusTone: 'success' as const,
            fillPct: 97,
          })),
        };
      }
      return { ...s, status: 'healthy', statusText: 'سالم' };
    });
  }

  if (preset === 'backend-down') {
    return base.map((s) => {
      if (s.id === 'backend') {
        return {
          ...s,
          status: 'down',
          statusText: 'عدم دسترسی / بحرانی',
          subtext: 'خطای ارتباط گیت‌وی هسته (503 Service Unavailable)',
          metric1Value: 'Timeout (۵۰۰۰ms)',
          metric3Value: '۰ اتصال فعال',
          dependencies: s.dependencies.map((d, idx) =>
            idx === 2
              ? { ...d, status: 'قطع ارتباط', statusTone: 'error' as const, latency: 'Timeout', fillPct: 18 }
              : { ...d, status: 'پاسخ‌گو با خطا', statusTone: 'warning' as const, fillPct: 52 },
          ),
        };
      }
      if (s.id === 'agent') {
        return {
          ...s,
          status: 'warning',
          statusText: 'با مشکل / هشدار',
          subtext: 'وابستگی گیت‌وی مرکزی دچار اختلال است',
        };
      }
      return s;
    });
  }

  return base;
}

interface AppContextValue {
  route: PortalRoute;
  hrExamSection: HrExamSection;
  selectedExamReportId: string;
  techOpsTab: TechOpsTab;
  activeCandidateToken: string;
  currentUser: StaffUser | null;
  hrAccounts: HrAccount[];
  templates: ExamTemplate[];
  assignments: CandidateAssignment[];
  examReports: ExamReportSummary[];
  attempts: ExamAttempt[];
  healthPreset: HealthPreset;
  techServices: TechServiceInfo[];
  operationalErrors: OperationalErrorItem[];
  diagnosticEvents: DiagnosticEventItem[];
  technicalLogs: TechnicalLogItem[];
  toasts: ToastItem[];
  navigate: (route: PortalRoute, options?: { hrExamSection?: HrExamSection; examReportId?: string; techOpsTab?: TechOpsTab; candidateToken?: string }) => void;
  setHrExamSection: (section: HrExamSection, examReportId?: string) => void;
  setTechOpsTab: (tab: TechOpsTab) => void;
  loginStaff: (username: string, role?: UserRole) => void;
  logoutStaff: () => void;
  toggleHrAdmin: (accountId: string) => void;
  createHrAccount: (payload: { firstName: string; lastName: string; username: string; roleTitle?: string }) => HrAccount;
  isTemplateLocked: (templateId: string) => boolean;
  createTemplate: (template: Omit<ExamTemplate, 'id' | 'code'>) => ExamTemplate;
  updateTemplate: (templateId: string, updated: Partial<ExamTemplate>) => void;
  renameTemplate: (templateId: string, newTitle: string) => void;
  deleteTemplate: (templateId: string) => boolean;
  createAssignment: (payload: {
    candidateName: string;
    contact: string;
    templateId: string;
    expiryHours: number;
    durationMinutes: number;
  }) => CandidateAssignment;
  cancelAssignment: (assignmentId: string) => void;
  updateAttemptDecision: (attemptId: string, decision: HrDecision, hrNote?: string) => void;
  submitCandidateAttempt: (payload: {
    assignmentToken?: string;
    candidateName: string;
    templateId: string;
    score: number;
    durationMinutes: number;
    tabExitCount: number;
    copyCount: number;
  }) => ExamAttempt;
  setHealthPreset: (preset: HealthPreset) => void;
  updateOperationalErrorStatus: (id: string, status: OperationalErrorItem['status']) => void;
  updateDiagnosticStatus: (id: string, status: DiagnosticEventItem['investigationStatus']) => void;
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
    (username: string, explicitRole?: UserRole) => {
      const normalized = username.trim().toLowerCase();
      let role: UserRole = explicitRole ?? 'HR';
      if (!explicitRole) {
        if (normalized.includes('tech') || normalized.includes('ops') || normalized === 'arash.kazemi') {
          role = 'TechnicalOps';
        } else if (
          normalized.includes('manage') ||
          normalized.includes('admin') ||
          normalized === 's.hosseini' ||
          normalized === 'sara.hosseini'
        ) {
          role = 'HRManagement';
        } else {
          role = 'HR';
        }
      }

      const matchedHr = state.hrAccounts.find((h) => h.username.toLowerCase() === normalized);
      const user: StaffUser = matchedHr
        ? {
            id: matchedHr.id,
            firstName: matchedHr.firstName,
            lastName: matchedHr.lastName,
            username: matchedHr.username,
            role: matchedHr.isImmutableRoot ? 'HRManagement' : matchedHr.isAdmin ? 'HRAdmin' : 'HR',
            roleTitle: matchedHr.isImmutableRoot ? 'HRManagement' : matchedHr.roleTitle,
          }
        : getDefaultUser(role);

      const targetRoute: PortalRoute =
        role === 'TechnicalOps'
          ? 'tech-ops'
          : role === 'HRManagement' || role === 'HRAdmin'
            ? 'portal-home'
            : 'hr-exam';

      setState((prev) => ({
        ...prev,
        currentUser: user,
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
      state.activeCandidateToken,
      state.hrAccounts,
      state.hrExamSection,
      state.selectedExamReportId,
      state.techOpsTab,
    ],
  );

  const logoutStaff = useCallback(() => {
    setState((prev) => ({
      ...prev,
      route: 'login',
      currentUser: null,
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

  const isTemplateLocked = useCallback(
    (templateId: string) => {
      if (templateId === 'backend') return true;
      return state.assignments.some((a) => a.templateId === templateId && a.status === 'in_progress');
    },
    [state.assignments],
  );

  const createTemplate = useCallback(
    (template: Omit<ExamTemplate, 'id' | 'code'>) => {
      const id = `tpl-${Date.now()}`;
      const code = `TMP-${toFa(Math.floor(8100 + Math.random() * 899))}`;
      const created: ExamTemplate = {
        ...template,
        id,
        code,
        questionCount: template.questions.length,
      };
      setState((prev) => ({
        ...prev,
        templates: [created, ...prev.templates],
      }));
      showToast(`قالب جدید «${created.title}» ذخیره شد.`, 'success');
      return created;
    },
    [showToast],
  );

  const updateTemplate = useCallback(
    (templateId: string, updated: Partial<ExamTemplate>) => {
      setState((prev) => ({
        ...prev,
        templates: prev.templates.map((t) =>
          t.id === templateId
            ? {
                ...t,
                ...updated,
                questionCount: updated.questions ? updated.questions.length : updated.questionCount ?? t.questionCount,
              }
            : t,
        ),
      }));
      showToast('تغییرات قالب آزمون با موفقیت ذخیره شد.', 'success');
    },
    [showToast],
  );

  const renameTemplate = useCallback(
    (templateId: string, newTitle: string) => {
      setState((prev) => ({
        ...prev,
        templates: prev.templates.map((t) => (t.id === templateId ? { ...t, title: newTitle.trim() } : t)),
      }));
      showToast(`نام قالب به «${newTitle.trim()}» تغییر یافت.`, 'success');
    },
    [showToast],
  );

  const deleteTemplate = useCallback(
    (templateId: string) => {
      if (isTemplateLocked(templateId)) {
        showToast('قالب دارای آزمون فعال غیرقابل حذف است.', 'warning');
        return false;
      }
      setState((prev) => ({
        ...prev,
        templates: prev.templates.filter((t) => t.id !== templateId),
      }));
      showToast('قالب آزمون با موفقیت حذف گردید.', 'success');
      return true;
    },
    [isTemplateLocked, showToast],
  );

  const createAssignment = useCallback(
    (payload: {
      candidateName: string;
      contact: string;
      templateId: string;
      expiryHours: number;
      durationMinutes: number;
    }) => {
      const tpl = state.templates.find((t) => t.id === payload.templateId) ?? state.templates[0];
      const parts = payload.candidateName.trim().split(/\s+/);
      const initials =
        parts.length >= 2
          ? `${parts[0][0] ?? ''}${parts[1][0] ?? ''}`
          : (payload.candidateName.trim().slice(0, 2) || 'دا');
      const token = `${Math.random().toString(36).slice(2, 6)}-${Math.floor(1000 + Math.random() * 8999)}`;
      const expiryLabel =
        payload.expiryHours === 168 ? '۷ روز مانده' : `${toFa(payload.expiryHours)} ساعت مانده`;
      const created: CandidateAssignment = {
        id: `cand-${Date.now()}`,
        candidateName: payload.candidateName.trim(),
        contact: payload.contact.trim() || 'candidate@okala.ir',
        initials,
        templateId: tpl.id,
        templateTitle: tpl.title.split('(')[0].trim(),
        templateSubtitle: tpl.subtitle,
        expiryHours: payload.expiryHours,
        expiryLabel,
        durationMinutes: payload.durationMinutes,
        questionCount: tpl.questionCount,
        status: 'pending',
        inviteToken: token,
        inviteUrl: `https://okala.ir/exam/inv/${token}`,
      };
      setState((prev) => ({
        ...prev,
        assignments: [created, ...prev.assignments],
      }));
      showToast(`لینک آزمون برای ${created.candidateName} ایجاد شد.`, 'success');
      return created;
    },
    [state.templates, showToast],
  );

  const cancelAssignment = useCallback(
    (assignmentId: string) => {
      setState((prev) => ({
        ...prev,
        assignments: prev.assignments.map((a) =>
          a.id === assignmentId
            ? { ...a, status: 'canceled', expiryHours: 0, expiryLabel: 'لغوشده' }
            : a,
        ),
      }));
      showToast('آزمون داوطلب با موفقیت لغو شد.', 'info');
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
      templateId: string;
      score: number;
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
      const reportMatch =
        state.examReports.find((r) =>
          payload.templateId === 'react'
            ? r.id === 'rep-react'
            : payload.templateId === 'qa'
              ? r.id === 'rep-qa'
              : payload.templateId === 'bi'
                ? r.id === 'rep-bi'
                : r.id === 'rep-ops',
        ) ?? state.examReports[0];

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
        score: payload.score,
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
        hrDecision: payload.score >= 70 ? 'نیازمند بررسی' : 'ردشده',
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
            description: `پاسخنامه با نمره ${toFa(payload.score)} از ۱۰۰ در سرور ثبت شد.`,
          },
        ],
      };

      setState((prev) => ({
        ...prev,
        attempts: [newAttempt, ...prev.attempts],
        assignments: payload.assignmentToken
          ? prev.assignments.map((a) =>
              a.inviteToken === payload.assignmentToken
                ? { ...a, status: 'completed', expiryHours: 0, expiryLabel: 'تکمیل‌شده' }
                : a,
            )
          : prev.assignments,
        examReports: prev.examReports.map((r) =>
          r.id === reportMatch.id
            ? {
                ...r,
                totalAttempts: r.totalAttempts + 1,
                successCount: payload.score >= 70 ? r.successCount + 1 : r.successCount,
                avgScore: Number(
                  (((r.avgScore * r.totalAttempts + payload.score) / (r.totalAttempts + 1))).toFixed(1),
                ),
              }
            : r,
        ),
      }));
      showToast('آزمون با موفقیت ثبت و در کارنامه نتایج منابع انسانی ذخیره شد.', 'success');
      return newAttempt;
    },
    [state.examReports, showToast],
  );

  const setHealthPreset = useCallback(
    (preset: HealthPreset) => {
      setState((prev) => ({ ...prev, healthPreset: preset }));
      const label =
        preset === 'all-healthy'
          ? 'همه سرویس‌ها سالم'
          : preset === 'agent-lag'
            ? 'تاخیر سرویس Agent'
            : 'قطع کامل Backend';
      showToast(`حالت شبیه‌ساز زیرساخت: ${label}`, preset === 'all-healthy' ? 'success' : 'warning');
    },
    [showToast],
  );

  const updateOperationalErrorStatus = useCallback(
    (id: string, status: OperationalErrorItem['status']) => {
      setState((prev) => ({
        ...prev,
        operationalErrors: prev.operationalErrors.map((e) => (e.id === id ? { ...e, status } : e)),
      }));
      showToast(`وضعیت خطای ${id} به «${status}» تغییر یافت.`, 'success');
    },
    [showToast],
  );

  const updateDiagnosticStatus = useCallback(
    (id: string, investigationStatus: DiagnosticEventItem['investigationStatus']) => {
      setState((prev) => ({
        ...prev,
        diagnosticEvents: prev.diagnosticEvents.map((e) =>
          e.id === id ? { ...e, investigationStatus } : e,
        ),
      }));
      showToast(`وضعیت پیگیری ${id} به‌روزرسانی شد.`, 'success');
    },
    [showToast],
  );

  const resetDemoData = useCallback(() => {
    const fresh = buildInitialState();
    setState(fresh);
    showToast('داده‌های سامانه به وضعیت اولیه بازنشانی شد.', 'info');
  }, [showToast]);

  const techServices = useMemo(() => applyPresetToServices(state.healthPreset), [state.healthPreset]);

  const value: AppContextValue = {
    route: state.route,
    hrExamSection: state.hrExamSection,
    selectedExamReportId: state.selectedExamReportId,
    techOpsTab: state.techOpsTab,
    activeCandidateToken: state.activeCandidateToken,
    currentUser: state.currentUser,
    hrAccounts: state.hrAccounts,
    templates: state.templates,
    assignments: state.assignments,
    examReports: state.examReports,
    attempts: state.attempts,
    healthPreset: state.healthPreset,
    techServices,
    operationalErrors: state.operationalErrors,
    diagnosticEvents: state.diagnosticEvents,
    technicalLogs: state.technicalLogs,
    toasts,
    navigate,
    setHrExamSection,
    setTechOpsTab,
    loginStaff,
    logoutStaff,
    toggleHrAdmin,
    createHrAccount,
    isTemplateLocked,
    createTemplate,
    updateTemplate,
    renameTemplate,
    deleteTemplate,
    createAssignment,
    cancelAssignment,
    updateAttemptDecision,
    submitCandidateAttempt,
    setHealthPreset,
    updateOperationalErrorStatus,
    updateDiagnosticStatus,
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
