import type { PortalRoute, UserRole } from "@/types";

type BackendStaffRole =
  | "HR"
  | "HRAdmin"
  | "HRManagement"
  | "TechnicalSupport";

interface BackendStaffUser {
  id: number;
  username: string;
  first_name: string;
  last_name: string;
  display_name: string | null;
  position: string;
  role: BackendStaffRole;
  profile_image_reference: string | null;
}

interface StaffLoginResponse {
  session: {
    session_token: string;
    token_type: "bearer";
    expires_in_seconds: number;
    issued_at: string;
  };
  user: BackendStaffUser;
}

type StaffLoginErrorKind =
  | "credentials"
  | "network"
  | "service"
  | "unsupported-role";

export class StaffLoginError extends Error {
  constructor(readonly kind: StaffLoginErrorKind) {
    super(kind);
    this.name = "StaffLoginError";
  }
}

let sessionToken: string | null = null;

export function setStaffSessionToken(token: string): void {
  sessionToken = token;
}

export function clearStaffSessionToken(): void {
  sessionToken = null;
}

export function mapBackendStaffRole(role: BackendStaffRole): UserRole {
  return role === "TechnicalSupport" ? "TechnicalOps" : role;
}

export function getStaffLandingRoute(role: BackendStaffRole): PortalRoute {
  if (role === "TechnicalSupport") return "tech-ops";
  if (role === "HR") return "hr-exam";
  return "portal-home";
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isNullableString(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

function parseLoginResponse(value: unknown): StaffLoginResponse {
  if (!isRecord(value) || !isRecord(value.session) || !isRecord(value.user)) {
    throw new StaffLoginError("service");
  }

  const { session, user } = value;
  if (
    typeof session.session_token !== "string" ||
    session.session_token.length === 0 ||
    session.token_type !== "bearer" ||
    typeof session.expires_in_seconds !== "number" ||
    !Number.isFinite(session.expires_in_seconds) ||
    session.expires_in_seconds <= 0 ||
    typeof session.issued_at !== "string" ||
    typeof user.id !== "number" ||
    !Number.isSafeInteger(user.id) ||
    typeof user.username !== "string" ||
    typeof user.first_name !== "string" ||
    typeof user.last_name !== "string" ||
    !isNullableString(user.display_name) ||
    typeof user.position !== "string" ||
    !isNullableString(user.profile_image_reference)
  ) {
    throw new StaffLoginError("service");
  }

  if (
    user.role !== "HR" &&
    user.role !== "HRAdmin" &&
    user.role !== "HRManagement" &&
    user.role !== "TechnicalSupport"
  ) {
    throw new StaffLoginError("unsupported-role");
  }

  return {
    session: {
      session_token: session.session_token,
      token_type: "bearer",
      expires_in_seconds: session.expires_in_seconds,
      issued_at: session.issued_at,
    },
    user: {
      id: user.id,
      username: user.username,
      first_name: user.first_name,
      last_name: user.last_name,
      display_name: user.display_name,
      position: user.position,
      role: user.role,
      profile_image_reference: user.profile_image_reference,
    },
  };
}

export async function authenticateStaff(
  username: string,
  password: string,
): Promise<StaffLoginResponse> {
  clearStaffSessionToken();

  let response: Response;
  try {
    response = await fetch("/api/v1/auth/staff-login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
      cache: "no-store",
    });
  } catch {
    throw new StaffLoginError("network");
  }

  if (response.status === 401) {
    throw new StaffLoginError("credentials");
  }
  if (!response.ok) {
    throw new StaffLoginError("service");
  }

  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    throw new StaffLoginError("service");
  }

  const result = parseLoginResponse(payload);
  setStaffSessionToken(result.session.session_token);
  return result;
}

export async function authenticatedApiRequest(
  path: string,
  init: RequestInit = {},
): Promise<Response> {
  const destination = new URL(path, window.location.origin);
  if (
    destination.origin !== window.location.origin ||
    !destination.pathname.startsWith("/api/v1/")
  ) {
    throw new TypeError("Authenticated requests must target the same-origin API");
  }

  const headers = new Headers(init.headers);
  if (sessionToken) {
    headers.set("Authorization", `Bearer ${sessionToken}`);
  }

  const response = await fetch(destination, { ...init, headers });
  if (response.status === 401 && sessionToken) {
    clearStaffSessionToken();
    window.dispatchEvent(new Event("staff-session-invalid"));
  }
  return response;
}
