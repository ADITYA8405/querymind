// The API client against a stubbed fetch: exact requests and error handling.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { ApiError, EXECUTIONS_URL, PROPOSALS_URL, executeApproval, requestProposal } from "../../app/static/js/api.js";

const realFetch = globalThis.fetch;
let calls = [];

function stubFetch(...responses) {
  calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init, body: JSON.parse(init.body) });
    const next = responses.shift();
    if (next instanceof Error) throw next;
    return next;
  };
}

const json = (status, body, headers = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });

afterEach(() => { globalThis.fetch = realFetch; });

const READY = {
  status: "ready", approval_id: "5f0c4a52-3f5e-4c39-9d0e-8a3c3c1d2e4f", approval_token: "v1.token", sql: "SELECT 1",
  explanation: "<b>not html</b>", tables: ["customers"], row_limit: 10, limit_adjusted: true, expires_at: "2026-12-07T10:10:00+00:00",
};

test("proposal: posts question and limit only, returns the ready proposal", async () => {
  stubFetch(json(200, READY, { Date: "Mon, 07 Dec 2026 10:00:00 GMT" }));
  const proposal = await requestProposal("Top customers?", 25);
  assert.equal(calls[0].url, PROPOSALS_URL);
  assert.equal(calls[0].init.method, "POST");
  assert.deepEqual(calls[0].body, { question: "Top customers?", limit: 25 });
  assert.equal(proposal.status, "ready");
  assert.equal(proposal.approvalToken, "v1.token");
  assert.equal(proposal.explanation, "<b>not html</b>");
  assert.equal(proposal.limitAdjusted, true);
  assert.equal(proposal.serverDate, "Mon, 07 Dec 2026 10:00:00 GMT");
});

test("proposal: clarification", async () => {
  stubFetch(json(200, { status: "clarification_required", explanation: "e", clarification_question: "Which year?" }));
  assert.deepEqual(await requestProposal("Sales?", 10),
    { status: "clarification_required", explanation: "e", clarificationQuestion: "Which year?" });
});

test("execution: the request body is the approval token and nothing else", async () => {
  stubFetch(json(200, { approval_id: READY.approval_id, columns: ["total"], rows: [["1234.50"]], row_count: 1, row_limit: 10 }));
  const result = await executeApproval("v1.token");
  assert.equal(calls[0].url, EXECUTIONS_URL);
  assert.deepEqual(calls[0].body, { approval_token: "v1.token" });
  assert.equal(calls[0].init.body, '{"approval_token":"v1.token"}');
  assert.deepEqual(result.rows, [["1234.50"]]); // decimal string untouched
});

test("server errors become ApiError with the server's code and message", async () => {
  stubFetch(json(410, { error: { code: "approval_expired", message: "The approval has expired. Create a new proposal." } }));
  await assert.rejects(executeApproval("v1.token"), (error) =>
    error instanceof ApiError && error.status === 410 && error.code === "approval_expired"
    && error.message === "The approval has expired. Create a new proposal.");
});

test("network failures, non-JSON errors and malformed bodies are handled", async () => {
  stubFetch(new TypeError("fetch failed"));
  await assert.rejects(executeApproval("t"), (e) => e.code === "network_error" && e.status === 0);

  stubFetch(new Response("Internal Server Error", { status: 500 }));
  await assert.rejects(executeApproval("t"), (e) => e.code === "http_error" && e.status === 500);

  stubFetch(json(200, { status: "ready", sql: 1 }));
  await assert.rejects(requestProposal("q?", 10), (e) => e.code === "bad_response");

  stubFetch(json(200, { columns: "x" }));
  await assert.rejects(executeApproval("t"), (e) => e.code === "bad_response");
});

test("an aborted proposal request is rethrown as AbortError", async () => {
  stubFetch(new DOMException("aborted", "AbortError"));
  await assert.rejects(requestProposal("q?", 10), (e) => e.name === "AbortError");
});
