import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { test } from "node:test";

const require = createRequire(import.meta.url);
const typescript = require("../node_modules/typescript");
const source = await readFile(new URL("../src/lib/staffAuth.ts", import.meta.url), "utf8");
const compiled = typescript.transpileModule(source, {
  compilerOptions: {
    module: typescript.ModuleKind.ESNext,
    target: typescript.ScriptTarget.ES2022,
  },
}).outputText;
const authModuleUrl = `data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`;
const auth = await import(authModuleUrl);
const validPayload = (role = "HR") => ({
  session: {
    session_token: "opaque-token",
    token_type: "bearer",
    expires_in_seconds: 900,
    issued_at: "2026-12-07T10:00:00Z",
  },
  user: {
    id: 41,
    username: "same.username",
    first_name: "Sara",
    last_name: "Ahmadi",
    display_name: null,
    position: "Recruiter",
    role,
    profile_image_reference: null,
  },
});

test("login posts only the entered username and password", async () => {
  auth.clearStaffSessionToken();
  let captured;
  globalThis.fetch = async (path, init) => {
    captured = { path, init, body: JSON.parse(init.body) };
    return Response.json(validPayload("HRAdmin"));
  };

  const response = await auth.authenticateStaff("same.username", "entered-password");

  assert.equal(captured.path, "/api/v1/auth/staff-login");
  assert.equal(captured.init.method, "POST");
  assert.deepEqual(captured.body, {
    username: "same.username",
    password: "entered-password",
  });
  assert.equal(response.user.role, "HRAdmin");
});

test("backend roles map to the existing front-end routes", () => {
  assert.equal(auth.getStaffLandingRoute("HR"), "hr-exam");
  assert.equal(auth.getStaffLandingRoute("HRAdmin"), "portal-home");
  assert.equal(auth.getStaffLandingRoute("HRManagement"), "portal-home");
  assert.equal(auth.getStaffLandingRoute("TechnicalSupport"), "tech-ops");
  assert.equal(auth.mapBackendStaffRole("TechnicalSupport"), "TechnicalOps");
});

test("unsupported role in a successful response is rejected", async () => {
  auth.clearStaffSessionToken();
  globalThis.fetch = async () => Response.json(validPayload("candidate"));

  await assert.rejects(
    auth.authenticateStaff("same.username", "entered-password"),
    (error) => error instanceof auth.StaffLoginError && error.kind === "unsupported-role",
  );
});

test("invalid credentials and network errors are classified without backend detail", async () => {
  globalThis.fetch = async () => new Response(null, { status: 401 });
  await assert.rejects(
    auth.authenticateStaff("same.username", "wrong"),
    (error) => error instanceof auth.StaffLoginError && error.kind === "credentials",
  );

  globalThis.fetch = async () => {
    throw new TypeError("private transport details");
  };
  await assert.rejects(
    auth.authenticateStaff("same.username", "password"),
    (error) => error instanceof auth.StaffLoginError && error.kind === "network",
  );
});

test("protected requests attach the in-memory bearer token and clear it after 401", async () => {
  auth.clearStaffSessionToken();
  globalThis.fetch = async () => Response.json(validPayload("TechnicalSupport"));
  await auth.authenticateStaff("same.username", "entered-password");

  const dispatchedEvents = [];
  globalThis.window = {
    location: { origin: "http://localhost:3000" },
    dispatchEvent: (event) => dispatchedEvents.push(event.type),
  };
  const headersSeen = [];
  globalThis.fetch = async (_path, init) => {
    headersSeen.push(new Headers(init.headers).get("Authorization"));
    return new Response(null, { status: 401 });
  };

  await auth.authenticatedApiRequest("/api/v1/technical/health");
  await auth.authenticatedApiRequest("/api/v1/technical/health");

  assert.deepEqual(headersSeen, ["Bearer opaque-token", null]);
  assert.deepEqual(dispatchedEvents, ["staff-session-invalid"]);
  await assert.rejects(
    auth.authenticatedApiRequest("https://example.invalid/api/v1/private"),
    TypeError,
  );
});
