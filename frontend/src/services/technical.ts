import { authenticatedApiRequest } from "@/lib/staffAuth";

/**
 * Technical Support operational API client.
 *
 * Mirrors the Backend contracts exactly:
 *   GET /api/v1/technical/health
 *   GET /api/v1/technical/diagnostics
 *
 * Every value here comes from the Backend response. Nothing is derived,
 * estimated, or defaulted: a field the Backend does not return stays `null`
 * and the UI renders it as unavailable.
 */

export type ServiceStatus = "healthy" | "degraded" | "unhealthy";

export interface ServiceHealth {
  status: ServiceStatus;
  latency_ms: number | null;
  detail: string | null;
}

/** The four checks the Backend reports, in the order the UI lists them. */
export const TECHNICAL_SERVICE_KEYS = [
  "backend",
  "postgresql",
  "agent_service",
  "agent_connection",
] as const;

export type TechnicalServiceKey = (typeof TECHNICAL_SERVICE_KEYS)[number];

export interface TechnicalHealth {
  status: ServiceStatus;
  service: "backend";
  checked_at: string;
  duration_ms: number;
  services: Record<TechnicalServiceKey, ServiceHealth>;
}

export type OperationalSeverity = "info" | "warning" | "error";

export type OperationalService = "backend" | "postgresql" | "agent_service";

export type OperationalCategory =
  | "application_error"
  | "database_error"
  | "agent_service_error"
  | "authentication_failure"
  | "authorization_failure"
  | "availability_transition";

export interface OperationalEvent {
  event_id: string;
  timestamp: string;
  severity: OperationalSeverity;
  service: string;
  category: string;
  message: string;
  correlation_fingerprint: string | null;
  http_status: number | null;
  error_type: string | null;
}

export interface OperationalEventsPage {
  events: OperationalEvent[];
  total: number;
  limit: number;
  offset: number;
}

export interface TechnicalDiagnostics extends TechnicalHealth {
  diagnostics_scope: "operational";
  events: OperationalEventsPage;
}

/**
 * Query parameters accepted by the diagnostics route.
 *
 * `correlation_id` is the raw value the user typed. The Backend hashes it
 * before matching, so the browser must send it unchanged.
 */
export interface DiagnosticsQuery {
  severity?: OperationalSeverity;
  service?: OperationalService;
  category?: OperationalCategory;
  since?: string;
  until?: string;
  correlation_id?: string;
  limit?: number;
  offset?: number;
}

export type TechnicalApiErrorKind =
  | "unauthorized"
  | "forbidden"
  | "network"
  | "service"
  | "invalid-response";

