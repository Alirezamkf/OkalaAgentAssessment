import type {
  DiagnosticsQuery,
  OperationalEvent,
  OperationalEventsPage,
  OperationalSeverity,
  ServiceHealth,
  ServiceStatus,
  TechnicalApiErrorKind,
  TechnicalHealth,
  TechnicalServiceKey,
} from "@/services/technical";

/**
 * Pure state and presentation logic for the Technical Support dashboard.
 *
 * Nothing here performs a request or touches the DOM, so every rule the UI
 * depends on (stale-response rejection, pagination reset, independent failure
 * of the two endpoints, status and detail wording) is testable on its own.
 */

export type LoadStatus = "idle" | "loading" | "ready" | "error";

export interface HealthSlice {
  status: LoadStatus;
  data: TechnicalHealth | null;
  error: TechnicalApiErrorKind | null;
  refreshing: boolean;
  requestId: number;
  lastSuccessAt: string | null;
}

export interface EventsSlice {
  status: LoadStatus;
  page: OperationalEventsPage | null;
  error: TechnicalApiErrorKind | null;
  refreshing: boolean;
  requestId: number;
  query: DiagnosticsQuery;
  lastSuccessAt: string | null;
}

export interface TechnicalOpsState {
  health: HealthSlice;
  events: EventsSlice;
}

export type TechnicalOpsAction =
  | { type: "health/request"; requestId: number }
  | { type: "health/success"; requestId: number; data: TechnicalHealth; at: string }
  | { type: "health/failure"; requestId: number; error: TechnicalApiErrorKind }
  | { type: "events/request"; requestId: number }
  | {
      type: "events/success";
      requestId: number;
      query: DiagnosticsQuery;
      page: OperationalEventsPage;
      at: string;
    }
  | {
      type: "events/failure";
      requestId: number;
      query: DiagnosticsQuery;
      error: TechnicalApiErrorKind;
    }
  | { type: "events/setFilters"; filters: DiagnosticsQuery }
  | { type: "events/setPage"; offset: number };

export const DEFAULT_PAGE_SIZE = 50;

export const initialTechnicalOpsState: TechnicalOpsState = {
  health: {
    status: "idle",
    data: null,
    error: null,
    refreshing: false,
    requestId: 0,
    lastSuccessAt: null,
  },
  events: {
    status: "idle",
    page: null,
    error: null,
    refreshing: false,
    requestId: 0,
    query: { limit: DEFAULT_PAGE_SIZE, offset: 0 },
    lastSuccessAt: null,
  },
};

/** Serialize a query so two structurally equal queries compare as one. */
export function queryKey(query: DiagnosticsQuery): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === "") continue;
    params.set(key, String(value));
  }
  return params.toString();
}

function sameQuery(a: DiagnosticsQuery, b: DiagnosticsQuery): boolean {
  return queryKey(a) === queryKey(b);
}

