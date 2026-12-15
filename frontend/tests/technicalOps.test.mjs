import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { test } from "node:test";

const require = createRequire(import.meta.url);
const typescript = require("../node_modules/typescript");

/**
 * Loads a TypeScript module from src/ the same way tests/staffAuth.test.mjs
 * does: transpile with the project's own typescript, then import from a data
 * URL. `@/` specifiers are rewritten to the data URL of the module they point
 * at, so the modules under test are the real source files.
 */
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
const auth = authModule.module;
const technicalModule = await loadTs("../src/services/technical.ts", {
  '"@/lib/staffAuth"': JSON.stringify(authModule.url),
});
const technical = technicalModule.module;
const opsModule = await loadTs("../src/lib/technicalOps.ts", {
  '"@/services/technical"': JSON.stringify(technicalModule.url),
});
const ops = opsModule.module;

const ORIGIN = "http://localhost:3000";

function installWindow() {
  const dispatched = [];
  globalThis.window = {
    location: { origin: ORIGIN },
    dispatchEvent: (event) => dispatched.push(event.type),
  };
  return dispatched;
}

function signIn() {
  auth.setStaffSessionToken("opaque-token");
}

const healthPayload = (overrides = {}) => ({
  status: "healthy",
  service: "backend",
  checked_at: "2026-12-15T09:30:00Z",
  duration_ms: 12.5,
  services: {
    backend: { status: "healthy", latency_ms: 0.4, detail: null },
    postgresql: { status: "healthy", latency_ms: 1.2, detail: null },
    agent_service: { status: "healthy", latency_ms: 4.1, detail: null },
    agent_connection: { status: "healthy", latency_ms: 4.1, detail: null },
  },
  ...overrides,
});

const eventPayload = (overrides = {}) => ({
  event_id: "evt-1",
  timestamp: "2026-12-15T09:29:00Z",
  severity: "error",
  service: "postgresql",
  category: "database_error",
  message: "PostgreSQL connectivity failure",
  correlation_fingerprint: "fp-abc123",
  http_status: 500,
  error_type: "OperationalError",
  ...overrides,
});

const diagnosticsPayload = (overrides = {}) => ({
  ...healthPayload(),
  diagnostics_scope: "operational",
  events: {
    events: [eventPayload()],
    total: 1,
    limit: 50,
    offset: 0,
  },
  ...overrides,
});

function captureFetch(responder) {
  const calls = [];
  globalThis.fetch = async (path, init) => {
    const url = typeof path === "string" ? path : path.toString();
    calls.push({ url, init });
    return responder(url, init);
  };
  return calls;
}

// ---------------------------------------------------------------------------
// 1. Successful health response
// ---------------------------------------------------------------------------

test("health response is parsed into the real contract", async () => {
  installWindow();
  signIn();
  captureFetch(() => Response.json(healthPayload()));

  const health = await technical.fetchTechnicalHealth();

  assert.equal(health.status, "healthy");
  assert.equal(health.service, "backend");
  assert.equal(health.checked_at, "2026-12-15T09:30:00Z");
  assert.equal(health.duration_ms, 12.5);
  assert.equal(health.services.postgresql.latency_ms, 1.2);
  assert.equal(health.services.agent_connection.detail, null);
});

test("health rendering exposes overall status, per-service status, latency and timestamp", async () => {
  installWindow();
  signIn();
  captureFetch(() => Response.json(healthPayload()));
  const health = await technical.fetchTechnicalHealth();

  const cards = ops.buildServiceCards(health);
  assert.deepEqual(
    cards.map((card) => card.key),
    ["backend", "postgresql", "agent_service", "agent_connection"],
  );
  assert.equal(cards[0].descriptor.name, "Backend API");
  assert.equal(ops.statusLabelFa(health.status), "سالم");
  assert.equal(ops.formatLatency(1.2), "۱.۲۰ میلی‌ثانیه");
  assert.ok(ops.formatTimestamp(health.checked_at).length > 0);
});

// ---------------------------------------------------------------------------
// 2. All three statuses
// ---------------------------------------------------------------------------

