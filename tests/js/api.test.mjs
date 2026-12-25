// The API client against a stubbed fetch: exact requests and error handling.
import assert from "node:assert/strict";
import { afterEach, beforeEach, mock, test } from "node:test";

import {
  ApiError, EXECUTIONS_URL, MAX_WAIT_MS, PROPOSALS_URL, executeApproval, requestProposal,
} from "../../app/static/js/api.js";

const realFetch = globalThis.fetch;
let calls = [];

function stubFetch(...responses) {
  calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init, body: init.body === undefined ? undefined : JSON.parse(init.body) });
    const next = responses.length > 1 || !responses[0]?.repeat ? responses.shift() : responses[0].repeat();
    if (next instanceof Error) throw next;
    return next;
  };
}

const json = (status, body, headers = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });

// Polling pauses run on a fake clock, so no test waits for real.
beforeEach(() => { mock.timers.enable({ apis: ["setTimeout", "Date"] }); });
afterEach(() => { mock.timers.reset(); globalThis.fetch = realFetch; });

/** Let `promise` run to its end, moving the fake clock on whenever it pauses. */
async function finish(promise) {
  let settled = false;
  promise.catch(() => {}).finally(() => { settled = true; });
  while (!settled) {
    await new Promise((resolve) => { setImmediate(resolve); });
    mock.timers.tick(500);
  }
  return promise;
}

const TASK_ID = "0b8f3c1e-7f55-4a40-9a55-0c8f4c0f9d11";
const TASK_URL = `${PROPOSALS_URL}/${TASK_ID}`;
const accepted = () => json(202, { task_id: TASK_ID });
const status = (value) => json(200, { task_id: TASK_ID, status: value });
const requests = () => calls.map((call) => `${call.init.method} ${call.url}`);

const READY = {
  status: "ready", approval_id: "5f0c4a52-3f5e-4c39-9d0e-8a3c3c1d2e4f", approval_token: "v1.token", sql: "SELECT 1",
  explanation: "<b>not html</b>", tables: ["customers"], row_limit: 10, limit_adjusted: true, expires_at: "2026-12-07T10:10:00+00:00",
};