export function technicalOpsReducer(
  state: TechnicalOpsState,
  action: TechnicalOpsAction,
): TechnicalOpsState {
  switch (action.type) {
    case "health/request": {
      const hasData = state.health.data !== null;
      return {
        ...state,
        health: {
          ...state.health,
          requestId: action.requestId,
          status: hasData ? "ready" : "loading",
          refreshing: hasData,
          error: null,
        },
      };
    }

    case "health/success": {
      // A response for an older request must never overwrite a newer one.
      if (action.requestId !== state.health.requestId) return state;
      return {
        ...state,
        health: {
          status: "ready",
          data: action.data,
          error: null,
          refreshing: false,
          requestId: state.health.requestId,
          lastSuccessAt: action.at,
        },
      };
    }

    case "health/failure": {
      if (action.requestId !== state.health.requestId) return state;
      return {
        ...state,
        health: {
          ...state.health,
          status: "error",
          // No data is kept on failure: a failed check must never be shown as
          // if it were a live result.
          data: null,
          error: action.error,
          refreshing: false,
        },
      };
    }

    case "events/request": {
      const hasPage = state.events.page !== null;
      return {
        ...state,
        events: {
          ...state.events,
          requestId: action.requestId,
          status: hasPage ? "ready" : "loading",
          refreshing: hasPage,
          error: null,
        },
      };
    }

    case "events/success": {
      if (action.requestId !== state.events.requestId) return state;
      // A response for filters the user has already moved away from is stale.
      if (!sameQuery(action.query, state.events.query)) return state;
      return {
        ...state,
        events: {
          ...state.events,
          status: "ready",
          page: action.page,
          error: null,
          refreshing: false,
          lastSuccessAt: action.at,
        },
      };
    }

    case "events/failure": {
      if (action.requestId !== state.events.requestId) return state;
      if (!sameQuery(action.query, state.events.query)) return state;
      return {
        ...state,
        events: {
          ...state.events,
          status: "error",
          page: null,
          error: action.error,
          refreshing: false,
        },
      };
    }

    case "events/setFilters": {
      const next: DiagnosticsQuery = {
        ...action.filters,
        limit: action.filters.limit ?? state.events.query.limit ?? DEFAULT_PAGE_SIZE,
        // Any filter change returns to the first page.
        offset: 0,
      };
      if (sameQuery(next, state.events.query)) return state;
      return {
        ...state,
        events: {
          ...state.events,
          query: next,
          // The previous page belongs to the previous filters.
          page: null,
          status: "loading",
          error: null,
          refreshing: false,
        },
      };
    }

    case "events/setPage": {
      const offset = Math.max(0, action.offset);
      if (offset === (state.events.query.offset ?? 0)) return state;
      return {
        ...state,
        events: {
          ...state.events,
          query: { ...state.events.query, offset },
          page: null,
          status: "loading",
          error: null,
          refreshing: false,
        },
      };
    }

    default:
      return state;
  }
}

// ---------------------------------------------------------------------------
// Presentation helpers
// ---------------------------------------------------------------------------

const PERSIAN_DIGITS = ["۰", "۱", "۲", "۳", "۴", "۵", "۶", "۷", "۸", "۹"];

export function faDigits(value: string | number): string {
  return String(value).replace(/\d/g, (digit) => PERSIAN_DIGITS[Number(digit)]);
}

export interface ServiceDescriptor {
  name: string;
  faTitle: string;
  icon: string;
  description: string;
}

/** Static labels for the four checks the Backend reports. */
export const SERVICE_DESCRIPTORS: Record<TechnicalServiceKey, ServiceDescriptor> = {
  backend: {
    name: "رابط API بک‌اند",
    faTitle: "سرویس اصلی بک‌اند",
    icon: "dns",
    description: "پاسخ‌دهی همین سرویس API که این گزارش را برمی‌گرداند.",
  },
  postgresql: {
    name: "PostgreSQL",
    faTitle: "پایگاه داده اصلی",
    icon: "database",
    description: "آزمون اتصال واقعی و اجرای پرس‌وجوی SELECT 1 روی پایگاه داده.",
  },
  agent_service: {
    name: "سرویس عامل هوشمند",
    faTitle: "سرویس هوش مصنوعی",
    icon: "smart_toy",
    description: "بررسی سلامت عمومی سرویس هوش مصنوعی از مسیر /health.",
  },
  agent_connection: {
    name: "ارتباط بک‌اند با عامل هوشمند",
    faTitle: "ارتباط سرویس اصلی با سرویس هوش مصنوعی",
    icon: "sync_alt",
    description:
      "بررسی پاسخ‌دهی سرویس هوش مصنوعی و آماده بودن اعتبارنامه ارتباط با آن.",
  },
};

export function statusLabelFa(status: ServiceStatus): string {
  if (status === "healthy") return "سالم";
  if (status === "degraded") return "هشدار";
  return "ناسالم";
}

