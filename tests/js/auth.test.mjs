// Session and CSRF handling in the API client, against a stubbed fetch.
import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";

import {
  CSRF_HEADER, EXECUTIONS_URL, LOGIN_URL, LOGOUT_URL, PROPOSALS_URL, SESSION_URL,
  ApiError, executeApproval, forgetCredentials, getSession, hasCsrfToken, login, logout, requestProposal,
  setUnauthenticatedHandler,
} from "../../app/static/js/api.js";
import { EXECUTION_NOT_ATTEMPTED, describeError } from "../../app/static/js/format.js";

const realFetch = globalThis.fetch;
let calls = [];

function stubFetch(...responses) {
  calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init, body: init.body === undefined ? undefined : JSON.parse(init.body) });
    const next = responses.shift();
    if (next instanceof Error) throw next;
    return next;
  };
}

const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const SESSION = {
  user: { id: "8d1e2f3a-0000-4000-8000-000000000001", email: "alice@example.com", display_name: null },
  csrf_token: "csrf-token-from-server", expires_at: "2026-12-08T18:00:00+00:00", idle_expires_at: "2026-12-08T10:30:00+00:00",
};
const err = (status, code) => json(status, { error: { code, message: `server says ${code}` } });

beforeEach(() => { forgetCredentials(); setUnauthenticatedHandler(null); });
afterEach(() => { globalThis.fetch = realFetch; });

test("getSession: plain GET without body or CSRF header, then remembers the token in memory", async () => {
  stubFetch(json(200, SESSION));
  const session = await getSession();
  assert.equal(calls[0].url, SESSION_URL);
  assert.equal(calls[0].init.method, "GET");
  assert.equal(calls[0].body, undefined);
  assert.equal(calls[0].init.headers[CSRF_HEADER], undefined);
  assert.equal(calls[0].init.credentials, "same-origin");
  assert.deepEqual(session.user, { id: SESSION.user.id, email: "alice@example.com", displayName: null });
  assert.equal(hasCsrfToken(), true);
});

test("every POST after sign-in carries the CSRF token; the approval token stays the whole body", async () => {
  stubFetch(json(200, SESSION), json(200, { approval_id: "x", columns: [], rows: [], row_count: 0, row_limit: 10 }));
  await getSession();
  await executeApproval("v2.token");
  assert.equal(calls[1].url, EXECUTIONS_URL);
  assert.equal(calls[1].init.headers[CSRF_HEADER], "csrf-token-from-server");
  assert.deepEqual(calls[1].body, { approval_token: "v2.token" });
});

test("login posts email and password once and keeps only the CSRF token", async () => {
  stubFetch(json(200, SESSION));
  await login("alice@example.com", "correct horse battery staple");
  assert.equal(calls[0].url, LOGIN_URL);
  assert.deepEqual(calls[0].body, { email: "alice@example.com", password: "correct horse battery staple" });
  assert.equal(calls[0].init.headers[CSRF_HEADER], undefined);
  assert.equal(hasCsrfToken(), true);
});

test("a failed login is an error, not a sign-out", async () => {
  let redirected = 0;
  setUnauthenticatedHandler(() => { redirected += 1; });
  stubFetch(err(401, "invalid_credentials"));
  await assert.rejects(login("alice@example.com", "wrong"), (e) => e instanceof ApiError && e.code === "invalid_credentials");
  assert.equal(redirected, 0);
  assert.equal(hasCsrfToken(), false);
});

for (const code of ["not_authenticated", "session_expired"]) {
  test(`${code}: forgets the CSRF token and calls the sign-out handler once`, async () => {
    const seen = [];
    setUnauthenticatedHandler((error) => seen.push(error.code));
    stubFetch(json(200, SESSION), err(401, code), err(401, "not_authenticated"));
    await getSession();
    await assert.rejects(requestProposal("Top customers?", 10), (e) => e.code === code);
    assert.deepEqual(seen, [code]);
    assert.equal(hasCsrfToken(), false);
    await assert.rejects(requestProposal("again", 10));
    assert.equal(calls[2].init.headers[CSRF_HEADER], undefined); // nothing stale is sent
  });
}

test("csrf_failed: refreshes the token from /auth/session but never resends the execution", async () => {
  stubFetch(json(200, SESSION), err(403, "csrf_failed"), json(200, { ...SESSION, csrf_token: "fresh-token" }));
  await getSession();
  await assert.rejects(executeApproval("v2.token"), (e) => e.code === "csrf_failed");
  assert.deepEqual(calls.map((c) => c.url), [SESSION_URL, EXECUTIONS_URL, SESSION_URL]);
  assert.equal(calls.filter((c) => c.url === EXECUTIONS_URL).length, 1);
  assert.equal(EXECUTION_NOT_ATTEMPTED.has("csrf_failed"), true); // the UI may offer a retry
});

test("logout posts with the CSRF token and no body, and forgets it even on failure", async () => {
  stubFetch(json(200, SESSION), new Response(null, { status: 204 }));
  await getSession();
  await logout();
  assert.equal(calls[1].url, LOGOUT_URL);
  assert.equal(calls[1].init.method, "POST");
  assert.equal(calls[1].body, undefined);
  assert.equal(calls[1].init.headers[CSRF_HEADER], "csrf-token-from-server");
  assert.equal(hasCsrfToken(), false);

  stubFetch(json(200, SESSION), new TypeError("offline"));
  await getSession();
  await assert.rejects(logout(), (e) => e.code === "network_error");
  assert.equal(hasCsrfToken(), false);
});

test("a malformed session response is refused and no token is kept", async () => {
  stubFetch(json(200, { ...SESSION, csrf_token: "" }));
  await assert.rejects(getSession(), (e) => e.code === "bad_response");
  assert.equal(hasCsrfToken(), false);
});

test("sign-in and request errors have titles and never auto-retry sign-in", () => {
  for (const code of ["not_authenticated", "session_expired", "invalid_credentials", "too_many_attempts",
    "origin_not_allowed", "auth_not_configured"]) {
    const info = describeError({ code, message: "m", status: 401 });
    assert.notEqual(info.title, "Something went wrong", code);
    assert.equal(info.action, null, code);
  }
  assert.equal(describeError({ code: "csrf_failed", message: "m" }).action, "retry");
  for (const code of ["not_authenticated", "session_expired", "invalid_approval", "approval_already_used"]) {
    assert.equal(EXECUTION_NOT_ATTEMPTED.has(code), false, code);
  }
});

test("proposal requests still send only the question and limit; claiming needs the CSRF token, polling does not", async () => {
  stubFetch(json(200, SESSION), json(202, { task_id: "t" }), json(200, { task_id: "t", status: "completed" }),
    json(200, { status: "clarification_required", explanation: "e", clarification_question: "q" }));
  await getSession();
  await requestProposal("Top customers?", 25);
  assert.equal(calls[1].url, PROPOSALS_URL);
  assert.deepEqual(calls[1].body, { question: "Top customers?", limit: 25 });
  assert.deepEqual(calls.slice(1).map((c) => [c.init.method, c.init.headers[CSRF_HEADER]]),
    [["POST", "csrf-token-from-server"], ["GET", undefined], ["POST", "csrf-token-from-server"]]);
});
