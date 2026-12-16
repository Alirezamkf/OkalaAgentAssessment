import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { test } from "node:test";

const require = createRequire(import.meta.url);
const typescript = require("../node_modules/typescript");

async function loadTs(relativePath, replacements = {}) {
  let source = await readFile(new URL(relativePath, import.meta.url), "utf8");
  for (const [from, to] of Object.entries(replacements)) {
    source = source.split(from).join(to);
  }
  const compiled = typescript.transpileModule(source, {
    compilerOptions: {
      module: typescript.ModuleKind.ESNext,
      target: typescript.ScriptTarget.ES2022,
    },
  }).outputText;
  const url = `data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`;
  return { url, module: await import(url) };
}

const authModule = await loadTs("../src/lib/staffAuth.ts");
const assistantModule = await loadTs("../src/services/assistant.ts", {
  '"@/lib/staffAuth"': JSON.stringify(authModule.url),
});
const auth = authModule.module;
const assistant = assistantModule.module;

function installBrowser() {
  globalThis.window = {
    location: { origin: "http://localhost:3000" },
    dispatchEvent: () => {},
  };
}

test("assistant chat posts message and selected numeric exam id through authenticated same-origin API", async () => {
  installBrowser();
  auth.setStaffSessionToken("opaque-token");
  const calls = [];
  globalThis.fetch = async (path, init) => {
    calls.push({ path, init, body: JSON.parse(init.body) });
    return Response.json({ answer: "گزارش آماده است.", report_attempt_ids: [] });
  };

  const answer = await assistant.sendAssistantChatMessage(
    "میانگین نمره آزمون چقدر است؟",
    125,
  );

  assert.deepEqual(answer, { answer: "گزارش آماده است.", report_attempt_ids: [] });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path.toString(), "http://localhost:3000/api/v1/assistant/chat");
  assert.deepEqual(calls[0].body, {
    message: "میانگین نمره آزمون چقدر است؟",
    exam_id: 125,
  });
  assert.equal(new Headers(calls[0].init.headers).get("Authorization"), "Bearer opaque-token");
  assert.equal(calls[0].init.cache, "no-store");
});

test("exam selection accepts only real available positive safe integer IDs", () => {
  assert.equal(assistant.resolveAssistantExamId("125", [12, 125]), 125);
  assert.equal(assistant.resolveAssistantExamId("12", [12, 125]), 12);
  assert.equal(assistant.resolveAssistantExamId("", [12, 125]), null);
  assert.equal(assistant.resolveAssistantExamId("999", [12, 125]), null);
  assert.equal(assistant.resolveAssistantExamId("template-125", [12, 125]), null);
  assert.equal(assistant.resolveAssistantExamId("1.5", [12, 125]), null);
});

test("assistant response returns Backend-selected report attempt IDs separately", async () => {
  installBrowser();
  auth.setStaffSessionToken("opaque-token");
  globalThis.fetch = async () => Response.json({
    answer: "دو تلاش بیشترین رخداد را دارند.",
    report_attempt_ids: [991, 992],
  });

  const result = await assistant.sendAssistantChatMessage("بیشترین تعداد رخداد", 125);
  assert.deepEqual(result, {
    answer: "دو تلاش بیشترین رخداد را دارند.",
    report_attempt_ids: [991, 992],
  });
});

test("invalid or absent exam selection sends no request", async () => {
  installBrowser();
  const calls = [];
  globalThis.fetch = async (...args) => {
    calls.push(args);
    return Response.json({ answer: "unexpected" });
  };

  for (const examId of [0, -1, 1.5, Number.NaN, Number.MAX_SAFE_INTEGER + 1]) {
    await assert.rejects(
      assistant.sendAssistantChatMessage("سلام", examId),
      (error) =>
        error instanceof assistant.AssistantChatError &&
        error.kind === "invalid-request",
    );
  }
  assert.equal(calls.length, 0);
});

test("typed and FAQ messages use the currently selected exam ID on each request", async () => {
  installBrowser();
  auth.setStaffSessionToken("opaque-token");
  const calls = [];
  globalThis.fetch = async (_path, init) => {
    calls.push(JSON.parse(init.body));
    return Response.json({ answer: "گزارش آماده است.", report_attempt_ids: [] });
  };

  const typedSelection = assistant.resolveAssistantExamId("12", [12, 125]);
  await assistant.sendAssistantChatMessage("میانگین نمره آزمون", typedSelection);
  const faqSelection = assistant.resolveAssistantExamId("125", [12, 125]);
  await assistant.sendAssistantChatMessage("بیشترین تعداد رخداد", faqSelection);

  assert.deepEqual(calls.map((body) => body.exam_id), [12, 125]);
  assert.equal(calls.some((body) => "history" in body), false);
});

test("HR assistant FAQ contains exactly the four approved AI-FR-04 questions", async () => {
  const source = await readFile(
    new URL("../src/components/hr/ResultsView.tsx", import.meta.url),
    "utf8",
  );
  const faq = source.match(/const FAQ_CHIPS = \[([\s\S]*?)\];/)?.[1];
  assert.ok(faq);
  const questions = [...faq.matchAll(/'([^']+)'/g)].map((match) => match[1]);
  assert.deepEqual(questions, [
    "تعداد تلاش‌های این آزمون به تفکیک وضعیت چقدر است؟",
    "میانگین، کمترین و بیشترین نمره این آزمون چقدر است؟",
    "کدام تلاش‌ها بیشترین تعداد رخداد ثبت‌شده را دارند؟",
    "کدام تلاش‌ها دارای ضبط ناقص هستند؟",
  ]);
  assert.doesNotMatch(source, /چند نفر بالای ۷۰ گرفتند؟/);
  assert.match(source, /پیش از ارسال پرسش، یک آزمون انتخاب کنید/);
});