test("all three statuses render with distinct labels and tones", () => {
  assert.equal(ops.statusLabelFa("healthy"), "سالم");
  assert.equal(ops.statusLabelFa("degraded"), "هشدار");
  assert.equal(ops.statusLabelFa("unhealthy"), "ناسالم");

  assert.notEqual(ops.statusBadgeClass("healthy"), ops.statusBadgeClass("degraded"));
  assert.notEqual(ops.statusBadgeClass("degraded"), ops.statusBadgeClass("unhealthy"));

  const degraded = healthPayload({
    status: "degraded",
    services: {
      ...healthPayload().services,
      agent_service: { status: "degraded", latency_ms: 1500, detail: "agent_slow" },
    },
  });
  const banner = ops.buildOverviewBanner(degraded);
  assert.equal(banner.tone, "warning");
  assert.ok(banner.desc.includes("Agent Service"));

  const unhealthy = healthPayload({
    status: "unhealthy",
    services: {
      ...healthPayload().services,
      postgresql: { status: "unhealthy", latency_ms: null, detail: "database_unavailable" },
    },
  });
  assert.equal(ops.buildOverviewBanner(unhealthy).tone, "error");
  assert.equal(ops.buildOverviewBanner(healthPayload()).tone, "success");
});

// ---------------------------------------------------------------------------
// 3. Missing optional fields
// ---------------------------------------------------------------------------

test("missing latency and detail are handled without inventing values", async () => {
  installWindow();
  signIn();
  captureFetch(() =>
    Response.json(
      healthPayload({
        services: {
          backend: { status: "healthy" },
          postgresql: { status: "unhealthy", detail: "database_timeout" },
          agent_service: { status: "unhealthy" },
          agent_connection: { status: "degraded" },
        },
      }),
    ),
  );

  const health = await technical.fetchTechnicalHealth();

  assert.equal(health.services.backend.latency_ms, null);
  assert.equal(health.services.backend.detail, null);
  assert.equal(ops.formatLatency(null), "اندازه‌گیری نشده");
  assert.equal(ops.describeDetail(null), null);
  assert.equal(ops.describeDetail("database_timeout"), "پایگاه داده در زمان مجاز پاسخ نداد.");
  // An unknown code is still shown as a code, never dropped.
  assert.equal(ops.describeDetail("something_new"), "کد تشخیصی: something_new");
});

// ---------------------------------------------------------------------------
// 4. Diagnostics and event rendering
// ---------------------------------------------------------------------------

test("diagnostics response carries health plus a page of events", async () => {
  installWindow();
  signIn();
  captureFetch(() => Response.json(diagnosticsPayload()));

  const diagnostics = await technical.fetchTechnicalDiagnostics({ limit: 50, offset: 0 });

  assert.equal(diagnostics.diagnostics_scope, "operational");
  assert.equal(diagnostics.status, "healthy");
  assert.equal(diagnostics.events.total, 1);
  assert.equal(diagnostics.events.limit, 50);
  assert.equal(diagnostics.events.offset, 0);

  const [event] = diagnostics.events.events;
  assert.equal(event.event_id, "evt-1");
  assert.equal(event.severity, "error");
  assert.equal(event.service, "postgresql");
  assert.equal(event.category, "database_error");
  assert.equal(event.message, "PostgreSQL connectivity failure");
  assert.equal(event.http_status, 500);
  assert.equal(event.error_type, "OperationalError");
  assert.equal(event.correlation_fingerprint, "fp-abc123");

  assert.equal(ops.severityLabelFa("error"), "خطا");
  assert.equal(ops.categoryLabelFa("database_error"), "خطای پایگاه داده");
  assert.equal(ops.eventServiceLabelFa("agent_service"), "Agent Service");
});

// ---------------------------------------------------------------------------
// 5. Filters are sent to the API
// ---------------------------------------------------------------------------

test("severity, service and category filters go to the API as query parameters", async () => {
  installWindow();
  signIn();
  const calls = captureFetch(() => Response.json(diagnosticsPayload()));

  await technical.fetchTechnicalDiagnostics({
    severity: "error",
    service: "agent_service",
    category: "agent_service_error",
    limit: 25,
    offset: 50,
  });

  const requested = new URL(calls[0].url);
  assert.equal(requested.pathname, "/api/v1/technical/diagnostics");
  assert.equal(requested.searchParams.get("severity"), "error");
  assert.equal(requested.searchParams.get("service"), "agent_service");
  assert.equal(requested.searchParams.get("category"), "agent_service_error");
  assert.equal(requested.searchParams.get("limit"), "25");
  assert.equal(requested.searchParams.get("offset"), "50");
});

