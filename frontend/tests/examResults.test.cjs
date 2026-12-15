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
let requestOptions;
let networkFailure = false;
let authFailure = false;
let responseStatus = 200;
let waitForAbort = false;
let receivedSignal;
const originalLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === '@/lib/staffAuth') {
    return {
      authenticatedApiRequest: async (url, init = {}) => {
        requestedPaths.push(url);
        requestOptions = init;
        receivedSignal = init.signal;
        if (waitForAbort) return new Promise((resolve, reject) => init.signal.addEventListener('abort', () => reject(new Error('aborted')), { once: true }));
        if (networkFailure) throw new Error('network');
        if (authFailure) return new Response('{"detail":"sensitive"}', { status: 401 });
        const body = replies[url];
        return new Response(body ? JSON.stringify(body) : '', { status: body ? responseStatus : 404 });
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
const { listExamResults, getExamResult, getAttemptDetails, recordAttemptDecision, filterExamAttempts, summarizeExamAttempts } = loaded.exports;

function prepare(attempts, statistics) {
  requestedPaths = [];
  requestOptions = null;
  networkFailure = false;
  authFailure = false;
  responseStatus = 200;
  waitForAbort = false;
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

test('loads one real exam detail by numeric id and handles exams with no attempts', async () => {
  prepare([], { state: 'empty', eligible_finalized_score_count: 0 });
  const result = await getExamResult(23);
  assert.deepEqual(requestedPaths, ['/api/v1/exams', '/api/v1/exams/23/attempts', '/api/v1/hr/exams/23/score-statistics']);
  assert.equal(result.exam.id, 23);
  assert.deepEqual(result.attempts, []);
  await assert.rejects(getExamResult(0), (error) => error.status === 422);
  replies['/api/v1/exams'] = [];
  await assert.rejects(getExamResult(23), (error) => error.status === 404);
});

test('filters and summarizes real attempt rows while keeping Backend score statistics separate', async () => {
  const live = await requireLiveAttempt();
  const filtered = filterExamAttempts(live, { query: '90', status: 'ثبت‌شده', decision: 'نامشخص', minimumScore: 80 });
  assert.equal(filtered.length, 1);
  const summary = summarizeExamAttempts(live);
  assert.equal(summary.submitted, 1);
  assert.equal(summary.tabHidden, 1);
  assert.equal(summary.idleEvents, 0);
});

function requireLiveAttempt() {
  prepare([attempt], { state: 'available', data: { eligible_finalized_score_count: 1, average_score: 18, minimum_score: 18, maximum_score: 18 } });
  return getExamResult(23).then((result) => result.attempts);
}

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

const attemptDetails = {
  attempt_id: 501, exam_id: 23, candidate_id: 90, first_name: 'Sara', last_name: 'Test', email: null, phone: null,
  status: 'Submitted', created_at: '2026-01-01T00:00:00Z', started_at: '2026-01-01T01:00:00Z', completed_at: '2026-01-01T01:30:00Z',
  net_duration_seconds: 1200, official_score: '18.00', max_score: '20.00', recording_completeness: 'Complete',
  recordings: [{ recording_id: 1, source: 'webcam', status: 'Completed', started_at: null, ended_at: null, file_size_bytes: null, media_type: 'video/webm' }],
  event_counts: { total_event_count: 1, tab_hidden_count: 1, tab_visible_count: 0, copy_attempt_count: 0, paste_attempt_count: 0, idle_count: 0 },
  events: [{ event_id: 2, event_type: 'TabHidden', occurred_at: '2026-01-01T01:10:00Z', duration_seconds: 12 }],
  hr_decision: 'Unset', hr_decided_by: null, hr_decision_updated_at: null,
};

test('loads and adapts attempt detail by its real exam and attempt ids', async () => {
  authFailure = false; networkFailure = false; responseStatus = 200;
  requestedPaths = [];
  replies = { '/api/v1/hr/exams/23/attempts/501': attemptDetails };
  const detail = await getAttemptDetails(23, 501);
  assert.deepEqual(requestedPaths, ['/api/v1/hr/exams/23/attempts/501']);
  assert.equal(detail.attemptId, 501);
  assert.equal(detail.examId, 23);
  assert.equal(detail.officialScore, 18);
  assert.equal(detail.events[0].duration_seconds, 12);
  assert.equal(detail.recordings[0].source, 'webcam');
});

test('keeps empty events, absent recordings and missing official score as empty data', async () => {
  authFailure = false; networkFailure = false; responseStatus = 200;
  requestedPaths = [];
  replies = { '/api/v1/hr/exams/23/attempts/501': { ...attemptDetails, official_score: null, max_score: null, recording_completeness: 'None', recordings: [], events: [], event_counts: { ...attemptDetails.event_counts, total_event_count: 0 } } };
  const detail = await getAttemptDetails(23, 501);
  assert.equal(detail.officialScore, null);
  assert.deepEqual(detail.recordings, []);
  assert.deepEqual(detail.events, []);
});

test('handles missing attempt, API error and network error without exposing service details', async () => {
  authFailure = false; networkFailure = false; responseStatus = 200;
  replies = {};
  await assert.rejects(getAttemptDetails(23, 501), (error) => error.status === 404);
  replies = { '/api/v1/hr/exams/23/attempts/501': { detail: 'internal stack trace' } };
  responseStatus = 500;
  await assert.rejects(getAttemptDetails(23, 501), (error) => !error.message.includes('internal stack trace'));
  networkFailure = true;
  await assert.rejects(getAttemptDetails(23, 501), /ارتباط با سرور برقرار نشد/);
  networkFailure = false;
  authFailure = true;
  await assert.rejects(getAttemptDetails(23, 501), (error) => error.status === 401 && !error.message.includes('sensitive'));
  authFailure = false;
});

test('passes cancellation through to the in-flight details request', async () => {
  waitForAbort = true;
  const controller = new AbortController();
  const pending = getAttemptDetails(23, 501, controller.signal);
  assert.equal(receivedSignal, controller.signal);
  controller.abort();
  await assert.rejects(pending);
  waitForAbort = false;
});

test('posts only valid decisions to the existing endpoint and validates the persisted response', async () => {
  authFailure = false; networkFailure = false; responseStatus = 200; requestedPaths = [];
  for (const decision of ['Accepted', 'Rejected', 'Needs Review']) {
    requestedPaths = [];
    const response = { attempt_id: 501, hr_decision: decision, hr_decided_by_id: 7, hr_decision_updated_at: '2026-01-02T00:00:00Z' };
    replies = { '/api/v1/hr/attempts/501/decision': response };
    const saved = await recordAttemptDecision(501, decision);
    assert.deepEqual(requestedPaths, ['/api/v1/hr/attempts/501/decision']);
    assert.equal(requestOptions.method, 'POST');
    assert.deepEqual(JSON.parse(requestOptions.body), { decision });
    assert.deepEqual(saved, response);
  }

  requestedPaths = [];
  await assert.rejects(recordAttemptDecision(0, 'Rejected'), (error) => error.status === 422);
  await assert.rejects(recordAttemptDecision(501, 'Unset'), (error) => error.status === 422);
  assert.deepEqual(requestedPaths, []);
});

test('maps decision API authorization, validation and server errors without leaking response details', async () => {
  authFailure = false; networkFailure = false; requestedPaths = [];
  for (const [status, decision] of [[401, 'Accepted'], [403, 'Rejected'], [404, 'Needs Review'], [422, 'Accepted'], [500, 'Rejected']]) {
    responseStatus = status;
    replies = { '/api/v1/hr/attempts/501/decision': { detail: 'private backend trace' } };
    await assert.rejects(recordAttemptDecision(501, decision), (error) => error.status === status && !error.message.includes('private backend trace'));
  }
  networkFailure = true;
  await assert.rejects(recordAttemptDecision(501, 'Accepted'), /ارتباط با سرور برقرار نشد/);
  networkFailure = false;
});
