/**
 * Candidate recording lifecycle: finalization on both completion paths.
 *
 * The browser-side sequence for each source is fixed by the task contract:
 *
 *   stop the MediaRecorder -> wait for its final `dataavailable` -> wait for
 *   every queued chunk upload -> POST /api/v1/candidates/recording-finalize
 *
 * and that sequence has to run while the attempt is still live, because the
 * Backend refuses both the chunk endpoint and the finalize endpoint once the
 * attempt is Submitted. `CandidatePortalView.tsx` owns that sequence and cannot
 * be imported here (React component, JSX, browser globals), so these tests read
 * the component source and assert the order it actually performs.
 */

import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";

const SOURCE = new URL("../src/components/candidate/CandidatePortalView.tsx", import.meta.url);
const source = await readFile(SOURCE, "utf8");

/** The body of a named top-level arrow function in the component. */
function functionBody(name) {
  const marker = `const ${name} = async () => {`;
  const start = source.indexOf(marker);
  assert.notEqual(start, -1, `${name} must exist in CandidatePortalView.tsx`);
  // Walk braces so a nested block does not end the function early.
  let depth = 0;
  let index = source.indexOf("{", start);
  const bodyStart = index;
  for (; index < source.length; index += 1) {
    if (source[index] === "{") depth += 1;
    else if (source[index] === "}") {
      depth -= 1;
      if (depth === 0) return source.slice(bodyStart, index + 1);
    }
  }
  throw new Error(`unterminated ${name}`);
}

test("finalization runs before submission so the attempt is still live", () => {
  const body = functionBody("handleFinishExam");
  const finalizeIndex = body.indexOf("await finalizeRecordings()");
  const submitIndex = body.indexOf("await submitCandidateAssessment(");

  assert.notEqual(finalizeIndex, -1, "handleFinishExam must await finalizeRecordings");
  assert.notEqual(submitIndex, -1, "handleFinishExam must await submitCandidateAssessment");
  assert.ok(
    finalizeIndex < submitIndex,
    "finalizeRecordings must run before submitCandidateAssessment: after submission both the chunk and finalize endpoints refuse the request",
  );
});

test("the timer path reaches the same completion handler", () => {
  // Both completion paths must share one guarded handler, or one of them could
  // skip finalization or finalize twice.
  const timerEffect = source.slice(source.indexOf("if (step === 'exam' && interactionPermitted && examSecondsLeft === 0)"));
  assert.ok(
    timerEffect.includes("handleFinishExam()"),
    "the timer-expiry path must call handleFinishExam",
  );
  assert.ok(
    timerEffect.includes("completionStarted"),
    "the timer-expiry path must rely on the completion guard",
  );
});

test("finalizeRecordings stops the recorder, waits for the flush, then drains uploads", () => {
  const body = functionBody("finalizeRecordings");

  const stopIndex = body.indexOf("recorder.stop()");
  const chainIndex = body.indexOf("uploadChains.current[source]");
  const finalizeIndex = body.indexOf("finalizeCandidateRecording(");

  assert.notEqual(stopIndex, -1, "finalizeRecordings must stop the MediaRecorder");
  assert.notEqual(chainIndex, -1, "finalizeRecordings must await the queued chunk uploads");
  assert.notEqual(finalizeIndex, -1, "finalizeRecordings must call the finalize endpoint");
  assert.ok(stopIndex < chainIndex, "the recorder must be stopped before uploads are drained");
  assert.ok(chainIndex < finalizeIndex, "queued uploads must drain before the finalize call");
});

test("finalizeRecordings waits on the stop event, which follows the final dataavailable", () => {
  const body = functionBody("finalizeRecordings");
  // Per the MediaStream Recording API, stop() dispatches the final
  // `dataavailable` and then `stop`. Resolving on `onstop` therefore happens
  // after the last chunk has been queued, which is what lets the drain below
  // include it. The handler must not resolve before the recorder stops.
  assert.ok(
    body.includes("recorder.onstop"),
    "finalization must wait for the recorder's stop event",
  );
  assert.ok(
    body.includes("recorder.stop()"),
    "finalization must actually stop the recorder",
  );
});

test("a failed source is recorded rather than reported as finalized", () => {
  const body = functionBody("finalizeRecordings");
  assert.ok(
    body.includes("failures.push(source)"),
    "a per-source failure must be collected",
  );
  assert.ok(
    body.includes("setRecordingFinalizeWarning"),
    "collected failures must surface a warning to the candidate",
  );
});

test("webcam and screen are finalized independently", () => {
  const body = functionBody("finalizeRecordings");
  // The loop must iterate both sources and keep per-source failure handling
  // inside it, so one source failing cannot skip the other.
  assert.ok(
    body.includes("['webcam', 'screen'] as const"),
    "finalization must cover both sources",
  );
  const loopStart = body.indexOf("for (const source of ['webcam', 'screen'] as const)");
  const failureIndex = body.indexOf("failures.push(source)");
  assert.ok(
    failureIndex > loopStart,
    "failure handling must be inside the per-source loop",
  );
});

test("the live webcam preview uses the recorder stream without requesting another device", () => {
  assert.ok(source.includes("video.srcObject = stream"));
  assert.ok(source.includes("muted playsInline"));
  assert.ok(source.includes("getUserMedia({ video: true, audio: false })"));
});

test("recording source loss blocks interaction and reports through the existing session API", () => {
  assert.ok(source.includes("addEventListener('ended'"));
  assert.ok(source.includes("reportCandidateRecordingInterruption(invitationToken, candidateSession, source)"));
  assert.ok(source.includes("setInteractionPermitted(false)"));
  assert.ok(source.includes("if (interactionPermitted) setExamSecondsLeft"));
});
