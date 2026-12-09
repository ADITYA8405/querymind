import assert from "node:assert/strict";
import { test } from "node:test";

import { SessionHistory } from "../../app/static/js/history.js";

test("newest first, capped, updated in place", () => {
  const history = new SessionHistory(2);
  const first = history.add({ question: "one", outcome: "proposed", sql: "SELECT 1" });
  history.add({ question: "two", outcome: "clarification" });
  history.add({ question: "three", outcome: "error", detail: "Language model busy" });
  assert.deepEqual(history.list().map((e) => e.question), ["three", "two"]);
  history.update(first, { outcome: "succeeded" }); // evicted: ignored
  const [three] = history.list();
  history.update(three.id, { outcome: "failed", detail: "Query timed out" });
  assert.equal(history.list()[0].outcome, "failed");
  assert.throws(() => history.update(three.id, { outcome: "bogus" }));
  history.clear();
  assert.deepEqual(history.list(), []);
});

test("entries keep only known fields, so a token can never be stored", () => {
  const history = new SessionHistory();
  history.add({ question: "q", outcome: "proposed", sql: "SELECT 1", approvalToken: "v1.secret", token: "v1.secret" });
  const [entry] = history.list();
  assert.deepEqual(Object.keys(entry).sort(), ["at", "detail", "id", "outcome", "question", "sql"]);
  assert.ok(!JSON.stringify(entry).includes("v1.secret"));
});