export function statusBadgeClass(status: ServiceStatus): string {
  if (status === "healthy") return "bg-success-light text-success";
  if (status === "degraded") return "bg-warning-light text-warning";
  return "bg-[#FEF2F2] text-error";
}

export function statusDotClass(status: ServiceStatus): string {
  if (status === "healthy") return "bg-success";
  if (status === "degraded") return "bg-warning animate-pulse";
  return "bg-error animate-ping";
}

export function statusBarClass(status: ServiceStatus): string {
  if (status === "healthy") return "bg-success";
  if (status === "degraded") return "bg-warning";
  return "bg-error";
}

const DETAIL_LABELS: Record<string, string> = {
  database_unavailable: "اتصال به پایگاه داده برقرار نشد.",
  database_timeout: "پایگاه داده در زمان مجاز پاسخ نداد.",
  database_slow: "پاسخ پایگاه داده کندتر از حد مجاز بود.",
  agent_not_configured: "سرویس هوش مصنوعی در بک‌اند پیکربندی نشده است.",
  agent_unavailable: "سرویس هوش مصنوعی در دسترس نیست.",
  agent_timeout: "سرویس هوش مصنوعی در زمان مجاز پاسخ نداد.",
  agent_slow: "پاسخ سرویس هوش مصنوعی کندتر از حد مجاز بود.",
  agent_unexpected_status: "سرویس هوش مصنوعی پاسخ غیرمنتظره داد.",
  agent_invalid_response: "پاسخ سرویس هوش مصنوعی قابل تفسیر نبود.",
  agent_not_healthy: "سرویس هوش مصنوعی وضعیت سالم گزارش نکرد.",
  agent_auth_not_configured: "اعتبارنامه ارتباط بک‌اند با سرویس هوش مصنوعی پیکربندی نشده است.",
  dependency_degraded: "وابستگی در وضعیت هشدار است.",
  dependency_unavailable: "وابستگی در دسترس نیست.",
};

/** Turn a Backend detail code into a sentence Technical Support can read. */
export function describeDetail(detail: string | null): string | null {
  if (!detail) return null;
  return DETAIL_LABELS[detail] ?? `کد تشخیصی: ${detail}`;
}

export function formatLatency(latencyMs: number | null): string {
  if (latencyMs === null) return "اندازه‌گیری نشده";
  if (latencyMs >= 1000) return `${faDigits((latencyMs / 1000).toFixed(2))} ثانیه`;
  return `${faDigits(latencyMs.toFixed(latencyMs < 10 ? 2 : 0))} میلی‌ثانیه`;
}

export function formatTimestamp(iso: string | null): string {
  if (!iso) return "—";
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  try {
    return new Intl.DateTimeFormat("fa-IR", {
      dateStyle: "short",
      timeStyle: "medium",
    }).format(parsed);
  } catch {
    return parsed.toISOString();
  }
}

export function formatClock(iso: string | null): string {
  if (!iso) return "—";
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  try {
    return new Intl.DateTimeFormat("fa-IR", { timeStyle: "medium" }).format(parsed);
  } catch {
    return parsed.toISOString();
  }
}

export function severityLabelFa(severity: OperationalSeverity): string {
  if (severity === "error") return "خطا";
  if (severity === "warning") return "هشدار";
  return "اطلاع";
}

export function severityBadgeClass(severity: OperationalSeverity): string {
  if (severity === "error") return "bg-[#FEF2F2] text-error";
  if (severity === "warning") return "bg-warning-light text-warning";
  return "bg-info-light text-info";
}

const CATEGORY_LABELS: Record<string, string> = {
  application_error: "خطای برنامه",
  database_error: "خطای پایگاه داده",
  agent_service_error: "خطای سرویس هوش مصنوعی",
  authentication_failure: "خطای احراز هویت",
  authorization_failure: "خطای مجوز دسترسی",
  availability_transition: "تغییر وضعیت دسترسی",
};

export function categoryLabelFa(category: string): string {
  return CATEGORY_LABELS[category] ?? category;
}

