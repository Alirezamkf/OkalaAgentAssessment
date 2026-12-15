/**
 * Candidate login-flow rules that are pure enough to test directly.
 *
 * `CandidatePortalView.tsx` cannot be imported by the node test runner (React
 * component, JSX, browser globals), so the decisions it makes about browser
 * support, which contact fields to render, what to submit, and how a lockout
 * is presented live here and are covered by `tests/candidateLoginFlow.test.mjs`.
 */

/** Browsers the candidate login flow accepts, as decided by product. */
export const SUPPORTED_BROWSERS = Object.freeze(['chrome', 'edge']);

/**
 * Classify a user agent string as `chrome`, `edge` or `unsupported`.
 *
 * Edge is checked before Chrome on purpose: Edge also carries `Chrome/` and
 * `Safari/` in its user agent, so a Chrome-first check would misclassify it.
 * Chromium derivatives that are not one of the two accepted browsers (Opera,
 * Samsung Internet, Firefox, and the iOS/Android variants that cannot share a
 * screen) are refused rather than accepted as Chrome.
 */
export function detectBrowser(userAgent) {
  if (typeof userAgent !== 'string' || userAgent.length === 0) return 'unsupported';

  if (/\bEdg(?:e)?\//.test(userAgent)) return 'edge';
  if (/OPR\/|SamsungBrowser|Firefox\/|FxiOS|CriOS|EdgiOS|EdgA\//.test(userAgent)) {
    return 'unsupported';
  }
  if (/\bChrome\//.test(userAgent)) return 'chrome';
  return 'unsupported';
}

/** Whether a detected browser may use the candidate login flow. */
export function isSupportedBrowser(browser) {
  return SUPPORTED_BROWSERS.includes(browser);
}

/**
 * Which identity fields the form should render for a validated invitation.
 *
 * The Backend reports only whether a phone and an email are on record, and
 * only for the outcomes that let the candidate proceed. When a flag is not a
 * boolean (the invitation is not usable yet, or an older Backend answered),
 * both fields are shown so the form never blocks a candidate on missing data.
 * A field that is not registered is never rendered, so it can never be
 * required.
 */
export function loginFieldsFor(invitation) {
  const hasPhone =
    typeof invitation?.has_phone === 'boolean' ? invitation.has_phone : true;
  const hasEmail =
    typeof invitation?.has_email === 'boolean' ? invitation.has_email : true;

  if (!hasPhone && !hasEmail) return { showPhone: true, showEmail: true };
  return { showPhone: hasPhone, showEmail: hasEmail };
}

/**
 * Build the identity-verification request body.
 *
 * Only the fields the form actually rendered are submitted, and only when
 * they hold a value. A hidden field is never sent even if stale state still
 * holds something in it, so a candidate registered with a phone alone cannot
 * accidentally submit an email from a previous invitation.
 */
export function buildIdentityPayload(token, values, fields) {
  const payload = { token };
  const email = typeof values?.email === 'string' ? values.email.trim() : '';
  const phone = typeof values?.phone === 'string' ? values.phone.trim() : '';

  if (fields?.showEmail && email) payload.email = email;
  if (fields?.showPhone && phone) {
    payload.phone = phone;
    payload.phone_region = values.phoneRegion;
  }
  return payload;
}

/**
 * Turn the server's remaining lockout duration into a local deadline.
 *
 * The duration always comes from the Backend; the browser only counts down
 * from it. The deadline is anchored to the browser clock at the moment the
 * response arrived, so a wrong system clock cannot shorten or extend the lock
 * beyond what the server reported.
 */
export function lockoutDeadlineFrom(now, retryAfterSeconds) {
  if (!Number.isFinite(retryAfterSeconds) || retryAfterSeconds <= 0) return null;
  return now + retryAfterSeconds * 1000;
}

/** Whole seconds left until a lockout deadline, never negative. */
export function remainingLockoutSeconds(deadline, now = Date.now()) {
  if (typeof deadline !== 'number' || !Number.isFinite(deadline)) return 0;
  return Math.max(0, Math.ceil((deadline - now) / 1000));
}

const LOCKOUT_STORAGE_KEY = 'okala:candidate-lockout';
const lockoutListeners = new Set();

/** No-op subscribe for values that never change after mount. */
export function noopSubscribe() {
  return () => {};
}

/**
 * Session storage, or null when it is unavailable (server rendering, or a
 * browser that blocks storage access). Reading `window.sessionStorage` can
 * itself throw in some privacy modes, so it is guarded here once.
 */
export function sessionLockoutStorage() {
  try {
    return typeof window === 'undefined' ? null : window.sessionStorage;
  } catch {
    return null;
  }
}

/** Subscribe to local lockout-storage changes, for `useSyncExternalStore`. */
export function subscribeLockout(listener) {
  lockoutListeners.add(listener);
  return () => {
    lockoutListeners.delete(listener);
  };
}

function notifyLockout() {
  for (const listener of lockoutListeners) listener();
}

/**
 * Raw stored lockout entry for one invitation, or null.
 *
 * Returns the stored string rather than a parsed timestamp so the value is
 * stable between reads, which is what `useSyncExternalStore` requires.
 */
export function readStoredLockoutRaw(storage, token) {
  if (!storage || !token) return null;
  try {
    return storage.getItem(`${LOCKOUT_STORAGE_KEY}:${token}`);
  } catch {
    return null;
  }
}

/** Parse a stored lockout entry into its local deadline, or null. */
export function parseStoredLockout(raw) {
  if (typeof raw !== 'string') return null;
  try {
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed.until !== 'number') return null;
    return parsed.until;
  } catch {
    return null;
  }
}

/**
 * Lockout state survives a page refresh through session storage.
 *
 * This is only a display hint: the Backend is still the authority and rejects
 * any request made during a lock regardless of what the browser remembers.
 */
export function readStoredLockout(storage, token, now = Date.now()) {
  const until = parseStoredLockout(readStoredLockoutRaw(storage, token));
  return until !== null && until > now ? until : null;
}

export function storeLockout(storage, token, until) {
  if (!storage || !token || typeof until !== 'number') return;
  try {
    storage.setItem(`${LOCKOUT_STORAGE_KEY}:${token}`, JSON.stringify({ until }));
  } catch {
    /* storage unavailable: the Backend still enforces the lock */
  }
  notifyLockout();
}

export function clearStoredLockout(storage, token) {
  if (!storage || !token) return;
  try {
    storage.removeItem(`${LOCKOUT_STORAGE_KEY}:${token}`);
  } catch {
    /* nothing to clear */
  }
  notifyLockout();
}