test("time range filters are sent as ISO timestamps", async () => {
  installWindow();
  signIn();
  const calls = captureFetch(() => Response.json(diagnosticsPayload()));

  await technical.fetchTechnicalDiagnostics({
    since: "2026-12-15T08:00:00.000Z",
    until: "2026-12-15T10:00:00.000Z",
  });

  const requested = new URL(calls[0].url);
  assert.equal(requested.searchParams.get("since"), "2026-12-15T08:00:00.000Z");
  assert.equal(requested.searchParams.get("until"), "2026-12-15T10:00:00.000Z");
});

// ---------------------------------------------------------------------------
// 6. Correlation ID lookup is sent unhashed
// ---------------------------------------------------------------------------

test("correlation id is sent exactly as entered, never hashed in the browser", async () => {
  installWindow();
  signIn();
  const calls = captureFetch(() => Response.json(diagnosticsPayload()));

  const entered = "COR-84219-abc";
  await technical.fetchTechnicalDiagnostics({ correlation_id: entered });

  const requested = new URL(calls[0].url);
  assert.equal(requested.searchParams.get("correlation_id"), entered);
  // The raw value is what is sent; the fingerprint is only ever read from the response.
  assert.ok(!calls[0].url.includes("fingerprint"));
});

// ---------------------------------------------------------------------------
// 7. Pagination and total count
// ---------------------------------------------------------------------------

test("pagination window reports range, total and next/previous availability", () => {
  const page = {
    events: [eventPayload()],
    total: 120,
    limit: 50,
    offset: 50,
  };
  const windowInfo = ops.pageWindow(page);

  assert.equal(windowInfo.from, 51);
  assert.equal(windowInfo.to, 51);
  assert.equal(windowInfo.total, 120);
  assert.equal(windowInfo.hasPrevious, true);
  assert.equal(windowInfo.hasNext, true);

  const lastPage = ops.pageWindow({ ...page, offset: 100 });
  assert.equal(lastPage.hasNext, false);
  assert.equal(lastPage.hasPrevious, true);
});

test("page requests carry limit and offset", async () => {
  installWindow();
  signIn();
  const calls = captureFetch(() => Response.json(diagnosticsPayload()));

  await technical.fetchTechnicalDiagnostics({ limit: 50, offset: 100 });

  const requested = new URL(calls[0].url);
  assert.equal(requested.searchParams.get("limit"), "50");
  assert.equal(requested.searchParams.get("offset"), "100");
});

// ---------------------------------------------------------------------------
// 8. Pagination resets when filters change
// ---------------------------------------------------------------------------

test("changing a filter resets pagination to the first page", () => {
  let state = ops.initialTechnicalOpsState;
  state = ops.technicalOpsReducer(state, {
    type: "events/setPage",
    offset: 100,
  });
  assert.equal(state.events.query.offset, 100);

  state = ops.technicalOpsReducer(state, {
    type: "events/setFilters",
    filters: { severity: "error", limit: 50, offset: 0 },
  });

  assert.equal(state.events.query.offset, 0);
  assert.equal(state.events.query.severity, "error");
  // The previous page belonged to the previous filters and is dropped.
  assert.equal(state.events.page, null);
  assert.equal(state.events.status, "loading");
});

test("setting the same filters again does not trigger a new request", () => {
  let state = ops.technicalOpsReducer(ops.initialTechnicalOpsState, {
    type: "events/setFilters",
    filters: { severity: "error", limit: 50, offset: 0 },
  });
  const before = state;
  state = ops.technicalOpsReducer(state, {
    type: "events/setFilters",
    filters: { severity: "error", limit: 50, offset: 0 },
  });
  assert.equal(state, before);
});

// ---------------------------------------------------------------------------
// 9. Empty events response
// ---------------------------------------------------------------------------

test("an empty events page is a valid, successful response", async () => {
  installWindow();
  signIn();
  captureFetch(() =>
    Response.json(
      diagnosticsPayload({
        events: { events: [], total: 0, limit: 50, offset: 0 },
      }),
    ),
  );

  const diagnostics = await technical.fetchTechnicalDiagnostics({ limit: 50, offset: 0 });

  assert.deepEqual(diagnostics.events.events, []);
  assert.equal(diagnostics.events.total, 0);
  const windowInfo = ops.pageWindow(diagnostics.events);
  assert.equal(windowInfo.from, 0);
  assert.equal(windowInfo.to, 0);
  assert.equal(windowInfo.hasNext, false);
  assert.equal(windowInfo.hasPrevious, false);
});

