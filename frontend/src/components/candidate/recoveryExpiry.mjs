export function isBackendTerminalOutcome(outcome) {
  return outcome === 'Expired' || outcome === 'Terminal Attempt';
}

export function secondsUntilBackendDeadline(deadlineAt, now = Date.now()) {
  if (!deadlineAt) return null;
  return Math.max(1, Math.ceil((Date.parse(deadlineAt) - now) / 1000));
}