const EVENT_SERVICE_LABELS: Record<string, string> = {
  backend: "بک‌اند اصلی",
  postgresql: "PostgreSQL",
  agent_service: "سرویس هوش مصنوعی",
};

export function eventServiceLabelFa(service: string): string {
  return EVENT_SERVICE_LABELS[service] ?? service;
}

export interface ServiceCardView {
  key: TechnicalServiceKey;
  descriptor: ServiceDescriptor;
  health: ServiceHealth;
}

/** Build the service cards from the response, in the Backend's own order. */
export function buildServiceCards(
  health: TechnicalHealth | null,
): ServiceCardView[] {
  if (!health) return [];
  return (Object.keys(SERVICE_DESCRIPTORS) as TechnicalServiceKey[]).map((key) => ({
    key,
    descriptor: SERVICE_DESCRIPTORS[key],
    health: health.services[key],
  }));
}

export interface OverviewBanner {
  tone: "success" | "warning" | "error";
  bg: string;
  icon: string;
  iconColor: string;
  title: string;
  desc: string;
}

/** Overall banner, derived only from the reported statuses. */
export function buildOverviewBanner(health: TechnicalHealth | null): OverviewBanner {
  if (!health) {
    return {
      tone: "warning",
      bg: "bg-surface-card border-border-hairline",
      icon: "hourglass_empty",
      iconColor: "text-text-muted",
      title: "وضعیت سلامت هنوز دریافت نشده است",
      desc: "برای مشاهده وضعیت لحظه‌ای، درخواست سلامت را اجرا کنید.",
    };
  }

  const degraded = (Object.keys(health.services) as TechnicalServiceKey[]).filter(
    (key) => health.services[key].status !== "healthy",
  );

  if (health.status === "healthy") {
    return {
      tone: "success",
      bg: "bg-success-light/85 border-success/30",
      icon: "check_circle",
      iconColor: "text-success",
      title: "تمامی بررسی‌های زیرساخت در وضعیت سالم قرار دارند",
      desc: "پایگاه داده، سرویس Agent و ارتباط Backend با آن با موفقیت پاسخ دادند.",
    };
  }

  if (health.status === "degraded") {
    return {
      tone: "warning",
      bg: "bg-[#FFF8EB] border-warning/35",
      icon: "warning",
      iconColor: "text-warning",
      title: "هشدار: بخشی از زیرساخت در وضعیت تخریب‌شده قرار دارد",
      desc:
        degraded.length > 0
          ? `بررسی‌های غیرسالم: ${degraded
              .map((key) => SERVICE_DESCRIPTORS[key].name)
              .join("، ")}`
          : "حداقل یکی از بررسی‌ها وضعیت هشدار گزارش کرده است.",
    };
  }

  return {
    tone: "error",
    bg: "bg-[#FEF2F2] border-error/30",
    icon: "gpp_bad",
    iconColor: "text-error",
    title: "هشدار بحرانی: زیرساخت در وضعیت ناسالم است",
    desc:
      degraded.length > 0
        ? `بررسی‌های ناموفق: ${degraded
            .map((key) => SERVICE_DESCRIPTORS[key].name)
            .join("، ")}`
        : "حداقل یکی از بررسی‌ها ناموفق بوده است.",
  };
}

export function eventCountBySeverity(
  events: OperationalEvent[],
  severity: OperationalSeverity,
): number {
  return events.filter((event) => event.severity === severity).length;
}

export function pageWindow(page: OperationalEventsPage | null): {
  from: number;
  to: number;
  total: number;
  hasPrevious: boolean;
  hasNext: boolean;
} {
  if (!page) {
    return { from: 0, to: 0, total: 0, hasPrevious: false, hasNext: false };
  }
  const count = page.events.length;
  return {
    from: count === 0 ? 0 : page.offset + 1,
    to: page.offset + count,
    total: page.total,
    hasPrevious: page.offset > 0,
    hasNext: page.offset + page.limit < page.total,
  };
}