// ---------------------------------------------------------------------------
// 10. Health API failure
// ---------------------------------------------------------------------------

test("a failed health request surfaces an error kind, not a fake status", async () => {
  installWindow();
  signIn();
  captureFetch(() => new Response("upstream down", { status: 503 }));

  await assert.rejects(
    technical.fetchTechnicalHealth(),
    (error) => error instanceof technical.TechnicalApiError && error.kind === "service" && error.status === 503,
  );
});

test("a network failure is classified as network", async () => {
  installWindow();
  signIn();
  globalThis.fetch = async () => {
    throw new TypeError("connection refused");
  };

  await assert.rejects(
    technical.fetchTechnicalHealth(),
    (error) => error instanceof technical.TechnicalApiError && error.kind === "network",
  );
});

test("a malformed health payload is rejected rather than rendered", async () => {
  installWindow();
  signIn();
  captureFetch(() => Response.json({ status: "healthy" }));

  await assert.rejects(
    technical.fetchTechnicalHealth(),
    (error) => error instanceof technical.TechnicalApiError && error.kind === "invalid-response",
  );
});

test("health failure clears data so nothing stale is shown", () => {
  let state = ops.technicalOpsReducer(ops.initialTechnicalOpsState, {
    type: "health/request",
    requestId: 1,
  });
  state = ops.technicalOpsReducer(state, {
    type: "health/success",
    requestId: 1,
    data: healthPayload(),
    at: "2026-12-15T09:30:00Z",
  });
  assert.equal(state.health.status, "ready");

  state = ops.technicalOpsReducer(state, { type: "health/request", requestId: 2 });
  state = ops.technicalOpsReducer(state, {
    type: "health/failure",
    requestId: 2,
    error: "service",
  });

  assert.equal(state.health.status, "error");
  assert.equal(state.health.error, "service");
  assert.equal(state.health.data, null);
});

// ---------------------------------------------------------------------------
// 11. Diagnostics API failure
// ---------------------------------------------------------------------------

test("a failed diagnostics request surfaces an error and drops the page", () => {
  let state = ops.technicalOpsReducer(ops.initialTechnicalOpsState, {
    type: "events/request",
    requestId: 1,
  });
  state = ops.technicalOpsReducer(state, {
    type: "events/success",
    requestId: 1,
    query: state.events.query,
    page: { events: [eventPayload()], total: 1, limit: 50, offset: 0 },
    at: "2026-12-15T09:30:00Z",
  });
  assert.equal(state.events.page.events.length, 1);

  state = ops.technicalOpsReducer(state, { type: "events/request", requestId: 2 });
  state = ops.technicalOpsReducer(state, {
    type: "events/failure",
    requestId: 2,
    query: state.events.query,
    error: "service",
  });

  assert.equal(state.events.status, "error");
  assert.equal(state.events.error, "service");
  assert.equal(state.events.page, null);
});

// ---------------------------------------------------------------------------
// 12. Independent failure of the two requests
// ---------------------------------------------------------------------------

test("health success and diagnostics failure are represented independently", () => {
  let state = ops.technicalOpsReducer(ops.initialTechnicalOpsState, {
    type: "health/request",
    requestId: 1,
  });
  state = ops.technicalOpsReducer(state, {
    type: "events/request",
    requestId: 1,
  });
  state = ops.technicalOpsReducer(state, {
    type: "health/success",
    requestId: 1,
    data: healthPayload(),
    at: "2026-12-15T09:30:00Z",
  });
  state = ops.technicalOpsReducer(state, {
    type: "events/failure",
    requestId: 1,
    query: state.events.query,
    error: "network",
  });

  assert.equal(state.health.status, "ready");
  assert.equal(state.health.data.status, "healthy");
  assert.equal(state.events.status, "error");
  assert.equal(state.events.error, "network");
  assert.equal(state.events.page, null);
});

// ---------------------------------------------------------------------------
// 13. Loading and refresh states
// ---------------------------------------------------------------------------

