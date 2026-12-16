import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";

const source = await readFile(
  new URL("../src/components/candidate/CandidatePortalView.tsx", import.meta.url),
  "utf8",
);

test("exam runner has no previous-question control and shows a fixed live answer summary", () => {
  assert.doesNotMatch(source, /سؤال قبلی/);
  assert.match(source, /مرور پاسخ‌های ثبت‌شده/);
  assert.match(source, /review\.answered_questions/);
  assert.match(source, /review\.unanswered_questions/);
  assert.match(source, /void refreshReview\(\)/);
  assert.doesNotMatch(source, /onClick=\{\(\) => void loadReview\(\)\}/);
});

test("next-question control disables at the last question while finish remains available", () => {
  assert.match(
    source,
    /currentQuestion\.position >= review\.total_questions/,
  );
  assert.match(source, /onClick=\{handleFinishExam\}/);
  assert.match(source, /submitCandidateAssessment\(invitationToken, candidateSession\)/);
});

test("final confirmation does not expose a session code or navigation actions", () => {
  assert.doesNotMatch(source, /کد پیگیری نشست/);
  assert.doesNotMatch(source, /شروع مجدد پورتال داوطلب/);
  assert.doesNotMatch(source, /مشاهده در بخش نتایج HR/);
  assert.match(source, /candidate-submission-card/);
  assert.match(source, /candidate-submission-title/);
  assert.match(source, /submitCandidateAttempt\(\{/);
});
