const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const ts = require('typescript');

const sourcePath = path.resolve(__dirname, '../src/services/examResults.ts');
const source = fs.readFileSync(sourcePath, 'utf8');
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
}).outputText;

let replies;
let requestedPaths;
let networkFailure = false;
let authFailure = false;
const originalLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === '@/lib/staffAuth') {
    return {
      authenticatedApiRequest: async (url) => {
        requestedPaths.push(url);
        if (networkFailure) throw new Error('network');
        if (authFailure) return new Response('{"detail":"sensitive"}', { status: 401 });
        const body = replies[url];
        if (!body) return new Response('', { status: 404 });
        return new Response(JSON.stringify(body), { status: 200 });
      },
    };
  }
  return originalLoad.call(this, request, parent, isMain);
};
const loaded = new Module(sourcePath, module);
loaded.filename = sourcePath;
loaded.paths = Module._nodeModulePaths(path.dirname(sourcePath));
loaded._compile(compiled, sourcePath);
Module._load = originalLoad;
const { listExamResults } = loaded.exports;

function prepare(attempts, statistics) {
  requestedPaths = [];
  networkFailure = false;
  authFailure = false;
  replies = {
    '/api/v1/exams': [{ id: 23, name: 'Assessment', status: 'Published', duration_minutes: 25, available_from: '2026-01-01T00:00:00Z', available_until: '2026-02-01T00:00:00Z' }],
    '/api/v1/exams/23/attempts': attempts,
    '/api/v1/hr/exams/23/score-statistics': statistics,
  };
}

const attempt = {
  attempt_id: 501, candidate_id: 90, first_name: 'Sara', last_name: 'Test', email: null, phone: null,
  status: 'Submitted', started_at: '2026-01-01T01:00:00Z', completed_at: '2026-01-01T01:30:00Z',
  net_duration_seconds: 1200, official_score: '18.00', max_score: '20.00', recording_completeness: 'Complete',
  total_event_count: 2, tab_hidden_count: 1, tab_visible_count: 1, copy_attempt_count: 0,
  paste_attempt_count: 0, idle_count: 0, hr_decision: 'Unset', hr_decided_by: null, hr_decision_updated_at: null,
};

test('loads exams, attempts and backend score statistics using authenticated API paths', async () => {
  prepare([attempt], { state: 'available', data: { eligible_finalized_score_count: 1, average_score: 18, minimum_score: 18, maximum_score: 18 } });
  const [result] = await listExamResults();
  assert.deepEqual(requestedPaths, ['/api/v1/exams', '/api/v1/exams/23/attempts', '/api/v1/hr/exams/23/score-statistics']);
  assert.equal(result.exam.id, 23);
  assert.equal(result.attempts[0].id, '501');
  assert.equal(result.attempts[0].examId, '23');
  assert.equal(result.attempts[0].score, 90);
  assert.equal(result.attempts[0].netDurationMinutes, 20);
  assert.equal(result.attempts[0].status, 'ثبت‌شده');
  assert.equal(result.statistics.data.average_score, 18);
});

test('represents an exam without attempts and scores as empty without inventing score data', async () => {
  prepare([], { state: 'empty', eligible_finalized_score_count: 0 });
  const [result] = await listExamResults();
  assert.deepEqual(result.attempts, []);
  assert.deepEqual(result.statistics, { state: 'empty', eligible_finalized_score_count: 0 });
  assert.equal(result.report.totalAttempts, 0);
  assert.equal(result.report.avgScore, 0);
});

test('rejects invalid backend responses and reports network failures without backend details', async () => {
  prepare([{ ...attempt, status: 'Unknown' }], { state: 'empty', eligible_finalized_score_count: 0 });
  await assert.rejects(listExamResults(), /ساختار پاسخ نتایج معتبر نیست/);
  prepare([], { state: 'empty', eligible_finalized_score_count: 0 });
  networkFailure = true;
  await assert.rejects(listExamResults(), /ارتباط با سرور برقرار نشد/);
  networkFailure = false;
  authFailure = true;
  await assert.rejects(listExamResults(), (error) => {
    assert.match(error.message, /دریافت اطلاعات نتایج انجام نشد/);
    assert.doesNotMatch(error.message, /sensitive/);
    return true;
  });
});
