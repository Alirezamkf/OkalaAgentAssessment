export type PortalRoute =
  | 'login'
  | 'portal-home'
  | 'hr-management'
  | 'hr-exam'
  | 'tech-ops'
  | 'candidate';

export type HrExamSection = 'candidates' | 'templates' | 'results' | 'exam-report';

export type TechOpsTab = 'overview' | 'services' | 'errors' | 'events';

export type UserRole = 'HRManagement' | 'HRAdmin' | 'HR' | 'TechnicalOps';

export interface StaffUser {
  id: string;
  firstName: string;
  lastName: string;
  username: string;
  role: UserRole;
  roleTitle: string;
  displayName?: string | null;
  position?: string;
  profileImageReference?: string | null;
}

export interface HrAccount {
  id: string;
  firstName: string;
  lastName: string;
  username: string;
  roleTitle: string;
  avatarUrl?: string;
  isImmutableRoot?: boolean;
  isAdmin: boolean;
  createdAt: number;
}

export interface QuestionOption {
  id: string;
  text: string;
  isCorrect: boolean;
}

export interface TemplateQuestion {
  id: string;
  topic: string;
  points: number;
  type: 'single' | 'multi';
  prompt: string;
  imageName?: string;
  imageSize?: string;
  imageDataUrl?: string;
  options: QuestionOption[];
  explanation?: string;
}

export interface ExamTemplate {
  id: string;
  code: string;
  title: string;
  subtitle: string;
  icon: string;
  durationMinutes: number;
  questionCount: number;
  questions: TemplateQuestion[];
  topicDistribution: { label: string; percentage: number; count: number }[];
}

export type CandidateExamStatus = 'pending' | 'in_progress' | 'completed' | 'canceled';

export interface CandidateAssignment {
  id: string;
  candidateName: string;
  contact: string;
  initials: string;
  templateId: string;
  templateTitle: string;
  templateSubtitle: string;
  expiryHours: number;
  expiryLabel: string;
  durationMinutes: number;
  questionCount: number;
  status: CandidateExamStatus;
  inviteToken: string;
  inviteUrl: string;
}

export type AttemptStatus = 'ثبت‌شده' | 'اتمام زمان' | 'قطع‌شده' | 'شروع‌نشده' | 'لغوشده';
export type RecordingStatus = 'کامل' | 'ناقص' | 'ندارد';
export type HrDecision = 'پذیرفته‌شده' | 'ردشده' | 'نیازمند بررسی' | 'نامشخص';

export interface AttemptEventLogItem {
  id: number;
  time: string;
  eventType: string;
  severity: 'عادی' | 'هشدار' | 'خطا';
  duration: string;
  description: string;
}

export interface ExamAttempt {
  id: string;
  code: string;
  examId: string;
  candidateName: string;
  initials: string;
  status: AttemptStatus;
  startTime: string;
  endTime: string;
  netDurationMinutes: number | null;
  score: number | null;
  recordingStatus: RecordingStatus;
  recordingDetail: string;
  eventsCount: number;
  tabExitCount: number;
  tabReturnCount: number;
  copyCount: number;
  pasteCount: number;
  idleSeconds: number;
  aiConfidence: number;
  aiSummary: string;
  hrDecision: HrDecision;
  hrNote?: string;
  events: AttemptEventLogItem[];
}

export interface ExamReportSummary {
  id: string;
  templateCode: string;
  title: string;
  icon: string;
  statusBadge: string;
  totalAttempts: number;
  avgScore: number;
  incompleteCount: number;
  inProgressCount: number;
  successCount: number;
  criticalCount: number;
}

export type HealthPreset = 'all-healthy' | 'agent-lag' | 'backend-down';

export type TechServiceId = 'frontend' | 'backend' | 'agent' | 'database';

export interface TechServiceInfo {
  id: TechServiceId;
  name: string;
  faTitle: string;
  version: string;
  description: string;
  icon: string;
  runtimeLabel: string;
  status: 'healthy' | 'warning' | 'down';
  statusText: string;
  subtext: string;
  metric1Label: string;
  metric1Value: string;
  metric2Label: string;
  metric2Value: string;
  metric3Label: string;
  metric3Value: string;
  podName: string;
  dependencies: {
    title: string;
    channel: string;
    status: string;
    statusTone: 'success' | 'warning' | 'error';
    latency: string;
    fillPct: number;
  }[];
  recentHealthErrors: {
    time: string;
    badge: string;
    badgeTone: 'error' | 'warning';
    message: string;
    source: string;
    reaction: string;
    reactionTone: 'warning' | 'info';
  }[];
}

export interface OperationalErrorItem {
  id: string;
  time: string;
  service: string;
  serviceKey: string;
  severity: 'Critical' | 'Error' | 'Warning';
  title: string;
  status: 'در انتظار بررسی' | 'در حال پیگیری' | 'رفع‌شده';
  fullService: string;
  timestampFull: string;
  statusLine: string;
  stackTrace: string;
  maskedIp: string;
  maskedSession: string;
  retries: string;
}

export interface DiagnosticEventItem {
  id: string;
  corrId: string;
  time: string;
  dayLabel: string;
  timestampFull: string;
  service: string;
  serviceKey: string;
  serviceIcon: string;
  serviceRuntime: string;
  eventType: string;
  eventTypeKey: 'error' | 'network' | 'record' | 'status';
  severity: 'Critical' | 'Error' | 'Warning' | 'Info';
  severityFa: string;
  summaryTitle: string;
  summaryMono: string;
  errorCode: string;
  investigationStatus: 'در انتظار بررسی تیم پشتیبانی فنی' | 'در حال پیگیری تیم فنی' | 'بررسی شد و رفع گردید';
  trace: string;
}

export interface TechnicalLogItem {
  id: string;
  time: string;
  service: string;
  event: string;
  eventFa: string;
  severity: 'Info' | 'Warning' | 'Error';
  status: 'ثبت موفق' | 'نیازمند تحلیل';
  details: string;
  maskedSession: string;
  maskedIp: string;
}

export interface ToastItem {
  id: string;
  message: string;
  tone?: 'success' | 'info' | 'warning' | 'error';
}