test("first load is a loading state and a later load is a refresh state", () => {
  let state = ops.technicalOpsReducer(ops.initialTechnicalOpsState, {
    type: "health/request",
    requestId: 1,
  });
  assert.equal(state.health.status, "loading");
  assert.equal(state.health.refreshing, false);

  state = ops.technicalOpsReducer(state, {
    type: "health/success",
    requestId: 1,
    data: healthPayload(),
    at: "2026-12-15T09:30:00Z",
  });
  assert.equal(state.health.status, "ready");

  state = ops.technicalOpsReducer(state, { type: "health/request", requestId: 2 });
  assert.equal(state.health.status, "ready");
  assert.equal(state.health.refreshing, true);
  // The last successful data stays visible while refreshing.
  assert.ok(state.health.data);

  state = ops.technicalOpsReducer(state, {
    type: "health/success",
    requestId: 2,
    data: healthPayload(),
    at: "2026-12-15T09:35:00Z",
  });
  assert.equal(state.health.refreshing, false);
  assert.equal(state.health.lastSuccessAt, "2026-12-15T09:35:00Z");
});

// ---------------------------------------------------------------------------
// 14. Stale responses never overwrite newer results
// ---------------------------------------------------------------------------

test("a slower response for an older request is discarded", () => {
  let state = ops.technicalOpsReducer(ops.initialTechnicalOpsState, {
    type: "events/request",
    requestId: 1,
  });
  // A second request starts before the first answers.
  state = ops.technicalOpsReducer(state, { type: "events/request", requestId: 2 });

  // The older request's response arrives late.
  state = ops.technicalOpsReducer(state, {
    type: "events/success",
    requestId: 1,
    query: state.events.query,
    page: { events: [eventPayload({ event_id: "stale" })], total: 1, limit: 50, offset: 0 },
    at: "2026-12-15T09:30:00Z",
  });
  assert.equal(state.events.page, null);

  state = ops.technicalOpsReducer(state, {
    type: "events/success",
    requestId: 2,
    query: state.events.query,
    page: { events: [eventPayload({ event_id: "fresh" })], total: 1, limit: 50, offset: 0 },
    at: "2026-12-15T09:31:00Z",
  });
  assert.equal(state.events.page.events[0].event_id, "fresh");
});

test("a response for filters the user already changed is discarded", () => {
  let state = ops.technicalOpsReducer(ops.initialTechnicalOpsState, {
    type: "events/request",
    requestId: 1,
  });
  const oldQuery = state.events.query;

  state = ops.technicalOpsReducer(state, {
    type: "events/setFilters",
    filters: { severity: "warning", limit: 50, offset: 0 },
  });
  state = ops.technicalOpsReducer(state, { type: "events/request", requestId: 2 });

  // The old filter's response lands after the filter changed.
  state = ops.technicalOpsReducer(state, {
    type: "events/success",
    requestId: 1,
    query: oldQuery,
    page: { events: [eventPayload({ event_id: "old-filter" })], total: 1, limit: 50, offset: 0 },
    at: "2026-12-15T09:30:00Z",
  });
  assert.equal(state.events.page, null);
  assert.equal(state.events.query.severity, "warning");
});

test("a health response for an older request is discarded", () => {
  let state = ops.technicalOpsReducer(ops.initialTechnicalOpsState, {
    type: "health/request",
    requestId: 1,
  });
  state = ops.technicalOpsReducer(state, { type: "health/request", requestId: 2 });
  state = ops.technicalOpsReducer(state, {
    type: "health/success",
    requestId: 1,
    data: healthPayload({ status: "unhealthy" }),
    at: "2026-12-15T09:30:00Z",
  });
  assert.equal(state.health.data, null);
});

// ---------------------------------------------------------------------------
// 15. No mock operational data after a failure
// ---------------------------------------------------------------------------

test("no seeded operational data exists to fall back on", async () => {
  const seed = await readFile(new URL("../src/data/seedData.ts", import.meta.url), "utf8");
  for (const name of [
    "INITIAL_TECH_SERVICES",
    "INITIAL_OPERATIONAL_ERRORS",
    "INITIAL_DIAGNOSTIC_EVENTS",
    "INITIAL_TECHNICAL_LOGS",
  ]) {
    assert.ok(!seed.includes(name), `${name} must be removed from seedData`);
  }
  // Unrelated seed data is preserved.
  assert.ok(seed.includes("INITIAL_HR_ACCOUNTS"));
  assert.ok(seed.includes("INITIAL_ATTEMPTS"));
  assert.ok(seed.includes("EXAM_QUESTIONS"));
});