test("proposal: posts question and limit only, returns the ready proposal", async () => {
  stubFetch(accepted(), status("completed"), json(200, READY, { Date: "Mon, 07 Dec 2026 10:00:00 GMT" }));
  const proposal = await finish(requestProposal("Top customers?", 25));
  assert.deepEqual(requests(), [`POST ${PROPOSALS_URL}`, `GET ${TASK_URL}`, `POST ${TASK_URL}/claim`]);
  assert.equal(calls[2].body, undefined);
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
  stubFetch(accepted(), status("completed"),
    json(200, { status: "clarification_required", explanation: "e", clarification_question: "Which year?" }));
  assert.deepEqual(await finish(requestProposal("Sales?", 10)),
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

  for (const responses of [[json(202, {})], [accepted(), status("unknown")],
    [accepted(), status("completed"), json(200, { status: "ready", sql: 1 })]]) {
    stubFetch(...responses);
    await assert.rejects(finish(requestProposal("q?", 10)), (e) => e.code === "bad_response");
  }

  stubFetch(json(200, { columns: "x" }));
  await assert.rejects(executeApproval("t"), (e) => e.code === "bad_response");
});

test("an aborted proposal request is rethrown as AbortError", async () => {
  stubFetch(new DOMException("aborted", "AbortError"));
  await assert.rejects(requestProposal("q?", 10), (e) => e.name === "AbortError");
});

test("polls until the job is finished and reports each status", async () => {
  stubFetch(accepted(), status("pending"), status("processing"), status("processing"), status("completed"), json(200, READY));
  const seen = [];
  await finish(requestProposal("q?", 10, { onStatus: (value) => seen.push(value) }));
  assert.deepEqual(seen, ["pending", "processing", "processing"]);
  assert.equal(calls.filter((call) => call.init.method === "GET").length, 4);
});

test("a failed job is claimed for its reason, which becomes an ApiError", async () => {
  stubFetch(accepted(), status("failed"), json(503, { error: { code: "model_unavailable", message: "Down." } }));
  await assert.rejects(finish(requestProposal("q?", 10)),
    (e) => e instanceof ApiError && e.code === "model_unavailable" && e.message === "Down.");
  assert.equal(calls.length, 3); // nothing is retried or cancelled
});

test("a lost poll or two does not lose the job, three in a row do", async () => {
  const lost = () => new TypeError("offline");
  const down = () => json(503, { error: { code: "proposal_queue_unavailable", message: "m" } });
  stubFetch(accepted(), lost(), down(), status("processing"), lost(), lost(), status("completed"), json(200, READY));
  assert.equal((await finish(requestProposal("q?", 10))).status, "ready");

  stubFetch(accepted(), lost(), lost(), lost());
  await assert.rejects(finish(requestProposal("q?", 10)), (e) => e.code === "network_error");
});

const SUBMIT = `POST ${PROPOSALS_URL}`;
const CLAIM = `POST ${TASK_URL}/claim`;
const storeDown = () => json(503, { error: { code: "approval_store_unavailable", message: "m" } });

test("a claim whose response is lost is repeated, without asking the question again", async () => {
  stubFetch(accepted(), status("completed"), new TypeError("offline"), storeDown(), json(200, READY));
  assert.equal((await finish(requestProposal("claim lost?", 10))).approvalToken, READY.approval_token);
  assert.deepEqual(requests(), [SUBMIT, `GET ${TASK_URL}`, CLAIM, CLAIM, CLAIM]);
});

test("asking again after a claim failed for good collects the same job", async () => {
  stubFetch(accepted(), status("completed"), storeDown(), storeDown(), storeDown());
  await assert.rejects(finish(requestProposal("q?", 10)), (e) => e.code === "approval_store_unavailable");

  stubFetch(status("completed"), json(200, READY));
  assert.equal((await finish(requestProposal("q?", 10))).status, "ready");
  assert.deepEqual(requests(), [`GET ${TASK_URL}`, CLAIM]); // no new question for the model

  stubFetch(accepted(), status("completed"), json(200, READY)); // collected: from now on a new job again
  await finish(requestProposal("q?", 10));
  assert.equal(requests()[0], SUBMIT);
});

test("an uncollected job is only used for the same question and limit, and only while it exists", async () => {
  const lost = () => new TypeError("offline");
  for (const [question, limit] of [["other?", 10], ["q?", 20]]) {
    stubFetch(accepted(), lost(), lost(), lost());
    await assert.rejects(finish(requestProposal("q?", 10)), (e) => e.code === "network_error");
    stubFetch(accepted(), status("completed"), json(200, READY));
    await finish(requestProposal(question, limit));
    assert.equal(requests()[0], SUBMIT);
  }

  stubFetch(accepted(), lost(), lost(), lost());
  await assert.rejects(finish(requestProposal("q?", 10)), (e) => e.code === "network_error");
  stubFetch(json(404, { error: { code: "proposal_not_found", message: "m" } }), accepted(), status("completed"), json(200, READY));
  assert.equal((await finish(requestProposal("q?", 10))).status, "ready");
  assert.deepEqual(requests(), [`GET ${TASK_URL}`, SUBMIT, `GET ${TASK_URL}`, CLAIM]);
});

test("a session that ends while waiting stops the polling at once", async () => {
  stubFetch(accepted(), json(401, { error: { code: "session_expired", message: "m" } }));
  await assert.rejects(finish(requestProposal("q?", 10)), (e) => e.code === "session_expired");
  assert.equal(calls.length, 2);
});

test("cancelling while waiting stops the polling and tells the server", async () => {
  const controller = new AbortController();
  stubFetch(accepted(), status("processing"), new Response(null, { status: 204 }));
  await assert.rejects(finish(requestProposal("q?", 10, { signal: controller.signal, onStatus: () => controller.abort() })),
    (e) => e.name === "AbortError");
  assert.deepEqual(requests(), [`POST ${PROPOSALS_URL}`, `GET ${TASK_URL}`, `DELETE ${TASK_URL}`]);
});

test("cancelling before the job id is known still cancels the job, and the next question waits for that", async () => {
  const controller = new AbortController();
  const log = [];
  let answerSubmit;
  let answerCancel;
  globalThis.fetch = (url, init) => {
    log.push(`${init.method} ${url}`);
    if (log.length === 1) return new Promise((resolve) => { answerSubmit = () => resolve(accepted()); });
    if (init.method === "DELETE") return new Promise((resolve) => { answerCancel = () => resolve(new Response(null, { status: 204 })); });
    return Promise.resolve(init.method === "GET" ? status("completed") : url === PROPOSALS_URL ? accepted() : json(200, READY));
  };
  const settle = () => new Promise((resolve) => { setImmediate(resolve); });

  const first = requestProposal("q?", 10, { signal: controller.signal });
  await settle();
  controller.abort();
  await assert.rejects(first, (e) => e.name === "AbortError"); // at once: the server has not answered yet

  const second = requestProposal("q?", 10);
  await settle();
  assert.deepEqual(log, [SUBMIT]);
  answerSubmit();
  await settle();
  assert.deepEqual(log, [SUBMIT, `DELETE ${TASK_URL}`]);
  answerCancel();
  await settle();
  assert.deepEqual(log, [SUBMIT, `DELETE ${TASK_URL}`, SUBMIT]);
  assert.equal((await finish(second)).status, "ready");
});

/** A 200 whose connection breaks after the headers: reading its body calls `onRead`, then fails with its result. */
const brokenBody = (onRead) => new Response(
  new ReadableStream({ pull(stream) { stream.error(onRead()); } }, { highWaterMark: 0 }), // 0: not before it is read
  { status: 200 },
);

test("cancelling while a poll's answer is arriving still cancels the job", async () => {
  const controller = new AbortController();
  const cancelDuringBody = () => { controller.abort(); return controller.signal.reason; };
  stubFetch(accepted(), brokenBody(cancelDuringBody), new Response(null, { status: 204 }));
  await assert.rejects(finish(requestProposal("q?", 10, { signal: controller.signal })), (e) => e.name === "AbortError");
  assert.deepEqual(requests(), [SUBMIT, `GET ${TASK_URL}`, `DELETE ${TASK_URL}`]);
});

test("a claim whose connection breaks in the middle of the answer is repeated", async () => {
  stubFetch(accepted(), status("completed"), brokenBody(() => new TypeError("network error")), json(200, READY));
  assert.equal((await finish(requestProposal("half an answer?", 10))).approvalToken, READY.approval_token);
  assert.deepEqual(requests(), [SUBMIT, `GET ${TASK_URL}`, CLAIM, CLAIM]);
});

test("a cancellation the server never answers does not block the next question", async () => {
  const controller = new AbortController();
  globalThis.fetch = (url, init) => {
    if (init.method === "DELETE") return new Promise(() => {});
    return Promise.resolve(init.method === "GET" ? status("completed") : url === PROPOSALS_URL ? accepted() : json(200, READY));
  };
  const cancelled = requestProposal("q?", 10, { signal: controller.signal });
  await new Promise((resolve) => { setImmediate(resolve); });
  controller.abort();
  await assert.rejects(cancelled, (e) => e.name === "AbortError");
  assert.equal((await finish(requestProposal("q?", 10))).status, "ready");
});

test("too many questions at once is reported and nothing is retried", async () => {
  stubFetch(json(429, { error: { code: "too_many_questions", message: "Wait." } }));
  await assert.rejects(finish(requestProposal("q?", 10)), (e) => e.status === 429 && e.message === "Wait.");
  assert.equal(calls.length, 1);
});

test("a job that never finishes ends in a timeout, without hammering the server", async () => {
  stubFetch(accepted(), { repeat: () => status("processing") });
  const started = Date.now();
  await assert.rejects(finish(requestProposal("q?", 10)), (e) => e.code === "generation_timeout");
  assert.ok(Date.now() - started >= MAX_WAIT_MS);
  assert.equal(requests().at(-1), `DELETE ${TASK_URL}`);
  assert.ok(calls.length <= 60, `${calls.length} requests`);
});
