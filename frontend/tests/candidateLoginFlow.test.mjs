import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import {
  SUPPORTED_BROWSERS,
  buildIdentityPayload,
  clearStoredLockout,
  detectBrowser,
  isSupportedBrowser,
  lockoutDeadlineFrom,
  loginFieldsFor,
  parseStoredLockout,
  readStoredLockout,
  readStoredLockoutRaw,
  remainingLockoutSeconds,
  storeLockout,
  subscribeLockout,
} from '../src/components/candidate/loginFlow.mjs';

const here = dirname(fileURLToPath(import.meta.url));
const componentSource = readFileSync(
  join(here, '..', 'src', 'components', 'candidate', 'CandidatePortalView.tsx'),
  'utf8',
);

function memoryStorage() {
  const map = new Map();
  return {
    getItem: (key) => (map.has(key) ? map.get(key) : null),
    setItem: (key, value) => map.set(key, String(value)),
    removeItem: (key) => map.delete(key),
  };
}

// --- Browser support -------------------------------------------------------

test('only Chrome and Edge are accepted browsers', () => {
  assert.deepEqual([...SUPPORTED_BROWSERS], ['chrome', 'edge']);
  assert.equal(isSupportedBrowser('chrome'), true);
  assert.equal(isSupportedBrowser('edge'), true);
  assert.equal(isSupportedBrowser('unsupported'), false);
});

test('Edge is detected as Edge, not Chrome, because its UA also carries Chrome/', () => {
  const edge =
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0';
  assert.equal(detectBrowser(edge), 'edge');
  assert.equal(isSupportedBrowser(detectBrowser(edge)), true);
});

test('Chrome is detected as Chrome', () => {
  const chrome =
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';
  assert.equal(detectBrowser(chrome), 'chrome');
});

test('other browsers and Chromium derivatives are unsupported', () => {
  const cases = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:131.0) Gecko/20100101 Firefox/131.0',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 OPR/114.0.0.0',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15',
    'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/131.0.0.0 Mobile/15E148 Safari/604.1',
    'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) EdgiOS/131.0.0.0 Mobile/15E148 Safari/604.1',
    'Mozilla/5.0 (Linux; Android 14; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) SamsungBrowser/25.0 Chrome/121.0.0.0 Mobile Safari/537.36',
  ];
  for (const ua of cases) {
    assert.equal(detectBrowser(ua), 'unsupported', ua);
    assert.equal(isSupportedBrowser(detectBrowser(ua)), false, ua);
  }
});

test('missing or malformed user agent never throws and is unsupported', () => {
  for (const value of [undefined, null, '', 42, {}]) {
    assert.equal(detectBrowser(value), 'unsupported');
  }
});

// --- Contact fields --------------------------------------------------------

test('both registered contacts show both fields', () => {
  assert.deepEqual(loginFieldsFor({ has_phone: true, has_email: true }), {
    showPhone: true,
    showEmail: true,
  });
});

test('phone-only invitation hides the email field', () => {
  assert.deepEqual(loginFieldsFor({ has_phone: true, has_email: false }), {
    showPhone: true,
    showEmail: false,
  });
});

test('email-only invitation hides the phone field', () => {
  assert.deepEqual(loginFieldsFor({ has_phone: false, has_email: true }), {
    showPhone: false,
    showEmail: true,
  });
});

test('missing flags fall back to both fields rather than blocking the candidate', () => {
  assert.deepEqual(loginFieldsFor(null), { showPhone: true, showEmail: true });
  assert.deepEqual(loginFieldsFor({}), { showPhone: true, showEmail: true });
  assert.deepEqual(loginFieldsFor({ has_phone: null, has_email: null }), {
    showPhone: true,
    showEmail: true,
  });
  // A response that claims neither contact exists is not a usable form state.
  assert.deepEqual(loginFieldsFor({ has_phone: false, has_email: false }), {
    showPhone: true,
    showEmail: true,
  });
});

test('payload submits only the fields the form rendered, trimmed', () => {
  const fields = { showPhone: true, showEmail: false };
  const payload = buildIdentityPayload(
    'tok',
    { phone: ' 09121234567 ', email: 'stale@example.com', phoneRegion: 'IR' },
    fields,
  );
  assert.deepEqual(payload, { token: 'tok', phone: '09121234567', phone_region: 'IR' });
  assert.equal('email' in payload, false);
});

test('payload omits empty fields and never sends a region without a phone', () => {
  assert.deepEqual(
    buildIdentityPayload('tok', { phone: '  ', email: 'a@b.com' }, { showPhone: true, showEmail: true }),
    { token: 'tok', email: 'a@b.com' },
  );
  assert.deepEqual(buildIdentityPayload('tok', {}, { showPhone: true, showEmail: true }), {
    token: 'tok',
  });
});

// --- Lockout ---------------------------------------------------------------

test('lockout deadline comes from the server duration, not a fixed timer', () => {
  const now = 1_700_000_000_000;
  assert.equal(lockoutDeadlineFrom(now, 900), now + 900_000);
  assert.equal(lockoutDeadlineFrom(now, 840), now + 840_000);
  assert.equal(lockoutDeadlineFrom(now, 0), null);
  assert.equal(lockoutDeadlineFrom(now, null), null);
  assert.equal(lockoutDeadlineFrom(now, undefined), null);
  assert.equal(lockoutDeadlineFrom(now, Number.NaN), null);
  assert.equal(lockoutDeadlineFrom(now, -5), null);
});

