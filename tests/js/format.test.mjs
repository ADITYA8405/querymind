// Run with: node --test tests/js   (no npm packages needed)
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  EXPIRY_MARGIN_MS, approvalRemainingMs, clockOffsetMs, describeError, formatCell, formatRemaining, groupDigits, inferColumnKinds, isDecimalString,
} from "../../app/static/js/format.js";

test("decimal strings are regrouped as text, never through floating point", () => {
  assert.equal(groupDigits("1234567.891"), "1,234,567.891");
  assert.equal(groupDigits("-1234.50"), "-1,234.50");
  assert.equal(groupDigits("999.99"), "999.99");
  assert.equal(groupDigits("0.10"), "0.10"); // trailing zero kept
  // Beyond float precision: every digit survives.
  assert.equal(groupDigits("12345678901234567890.123456789012345678"), "12,345,678,901,234,567,890.123456789012345678");
  assert.equal(groupDigits("0.1000000000000000055511151231257827"), "0.1000000000000000055511151231257827");
  assert.equal(groupDigits("abc"), "abc");
});

test("isDecimalString", () => {
  for (const ok of ["0", "12", "-3.50", "0.000001"]) assert.ok(isDecimalString(ok), ok);
  for (const bad of ["", "1e5", "NaN", "1,000", " 1", "1.", ".5", 12, null]) assert.ok(!isDecimalString(bad), String(bad));
});

test("column kinds", () => {
  const columns = ["id", "name", "price", "zip", "ordered_at", "day", "paid", "note", "mixed_dates"];
  const rows = [
    [1, "Lamp", "19.99", "02139", "2026-01-02T03:04:05+00:00", "2026-01-02", true, null, "2026-01-02"],
    [2, "Desk", "250", "10001", "2026-01-03T10:00:00+00:00", "2026-01-03", false, null, "2026-01-03T10:00:00"],
    [3, null, null, null, null, null, null, null, null],
  ];
  assert.deepEqual(inferColumnKinds(columns, rows),
    ["number", "text", "decimal", "text", "datetime", "date", "boolean", "empty", "datetime"]);
  assert.deepEqual(inferColumnKinds(["a"], []), ["empty"]);
  assert.deepEqual(inferColumnKinds(["a"], [["1.5"], ["n/a"]]), ["text"]);
});

test("cells are plain text with exact values", () => {
  assert.deepEqual(formatCell("1234.50", "decimal"), { text: "1,234.50", className: "qm-num", title: "1234.50" });
  assert.deepEqual(formatCell("1234.50", "text"), { text: "1234.50", className: "", title: "" });
  assert.deepEqual(formatCell(null, "decimal"), { text: "NULL", className: "qm-null", title: "" });
  assert.equal(formatCell(42, "number").text, "42");
  assert.equal(formatCell(false, "boolean").text, "false");
  assert.equal(formatCell({ a: 1 }, "json").text, '{"a":1}');
  assert.equal(formatCell("2026-01-02T03:04:05+00:00", "datetime").text, "2026-01-02 03:04:05+00:00");
  const html = "<img src=x onerror=alert(1)>";
  assert.equal(formatCell(html, "text").text, html); // returned as text; the page inserts it with textContent
});

test("countdown and clock offset", () => {
  assert.equal(formatRemaining(600_000), "10:00");
  assert.equal(formatRemaining(61_001), "1:02");
  assert.equal(formatRemaining(1), "0:01");
  assert.equal(formatRemaining(0), null);
  assert.equal(formatRemaining(-5), null);
  assert.equal(formatRemaining(NaN), null);
  // Date has 1 s resolution: the end of that second is used, so the countdown errs short.
  assert.equal(clockOffsetMs("Mon, 07 Dec 2026 10:00:05 GMT", Date.parse("2026-12-07T10:00:00Z")), 6000);
  assert.equal(clockOffsetMs("Mon, 07 Dec 2026 10:00:00 GMT", Date.parse("2026-12-07T10:00:00.999Z")), 1);
  assert.equal(clockOffsetMs(null, 123), 0);
  // A 60 s approval is offered for 57 s by a client whose clock matches the server's.
  const issued = Date.parse("2026-12-07T10:00:00Z");
  assert.equal(EXPIRY_MARGIN_MS, 3000);
  assert.equal(approvalRemainingMs(issued + 60_000, issued, 0), 57_000);
  // Client clock 30 s slow: the offset corrects it.
  assert.equal(approvalRemainingMs(issued + 60_000, issued - 30_000, 30_000), 57_000);
  assert.ok(approvalRemainingMs(issued + 60_000, issued + 57_000, 0) <= 0);
  assert.equal(clockOffsetMs("garbage", 123), 0);
});

test("errors get a title and a next step; server text is passed through as given", () => {
  assert.deepEqual(
    describeError({ status: 410, code: "approval_expired", message: "The approval has expired. Create a new proposal." }),
    { code: "approval_expired", title: "Approval expired", message: "The approval has expired. Create a new proposal.", fields: [], action: "new_proposal" },
  );
  assert.equal(describeError({ status: 409, code: "approval_already_used", message: "m" }).action, "new_proposal");
  assert.equal(describeError({ status: 403, code: "invalid_approval", message: "m" }).action, "new_proposal");
  assert.equal(describeError({ status: 503, code: "model_rate_limited", message: "m" }).action, "retry");
  assert.equal(describeError({ status: 503, code: "approval_not_configured", message: "m" }).action, null);
  const validator = describeError({ status: 422, code: "unknown_table", message: "Table x is not allowed." });
  assert.equal(validator.title, "Generated query rejected by safety checks");
  assert.equal(validator.action, "rephrase");
  const fields = describeError({ status: 422, code: "invalid_request", message: "The request is not valid.",
    fields: [{ loc: ["body", "question"], msg: "String should have at least 3 characters" }] });
  assert.deepEqual(fields.fields, ["question: String should have at least 3 characters"]);
  assert.equal(describeError(undefined).title, "Something went wrong");
});
