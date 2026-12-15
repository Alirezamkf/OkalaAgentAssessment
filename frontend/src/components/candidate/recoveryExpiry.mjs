export function isBackendTerminalOutcome(outcome) {
  return outcome === 'Expired' || outcome === 'Terminal Attempt';
}
