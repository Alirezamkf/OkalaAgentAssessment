/**
 * Candidate refresh / re-entry (Issue #147).
 *
 * The Backend owns attempt state, session ownership, the server deadline,
 * recording recovery, and the attempt-wide 120-second interruption budget.
 * These tests cover the Frontend's part: the interaction gate, the terminal
 * copy, and the source-level wiring that keeps the same attempt on refresh.
 */

import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import {
  isAssessmentInteractionAllowed,
  terminalStateCopy,
} from "../src/components/candidate/reentryState.mjs";

const SOURCE = new URL(
  "../src/components/candidate/CandidatePortalView.tsx",
  import.meta.url,
);
const source = await readFile(SOURCE, "utf8");

test("interaction requires Backend confirmation and all three healthy signals", () => {
  const healthy = {
    backendPermitted: true,
    internetAvailable: true,
    webcamReady: true,
    screenReady: true,
    resuming: false,
  };
  assert.equal(isAssessmentInteractionAllowed(healthy), true);

  assert.equal(isAssessmentInteractionAllowed({ ...healthy, backendPermitted: false }), false);
  assert.equal(isAssessmentInteractionAllowed({ ...healthy, internetAvailable: false }), false);
  assert.equal(isAssessmentInteractionAllowed({ ...healthy, webcamReady: false }), false);
  assert.equal(isAssessmentInteractionAllowed({ ...healthy, screenReady: false }), false);
  assert.equal(isAssessmentInteractionAllowed({ ...healthy, resuming: true }), false);
  assert.equal(isAssessmentInteractionAllowed(null), false);
});

test("terminal copy distinguishes Interrupted and exposes no question content", () => {
  const interrupted = terminalStateCopy("Interrupted");
  assert.match(interrupted.title, /قطع ضبط/);
  assert.notEqual(interrupted.title, terminalStateCopy("Timed Out").title);
  assert.notEqual(interrupted.title, terminalStateCopy("Submitted").title);
  assert.notEqual(interrupted.title, terminalStateCopy("Cancelled").title);
  for (const status of ["Interrupted", "Timed Out", "Submitted", "Cancelled", "Expired", null]) {
    const copy = terminalStateCopy(status);
    assert.ok(copy.title.length > 0 && copy.description.length > 0);
    assert.doesNotMatch(copy.description, /question|option|answer_key|پاسخ صحیح/i);
  }
});

test("a resumed attempt restores the Backend deadline and question instead of starting a new one", () => {
  assert.ok(
    source.includes("setExamSecondsLeft(state.remaining_seconds)"),
    "remaining time must come from the re-entry response",
  );
  const resumed = source.slice(source.indexOf("if (state.outcome === 'Resumed')"));
  assert.ok(
    resumed.includes("setCurrentQuestion(question)"),
    "the persisted current question must be restored on resume",
  );
  assert.ok(
    resumed.includes("selected_option_id"),
    "the saved answer must be restored on resume",
  );
  assert.ok(
    resumed.includes("setStep('equipment')"),
    "resume returns to equipment to reinitialize capture",
  );
  // The resume branch must not call the initial start/prepare path.
  const resumeBlock = resumed.slice(0, resumed.indexOf("setStep('consent')"));
  assert.ok(!resumeBlock.includes("startCandidateAssessment("));
  assert.ok(!resumeBlock.includes("prepareCandidateAssessment("));
});

test("a terminal outcome clears the question and selects status-specific copy", () => {
  const terminalBranch = source.slice(source.indexOf("if (state.outcome === 'Terminal')"));
  assert.ok(terminalBranch.includes("setCurrentQuestion(null)"));
  assert.ok(terminalBranch.includes("setTerminalStatus(state.status)"));
  assert.ok(source.includes("terminalStateCopy(terminalStatus)"));
});

test("the exam step shows Internet, webcam and screen status separately and gates actions", () => {
  assert.ok(source.includes("اینترنت"));
  assert.ok(source.includes("وب‌کم"));
  assert.ok(source.includes("اشتراک صفحه"));
  assert.ok(source.includes("isAssessmentInteractionAllowed("));
  // Every assessment action is gated on the combined decision, not on a
  // single signal.
  assert.ok(!/disabled=\{!interactionPermitted/.test(source));
  assert.ok(!/if \(!interactionPermitted/.test(source));
});

test("the frontend never calculates or displays the 120-second budget", () => {
  // Comments may explain that the Backend owns the budget; code and rendered
  // text must not contain the figure or a cumulative calculation.
  const withoutComments = source
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/(^|[^:])\/\/.*$/gm, "$1");
  assert.ok(!/120/.test(withoutComments), "no 120-second figure in code or UI");
  assert.ok(!/cumulative/i.test(withoutComments));
});