export class TechnicalApiError extends Error {
  constructor(
    readonly kind: TechnicalApiErrorKind,
    readonly status: number,
  ) {
    super(kind);
    this.name = "TechnicalApiError";
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function parseStatus(value: unknown): ServiceStatus {
  if (value === "healthy" || value === "degraded" || value === "unhealthy") {
    return value;
  }
  throw new TechnicalApiError("invalid-response", 502);
}

function parseNullableNumber(value: unknown): number | null {
  if (value === null || value === undefined) return null;
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new TechnicalApiError("invalid-response", 502);
  }
  return value;
}

function parseNullableString(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  if (typeof value !== "string") {
    throw new TechnicalApiError("invalid-response", 502);
  }
  return value;
}

function parseServiceHealth(value: unknown): ServiceHealth {
  if (!isRecord(value)) throw new TechnicalApiError("invalid-response", 502);
  return {
    status: parseStatus(value.status),
    latency_ms: parseNullableNumber(value.latency_ms),
    detail: parseNullableString(value.detail),
  };
}

function parseHealthPayload(payload: unknown): TechnicalHealth {
  if (!isRecord(payload) || payload.service !== "backend") {
    throw new TechnicalApiError("invalid-response", 502);
  }
  if (typeof payload.checked_at !== "string" || payload.checked_at.length === 0) {
    throw new TechnicalApiError("invalid-response", 502);
  }
  const durationMs = payload.duration_ms;
  if (typeof durationMs !== "number" || !Number.isFinite(durationMs)) {
    throw new TechnicalApiError("invalid-response", 502);
  }
  if (!isRecord(payload.services)) {
    throw new TechnicalApiError("invalid-response", 502);
  }

  const services = {} as Record<TechnicalServiceKey, ServiceHealth>;
  for (const key of TECHNICAL_SERVICE_KEYS) {
    services[key] = parseServiceHealth(payload.services[key]);
  }

  return {
    status: parseStatus(payload.status),
    service: "backend",
    checked_at: payload.checked_at,
    duration_ms: durationMs,
    services,
  };
}

function parseOperationalEvent(value: unknown): OperationalEvent {
  if (!isRecord(value)) throw new TechnicalApiError("invalid-response", 502);
  if (
    typeof value.event_id !== "string" ||
    typeof value.timestamp !== "string" ||
    typeof value.message !== "string" ||
    typeof value.service !== "string" ||
    typeof value.category !== "string"
  ) {
    throw new TechnicalApiError("invalid-response", 502);
  }
  if (
    value.severity !== "info" &&
    value.severity !== "warning" &&
    value.severity !== "error"
  ) {
    throw new TechnicalApiError("invalid-response", 502);
  }
  const httpStatus = parseNullableNumber(value.http_status);
  if (httpStatus !== null && !Number.isSafeInteger(httpStatus)) {
    throw new TechnicalApiError("invalid-response", 502);
  }

  return {
    event_id: value.event_id,
    timestamp: value.timestamp,
    severity: value.severity,
    service: value.service,
    category: value.category,
    message: value.message,
    correlation_fingerprint: parseNullableString(value.correlation_fingerprint),
    http_status: httpStatus,
    error_type: parseNullableString(value.error_type),
  };
}

function parseEventsPage(value: unknown): OperationalEventsPage {
  if (!isRecord(value) || !Array.isArray(value.events)) {
    throw new TechnicalApiError("invalid-response", 502);
  }
  const { total, limit, offset } = value;
  if (
    typeof total !== "number" ||
    typeof limit !== "number" ||
    typeof offset !== "number" ||
    !Number.isSafeInteger(total) ||
    !Number.isSafeInteger(limit) ||
    !Number.isSafeInteger(offset)
  ) {
    throw new TechnicalApiError("invalid-response", 502);
  }
  return {
    events: value.events.map(parseOperationalEvent),
    total,
    limit,
    offset,
  };
}

function parseDiagnosticsPayload(payload: unknown): TechnicalDiagnostics {
  const health = parseHealthPayload(payload);
  if (!isRecord(payload) || payload.diagnostics_scope !== "operational") {
    throw new TechnicalApiError("invalid-response", 502);
  }
  return {
    ...health,
    diagnostics_scope: "operational",
    events: parseEventsPage(payload.events),
  };
}

async function requestTechnicalJson<T>(
  path: string,
  signal: AbortSignal | undefined,
  parse: (payload: unknown) => T,
): Promise<T> {
  let response: Response;
  try {
    response = await authenticatedApiRequest(path, {
      method: "GET",
      signal,
      cache: "no-store",
    });
  } catch (error) {
    // An aborted request is the caller's own cancellation, not a failure.
    if (signal?.aborted) throw error;
    throw new TechnicalApiError("network", 0);
  }

  if (response.status === 401) {
    throw new TechnicalApiError("unauthorized", 401);
  }
  if (response.status === 403) {
    throw new TechnicalApiError("forbidden", 403);
  }

  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    throw new TechnicalApiError(
      response.ok ? "invalid-response" : "service",
      response.status,
    );
  }

  if (!response.ok) {
    throw new TechnicalApiError("service", response.status);
  }

  return parse(payload);
}

export function buildDiagnosticsQueryString(query: DiagnosticsQuery): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === "") continue;
    params.set(key, String(value));
  }
  const suffix = params.toString();
  return suffix.length > 0 ? `?${suffix}` : "";
}

export function fetchTechnicalHealth(
  signal?: AbortSignal,
): Promise<TechnicalHealth> {
  return requestTechnicalJson(
    "/api/v1/technical/health",
    signal,
    parseHealthPayload,
  );
}

export function fetchTechnicalDiagnostics(
  query: DiagnosticsQuery,
  signal?: AbortSignal,
): Promise<TechnicalDiagnostics> {
  return requestTechnicalJson(
    `/api/v1/technical/diagnostics${buildDiagnosticsQueryString(query)}`,
    signal,
    parseDiagnosticsPayload,
  );
}
