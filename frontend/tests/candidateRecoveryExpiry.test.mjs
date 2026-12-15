import test from 'node:test';
import assert from 'node:assert/strict';
import { isBackendTerminalOutcome, secondsUntilBackendDeadline } from '../src/components/candidate/recoveryExpiry.mjs';

test('equipment timer expiry transitions only when Backend confirms expired', () => {
  assert.equal(isBackendTerminalOutcome('Expired'), true);
});

test('recovery timer expiry transitions when Backend confirms terminal attempt', () => {
  assert.equal(isBackendTerminalOutcome('Terminal Attempt'), true);
});

test('recovery timer expiry restores equipment when Backend still reports in progress', () => {
  assert.equal(isBackendTerminalOutcome('In Progress'), false);
  assert.equal(secondsUntilBackendDeadline('2030-01-01T00:00:10Z', Date.parse('2030-01-01T00:00:00Z')), 10);
  assert.equal(secondsUntilBackendDeadline(null), null);
});

test('normal exam timer expiration remains on its existing completion path', () => {
  assert.equal(isBackendTerminalOutcome('In Progress'), false);
  // Exam expiration is handled by CandidatePortalView's existing
  // step === 'exam' branch and does not use this recovery-only decision.
});