test('remaining seconds count down to zero and never go negative', () => {
  const deadline = 1_000_000;
  assert.equal(remainingLockoutSeconds(deadline, deadline - 900_000), 900);
  assert.equal(remainingLockoutSeconds(deadline, deadline - 500), 1);
  assert.equal(remainingLockoutSeconds(deadline, deadline), 0);
  assert.equal(remainingLockoutSeconds(deadline, deadline + 5_000), 0);
  assert.equal(remainingLockoutSeconds(null, 0), 0);
});

test('lockout survives a refresh through storage and clears on expiry', () => {
  const storage = memoryStorage();
  const now = 5_000_000;
  const until = now + 900_000;
  storeLockout(storage, 'tok-1', until);
  assert.equal(readStoredLockout(storage, 'tok-1', now), until);
  assert.equal(readStoredLockout(storage, 'tok-1', until + 1), null);
  // Scoped per invitation.
  assert.equal(readStoredLockout(storage, 'tok-2', now), null);
  clearStoredLockout(storage, 'tok-1');
  assert.equal(readStoredLockout(storage, 'tok-1', now), null);
});

test('stored lockout parsing tolerates missing or corrupt data', () => {
  const storage = memoryStorage();
  assert.equal(readStoredLockoutRaw(null, 'tok'), null);
  assert.equal(readStoredLockoutRaw(storage, ''), null);
  assert.equal(readStoredLockoutRaw(storage, 'tok'), null);
  assert.equal(parseStoredLockout(null), null);
  assert.equal(parseStoredLockout('not json'), null);
  assert.equal(parseStoredLockout('{"until":"soon"}'), null);
  assert.equal(parseStoredLockout('{"until":123}'), 123);
  storage.setItem('okala:candidate-lockout:tok', '{broken');
  assert.equal(readStoredLockout(storage, 'tok'), null);
  storage.setItem('okala:candidate-lockout:tok', '{"until":99999999999999}');
  assert.equal(readStoredLockout(storage, 'tok', 0), 99999999999999);
});

test('storage failures do not throw and still notify subscribers', () => {
  const throwing = {
    getItem() {
      throw new Error('blocked');
    },
    setItem() {
      throw new Error('blocked');
    },
    removeItem() {
      throw new Error('blocked');
    },
  };
  assert.equal(readStoredLockoutRaw(throwing, 'tok'), null);
  assert.doesNotThrow(() => storeLockout(throwing, 'tok', 1));
  assert.doesNotThrow(() => clearStoredLockout(throwing, 'tok'));

  let calls = 0;
  const unsubscribe = subscribeLockout(() => {
    calls += 1;
  });
  storeLockout(memoryStorage(), 'tok', 123);
  clearStoredLockout(memoryStorage(), 'tok');
  unsubscribe();
  storeLockout(memoryStorage(), 'tok', 123);
  assert.equal(calls, 2);
});

// --- Error messages --------------------------------------------------------

const serviceSource = readFileSync(
  join(here, '..', 'src', 'services', 'candidate.ts'),
  'utf8',
);

test('400 and 422 share one generic message that names no field', () => {
  const start = serviceSource.indexOf('export async function verifyCandidateIdentity');
  assert.ok(start > 0, 'verifyCandidateIdentity present');
  const body = serviceSource.slice(start, serviceSource.indexOf('\n}', start) + 2);
  assert.match(body, /response\.status === 400 \|\| response\.status === 422/);
  const generic = body.match(/"(اطلاعات واردشده برای احراز هویت معتبر نیست\.)"/);
  assert.ok(generic, 'generic message present');
  assert.doesNotMatch(generic[1], /تلفن|همراه|ایمیل|موبایل/);
  // The lockout outcome arrives as a 200 body, so a non-2xx response is never
  // presented as a lockout.
  assert.doesNotMatch(body, /Locked|retry_after_seconds/);
});

// --- Component wiring ------------------------------------------------------

test('the component no longer carries the eight-state preview or the 54-second timer', () => {
  assert.doesNotMatch(componentSource, /CandidateLoginPreview/);
  assert.doesNotMatch(componentSource, /loginMode/);
  assert.doesNotMatch(componentSource, /handleLoginModeChange/);
  assert.doesNotMatch(componentSource, /lockSeconds\s*=\s*54|setLockSeconds\(54\)/);
  assert.doesNotMatch(componentSource, /پیش‌نمایش ۸ وضعیت/);
  assert.doesNotMatch(componentSource, /مسدودی ۵۴ ثانیه/);
  assert.doesNotMatch(componentSource, /candidate-preview-active/);
});

test('the component drives fields, payload and lockout from the real Backend response', () => {
  assert.match(componentSource, /loginFieldsFor\(usableInvitation\)/);
  assert.match(componentSource, /buildIdentityPayload\(/);
  assert.match(componentSource, /result\.outcome === 'Locked'/);
  assert.match(componentSource, /result\.retry_after_seconds/);
  assert.match(componentSource, /detectBrowser\(navigator\.userAgent\)/);
  assert.match(componentSource, /isLockedOut/);
});

test('the submit button is disabled while a lockout is active', () => {
  const submitBlock = componentSource.slice(
    componentSource.indexOf('type="submit"'),
    componentSource.indexOf('تأیید و ورود به مرحله بعد'),
  );
  assert.match(submitBlock, /isLockedOut/);
  assert.match(submitBlock, /isVerifyingIdentity/);
  assert.match(submitBlock, /browserSupported !== true/);
});
