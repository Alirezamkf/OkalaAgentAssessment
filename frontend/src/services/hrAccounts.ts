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
  account_type: "HR" | "TechnicalSupport";
  profile_image_reference: string | null;
  profile_image_url: string | null;
  is_system_account: boolean;
}

export interface HrAccountListQuery {
  search?: string;
  account_type?: "HR" | "TechnicalSupport";
  role?: BackendStaffRole;
  sort?: "name" | "username";
  page?: number;
  page_size?: number;
}

export interface HrAccountListResponse {
  items: HrAccountListItem[];
  total: number;
  page: number;
  page_size: number;
}

export interface HrAccountCreateRequest {
  username: string;
  password: string;
  first_name: string;
  last_name: string;
  position: string;
  role: CreatableHrRole;
  profile_image_reference?: string | null;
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

const HR_ACCOUNT_FAILURE_MESSAGES: Record<string, string> = {
  Forbidden: "شما مجوز انجام این عملیات را ندارید.",
  Conflict: "این عملیات با وضعیت فعلی حساب سازگار نیست.",
  "Invalid HR account request": "اطلاعات حساب منابع انسانی معتبر نیست.",
  "Invalid TechnicalSupport account request": "اطلاعات حساب پشتیبانی فنی معتبر نیست.",
  "Unable to create TechnicalSupport account": "ایجاد حساب پشتیبانی فنی انجام نشد.",
  "Profile image storage is unavailable": "فضای ذخیره‌سازی تصویر پروفایل در دسترس نیست.",
  "Profile image not found": "تصویر پروفایل پیدا نشد.",
  "Profile image is in use": "این تصویر پروفایل در حال استفاده است.",
  "Invalid HRAdmin grant request": "درخواست اعطای دسترسی مدیر منابع انسانی معتبر نیست.",
  "HR account not found": "حساب منابع انسانی پیدا نشد.",
  "Invalid HRAdmin revoke request": "درخواست لغو دسترسی مدیر منابع انسانی معتبر نیست.",
};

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
    const backendDetail =
      typeof payload === "object" &&
      payload !== null &&
      "detail" in payload &&
      typeof payload.detail === "string"
        ? payload.detail
        : null;
    const detail = backendDetail
      ? HR_ACCOUNT_FAILURE_MESSAGES[backendDetail] ?? `عملیات حساب کاربری انجام نشد (کد ${response.status}).`
      : `درخواست با خطای ${response.status} مواجه شد.`;
    throw new HrAccountApiError(detail, response.status);
  }

  return parse(payload);
}

function parseAccountList(payload: unknown): HrAccountListResponse {
  const validRoles: BackendStaffRole[] = [
    "HR",
    "HRAdmin",
    "HRManagement",
    "TechnicalSupport",
  ];
  if (
    !isRecord(payload) ||
    !Array.isArray(payload.items) ||
    typeof payload.total !== "number" ||
    !Number.isSafeInteger(payload.total) ||
    typeof payload.page !== "number" ||
    typeof payload.page_size !== "number"
  ) {
    throw new HrAccountApiError("پاسخ فهرست حساب‌ها معتبر نیست.", 502);
  }

  const items = payload.items.map((item): HrAccountListItem => {
    if (
      !isRecord(item) ||
      typeof item.id !== "number" ||
      !Number.isSafeInteger(item.id) ||
      typeof item.username !== "string" ||
      typeof item.first_name !== "string" ||
      typeof item.last_name !== "string" ||
      typeof item.position !== "string" ||
      typeof item.role !== "string" ||
      !validRoles.includes(item.role as BackendStaffRole) ||
      (item.account_type !== "HR" &&
        item.account_type !== "TechnicalSupport") ||
      (item.profile_image_reference !== null &&
        typeof item.profile_image_reference !== "string") ||
      (item.profile_image_url !== null &&
        typeof item.profile_image_url !== "string") ||
      typeof item.is_system_account !== "boolean"
    ) {
      throw new HrAccountApiError("اطلاعات یکی از حساب‌ها معتبر نیست.", 502);
    }

    return {
      id: item.id,
      username: item.username,
      first_name: item.first_name,
      last_name: item.last_name,
      position: item.position,
      role: item.role as BackendStaffRole,
      account_type: item.account_type,
      profile_image_reference: item.profile_image_reference,
      profile_image_url: item.profile_image_url,
      is_system_account: item.is_system_account,
    };
  });
  return {
    items,
    total: payload.total,
    page: payload.page,
    page_size: payload.page_size,
  };
}

export function listHrAccounts(
  query: HrAccountListQuery,
  signal?: AbortSignal,
): Promise<HrAccountListResponse> {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined && value !== "") params.set(key, String(value));
  }
  const suffix = params.size > 0 ? `?${params.toString()}` : "";
  return requestJson(
    `/api/v1/hr/accounts${suffix}`,
    { method: "GET", signal },
    parseAccountList,
  );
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

export function createTechnicalSupportAccount(
  request: TechnicalSupportAccountCreateRequest,
): Promise<TechnicalSupportAccountCreatedResponse> {
  return requestJson(
    "/api/v1/hr/technical-support-accounts",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
    },
    (payload) => {
      if (
        !isRecord(payload) ||
        typeof payload.id !== "number" ||
        !Number.isSafeInteger(payload.id) ||
        typeof payload.username !== "string" ||
        payload.role !== "TechnicalSupport" ||
        payload.status !== "created"
      ) {
        throw new HrAccountApiError(
          "پاسخ ایجاد حساب تیم فنی معتبر نیست.",
          502,
        );
      }
      return {
        id: payload.id,
        username: payload.username,
        role: "TechnicalSupport",
        status: "created",
      };
    },
  );
}

export function uploadProfileImage(file: File): Promise<ProfileImageUploadResponse> {
  const body = new FormData();
  body.append("file", file);
  return requestJson(
    "/api/v1/hr/profile-images",
    { method: "POST", body },
    (payload) => {
      if (
        !isRecord(payload) ||
        typeof payload.profile_image_reference !== "string" ||
        typeof payload.profile_image_url !== "string"
      ) {
        throw new HrAccountApiError(
          "پاسخ بارگذاری تصویر معتبر نیست.",
          502,
        );
      }
      return {
        profile_image_reference: payload.profile_image_reference,
        profile_image_url: payload.profile_image_url,
      };
    },
  );
}

export async function fetchProfileImage(
  reference: string,
  signal?: AbortSignal,
): Promise<Blob> {
  const response = await authenticatedApiRequest(
    `/api/v1/hr/profile-images/${encodeURIComponent(reference)}`,
    { method: "GET", signal },
  );
  if (!response.ok) {
    throw new HrAccountApiError(
      `دریافت تصویر با خطای ${response.status} مواجه شد.`,
      response.status,
    );
  }
  const contentType = response.headers.get("content-type");
  if (contentType !== "image/png" && contentType !== "image/jpeg") {
    throw new HrAccountApiError("نوع تصویر دریافتی معتبر نیست.", 502);
  }
  return response.blob();
}

export async function deleteUnattachedProfileImage(
  reference: string,
): Promise<void> {
  const response = await authenticatedApiRequest(
    `/api/v1/hr/profile-images/${encodeURIComponent(reference)}`,
    { method: "DELETE" },
  );
  if (!response.ok) {
    throw new HrAccountApiError(
      `پاک‌سازی تصویر با خطای ${response.status} مواجه شد.`,
      response.status,
    );
  }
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
