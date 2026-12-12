import { authenticatedApiRequest } from "@/lib/staffAuth";

export type BackendStaffRole =
  | "HR"
  | "HRAdmin"
  | "HRManagement"
  | "TechnicalSupport";

export type CreatableHrRole = "HR" | "HRAdmin";

export interface HrAccountListItem {
  id: number;
  username: string;
  first_name: string;
  last_name: string;
  position: string;
  role: BackendStaffRole;
  profile_image_reference: string | null;
  profile_image_url: string | null;
  is_system_account: boolean;
}

export interface HrAccountListQuery {
  search?: string;
  account_type?: "HR" | "TechnicalSupport";
  sort?: "name" | "username";
}

export interface HrAccountListResponse {
  items: HrAccountListItem[];
  total: number;
}

export interface HrAccountCreateRequest {
  username: string;
  password: string;
  first_name: string;
  last_name: string;
  position: string;
  role: CreatableHrRole;
}

export interface HrAccountCreateWithProfileImageRequest
  extends HrAccountCreateRequest {
  profile_image_reference: string;
}

export interface HrAccountCreatedResponse {
  id: number;
  username: string;
  role: CreatableHrRole;
  status: "created";
}

export interface HrAdminChangeResponse {
  target_hr_user_id: number;
  role: "HR" | "HRAdmin";
  status: "hr_admin_granted" | "hr_admin_revoked";
}

export interface TechnicalSupportAccountCreateRequest {
  username: string;
  password: string;
  first_name: string;
  last_name: string;
  position: string;
  role: "TechnicalSupport";
  profile_image_reference?: string | null;
}

export interface TechnicalSupportAccountCreatedResponse {
  id: number;
  username: string;
  role: "TechnicalSupport";
  status: "created";
}

export interface ProfileImageUploadResponse {
  profile_image_reference: string;
  profile_image_url: string;
}

export interface ProfileImageUploadRequest {
  file: File;
}

export class HrAccountApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "HrAccountApiError";
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function parseHrAccountCreatedResponse(
  payload: unknown,
): HrAccountCreatedResponse {
  if (
    !isRecord(payload) ||
    typeof payload.id !== "number" ||
    !Number.isSafeInteger(payload.id) ||
    typeof payload.username !== "string" ||
    (payload.role !== "HR" && payload.role !== "HRAdmin") ||
    payload.status !== "created"
  ) {
    throw new HrAccountApiError("پاسخ ایجاد حساب معتبر نیست.", 502);
  }
  return {
    id: payload.id,
    username: payload.username,
    role: payload.role,
    status: "created",
  };
}

function parseHrAdminChangeResponse(
  payload: unknown,
  grant: boolean,
): HrAdminChangeResponse {
  const expectedStatus = grant ? "hr_admin_granted" : "hr_admin_revoked";
  const expectedRole = grant ? "HRAdmin" : "HR";
  if (
    !isRecord(payload) ||
    typeof payload.target_hr_user_id !== "number" ||
    !Number.isSafeInteger(payload.target_hr_user_id) ||
    (payload.role !== "HR" && payload.role !== "HRAdmin") ||
    payload.role !== expectedRole ||
    payload.status !== expectedStatus
  ) {
    throw new HrAccountApiError("پاسخ تغییر نقش معتبر نیست.", 502);
  }
  return {
    target_hr_user_id: payload.target_hr_user_id,
    role: expectedRole,
    status: expectedStatus,
  };
}

async function requestJson<T>(
  path: string,
  init: RequestInit,
  parse: (payload: unknown) => T,
): Promise<T> {
  const response = await authenticatedApiRequest(path, init);
  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    if (!response.ok) {
      throw new HrAccountApiError(
        `درخواست با خطای ${response.status} مواجه شد.`,
        response.status,
      );
    }
    throw new HrAccountApiError("پاسخ سرویس معتبر نیست.", response.status);
  }

  if (!response.ok) {
    const detail =
      typeof payload === "object" &&
      payload !== null &&
      "detail" in payload &&
      typeof payload.detail === "string"
        ? payload.detail
        : `درخواست با خطای ${response.status} مواجه شد.`;
    throw new HrAccountApiError(detail, response.status);
  }

  return parse(payload);
}

export function createHrAccount(
  request: HrAccountCreateRequest,
): Promise<HrAccountCreatedResponse> {
  return requestJson(
    "/api/v1/hr/accounts",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
    },
    parseHrAccountCreatedResponse,
  );
}

export function changeHrAdminRole(
  accountId: number,
  grant: boolean,
): Promise<HrAdminChangeResponse> {
  const action = grant ? "grant-hr-admin" : "revoke-hr-admin";
  return requestJson<HrAdminChangeResponse>(
    `/api/v1/hr/accounts/${accountId}/${action}`,
    { method: "POST" },
    (payload) => parseHrAdminChangeResponse(payload, grant),
  );
}
