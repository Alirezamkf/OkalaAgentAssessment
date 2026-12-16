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

test("global report sends only the question through the authenticated API", async () => {
  installBrowser();
  auth.setStaffSessionToken("opaque-token");
  const calls = [];
  globalThis.fetch = async (path, init) => {
    calls.push({ path, init, body: JSON.parse(init.body) });
    return Response.json({ answer: "Report ready", report_attempt_ids: [] });
  };

  const answer = await assistant.sendAssistantChatMessage("Count attempts by status?");
  assert.deepEqual(answer, {
    answer: "Report ready",
    report_attempt_ids: [],
    requires_exam_template_selection: false,
    agent_unavailable: false,
  });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path.toString(), "http://localhost:3000/api/v1/assistant/chat");
  assert.deepEqual(calls[0].body, { message: "Count attempts by status?" });
  assert.equal(new Headers(calls[0].init.headers).get("Authorization"), "Bearer opaque-token");
  assert.equal(calls[0].init.cache, "no-store");
});

test("template selection is validated and sent only as exam_template_id", async () => {
  installBrowser();
  auth.setStaffSessionToken("opaque-token");
  const calls = [];
  globalThis.fetch = async (_path, init) => {
    calls.push(JSON.parse(init.body));
    return Response.json({ answer: "Score report ready" });
  };

  assert.equal(assistant.resolveAssistantExamTemplateId("125", [12, 125]), 125);
  assert.equal(assistant.resolveAssistantExamTemplateId("12", [12, 125]), 12);
  for (const invalid of ["", "999", "template-125", "1.5"]) {
    assert.equal(assistant.resolveAssistantExamTemplateId(invalid, [12, 125]), null);
  }
  await assistant.sendAssistantChatMessage("Score statistics", 125);
  assert.deepEqual(calls, [{ message: "Score statistics", exam_template_id: 125 }]);
});

test("selection-required and Agent-unavailable response flags are preserved", async () => {
  installBrowser();
  auth.setStaffSessionToken("opaque-token");
  const responses = [
    { answer: "Choose a template", requires_exam_template_selection: true },
    { answer: "Backend result", report_attempt_ids: [991, 992], agent_unavailable: true },
  ];
  globalThis.fetch = async () => Response.json(responses.shift());

  assert.deepEqual(await assistant.sendAssistantChatMessage("Average score?"), {
    answer: "Choose a template",
    report_attempt_ids: [],
    requires_exam_template_selection: true,
    agent_unavailable: false,
  });
  assert.deepEqual(await assistant.sendAssistantChatMessage("Highest event count?"), {
    answer: "Backend result",
    report_attempt_ids: [991, 992],
    requires_exam_template_selection: false,
    agent_unavailable: true,
  });
});

test("invalid template IDs and malformed responses are rejected", async () => {
  installBrowser();
  auth.setStaffSessionToken("opaque-token");
  let calls = 0;
  globalThis.fetch = async () => {
    calls += 1;
    return Response.json({ answer: "ok", agent_unavailable: "yes" });
  };

  for (const templateId of [0, -1, 1.5, Number.NaN, Number.MAX_SAFE_INTEGER + 1]) {
    await assert.rejects(
      assistant.sendAssistantChatMessage("Score statistics", templateId),
      (error) => error instanceof assistant.AssistantChatError && error.kind === "invalid-request",
    );
  }
  assert.equal(calls, 0);
  await assert.rejects(
    assistant.sendAssistantChatMessage("Status counts"),
    (error) => error instanceof assistant.AssistantChatError && error.kind === "service",
  );
});

test("AI-FR-04 FAQ still contains the four approved questions and no legacy exam scope", async () => {
  const source = await readFile(
    new URL("../src/components/hr/ResultsView.tsx", import.meta.url),
    "utf8",
  );
  const faq = source.match(/const FAQ_CHIPS = \[([\s\S]*?)\];/)?.[1];
  assert.ok(faq);
  assert.equal([...faq.matchAll(/^\s*'/gm)].length, 4);
  assert.doesNotMatch(source, /assistant-exam-select|resolveAssistantExamId|exam_id\s*:/);
  assert.match(source, /assistant-template-select/);
});