test("the context no longer carries a health simulator or mock operational state", async () => {
  const context = await readFile(new URL("../src/context/AppContext.tsx", import.meta.url), "utf8");

  // The simulator and the mock state accessors are gone entirely.
  for (const name of [
    "applyPresetToServices",
    "setHealthPreset",
    "updateOperationalErrorStatus",
    "updateDiagnosticStatus",
  ]) {
    assert.ok(!context.includes(name), `${name} must be removed from AppContext`);
  }

  // The old mock keys survive only as legacy keys deleted on load, never as
  // state, context members, or anything the UI can read.
  for (const name of [
    "healthPreset",
    "operationalErrors",
    "diagnosticEvents",
    "technicalLogs",
  ]) {
    const occurrences = context.split(name).length - 1;
    assert.equal(occurrences, 1, `${name} must appear only in the legacy-key cleanup`);
    assert.ok(
      context.includes(`'${name}',`),
      `${name} must be listed in the legacy-key cleanup array`,
    );
  }
  assert.ok(context.includes("delete (parsed as Record<string, unknown>)[legacyKey]"));
});

test("a failed request leaves the dashboard with no data to display", () => {
  let state = ops.technicalOpsReducer(ops.initialTechnicalOpsState, {
    type: "health/request",
    requestId: 1,
  });
  state = ops.technicalOpsReducer(state, {
    type: "health/failure",
    requestId: 1,
    error: "network",
  });
  state = ops.technicalOpsReducer(state, { type: "events/request", requestId: 1 });
  state = ops.technicalOpsReducer(state, {
    type: "events/failure",
    requestId: 1,
    query: state.events.query,
    error: "network",
  });

  assert.equal(state.health.data, null);
  assert.equal(state.events.page, null);
  assert.deepEqual(ops.buildServiceCards(state.health.data), []);
  assert.equal(ops.buildOverviewBanner(state.health.data).tone, "warning");
});

// ---------------------------------------------------------------------------
// 16. Technical Support authorization stays intact
// ---------------------------------------------------------------------------

test("technical requests carry the staff bearer token and clear it on 401", async () => {
  const dispatched = installWindow();
  auth.clearStaffSessionToken();
  signIn();

  const seen = [];
  globalThis.fetch = async (_path, init) => {
    seen.push(new Headers(init.headers).get("Authorization"));
    return new Response(null, { status: 401 });
  };

  await assert.rejects(
    technical.fetchTechnicalHealth(),
    (error) => error instanceof technical.TechnicalApiError && error.kind === "unauthorized",
  );

  assert.deepEqual(seen, ["Bearer opaque-token"]);
  assert.deepEqual(dispatched, ["staff-session-invalid"]);
});

test("a 403 is reported as forbidden, not retried or bypassed", async () => {
  installWindow();
  signIn();
  captureFetch(() => new Response(null, { status: 403 }));

  await assert.rejects(
    technical.fetchTechnicalHealth(),
    (error) => error instanceof technical.TechnicalApiError && error.kind === "forbidden" && error.status === 403,
  );
});

test("technical requests stay same-origin under /api/v1", async () => {
  installWindow();
  signIn();
  const calls = captureFetch(() => Response.json(healthPayload()));

  await technical.fetchTechnicalHealth();

  const requested = new URL(calls[0].url);
  assert.equal(requested.origin, ORIGIN);
  assert.equal(requested.pathname, "/api/v1/technical/health");
  assert.equal(calls[0].init.method, "GET");
});

test("the technical support route is still the only entry to the dashboard", async () => {
  const app = await readFile(new URL("../src/App.tsx", import.meta.url), "utf8");
  assert.ok(app.includes('route === "tech-ops" && <TechOpsView />'));

  const staffAuth = await readFile(new URL("../src/lib/staffAuth.ts", import.meta.url), "utf8");
  assert.ok(staffAuth.includes('if (role === "TechnicalSupport") return "tech-ops"'));
  assert.ok(staffAuth.includes("sessionToken"));
});
