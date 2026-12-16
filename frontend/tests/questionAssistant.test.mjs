import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import module from 'node:module';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';

const sourcePath = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src/services/questionAssistant.ts');
const source = fs.readFileSync(sourcePath, 'utf8');
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
}).outputText;

let requestedPaths;
let requestOptions;
let networkFailure = false;
let responseStatus = 200;
let responseBody = '';
const originalLoad = module._load;
module._load = function (request, parent, isMain) {
  if (request === '@/lib/staffAuth') {
    return {
      authenticatedApiRequest: async (url, init = {}) => {
        requestedPaths.push(url);
        requestOptions = init;
        if (networkFailure) throw new Error('network');
        return new Response(responseBody, { status: responseStatus });
      },
    };
  }
  return originalLoad.call(this, request, parent, isMain);
};
const loaded = new module.Module(sourcePath, import.meta);
loaded.filename = sourcePath;
loaded.paths = module.Module._nodeModulePaths(path.dirname(sourcePath));
loaded._compile(compiled, sourcePath);
module._load = originalLoad;
const { sendQuestionAssistantMessage, QuestionAssistantError } = loaded.exports;

function prepare(status, body) {
  requestedPaths = [];
  requestOptions = null;
  networkFailure = false;
  responseStatus = status;
  responseBody = typeof body === 'string' ? body : JSON.stringify(body);
}

const history = [
  { role: 'user', content: 'سلام' },
  { role: 'assistant', content: 'بفرمایید' },
  { role: 'user', content: 'یک سؤال منطقی بساز' },
];

test('sends the conversation history to the dedicated endpoint and returns the answer', async () => {
  prepare(200, { answer: 'سؤال پیشنهادی: ...' });
  const answer = await sendQuestionAssistantMessage(history);
  assert.equal(answer, 'سؤال پیشنهادی: ...');
  assert.deepEqual(requestedPaths, ['/api/v1/question-assistant/chat']);
  assert.equal(requestOptions.method, 'POST');
  assert.equal(requestOptions.cache, 'no-store');
  assert.deepEqual(JSON.parse(requestOptions.body), { messages: history });
});

test('maps http failures to typed error kinds', async () => {
  for (const [status, kind] of [[401, 'authentication'], [422, 'invalid-request'], [504, 'timeout'], [500, 'service']]) {
    prepare(status, { detail: 'sensitive' });
    await assert.rejects(sendQuestionAssistantMessage(history), (error) => {
      assert.ok(error instanceof QuestionAssistantError);
      assert.equal(error.kind, kind);
      assert.ok(!String(error.message).includes('sensitive'));
      return true;
    });
  }
});

test('network failure maps to the network kind', async () => {
  prepare(200, { answer: 'x' });
  networkFailure = true;
  await assert.rejects(sendQuestionAssistantMessage(history), (error) => error.kind === 'network');
});

test('invalid or oversized answers are rejected as service errors', async () => {
  for (const body of ['not json', { answer: '   ' }, { answer: 'a'.repeat(16001) }, { other: 'x' }]) {
    prepare(200, body);
    await assert.rejects(sendQuestionAssistantMessage(history), (error) => error.kind === 'service');
  }
});