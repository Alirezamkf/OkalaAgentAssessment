export type DetectedBrowser = 'chrome' | 'edge' | 'unsupported';

export const SUPPORTED_BROWSERS: readonly string[];

export function detectBrowser(userAgent: string | null | undefined): DetectedBrowser;
export function isSupportedBrowser(browser: DetectedBrowser | string): boolean;

export interface LoginFields {
  showPhone: boolean;
  showEmail: boolean;
}

export function loginFieldsFor(
  invitation: { has_phone?: boolean | null; has_email?: boolean | null } | null | undefined,
): LoginFields;

export function buildIdentityPayload(
  token: string,
  values: { email?: string; phone?: string; phoneRegion?: string },
  fields: LoginFields,
): { token: string; email?: string; phone?: string; phone_region?: string };

export function lockoutDeadlineFrom(now: number, retryAfterSeconds: number | null | undefined): number | null;
export function remainingLockoutSeconds(deadline: number | null, now?: number): number;

export function readStoredLockout(storage: Storage | null | undefined, token: string, now?: number): number | null;
export function storeLockout(storage: Storage | null | undefined, token: string, until: number): void;
export function clearStoredLockout(storage: Storage | null | undefined, token: string): void;

export function noopSubscribe(): () => void;
export function sessionLockoutStorage(): Storage | null;
export function subscribeLockout(listener: () => void): () => void;
export function readStoredLockoutRaw(storage: Storage | null | undefined, token: string): string | null;
export function parseStoredLockout(raw: string | null): number | null;
