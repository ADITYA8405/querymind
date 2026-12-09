import assert from "node:assert/strict";
import { test } from "node:test";

import {
  compareDecimalStrings, csvField, csvFileName, nextSortDirection, numberToDecimalString, sortKind, sortRows, toCsv,
} from "../../app/static/js/results.js";

const column = (rows, i = 0) => rows.map((row) => row[i]);
const sorted = (values, direction = "ascending", kind = "text") => column(sortRows(values.map((v) => [v]), 0, direction, kind));

test("decimal strings compare exactly, beyond floating-point precision", () => {
  assert.equal(compareDecimalStrings("10", "9"), 1);
  assert.equal(compareDecimalStrings("0.10", "0.1"), 0);
  assert.equal(compareDecimalStrings("-0.00", "0"), 0);
  assert.equal(compareDecimalStrings("-2", "-10"), 1);
  assert.equal(compareDecimalStrings("-0.5", "0.1"), -1);
  assert.equal(compareDecimalStrings("007.5", "7.50"), 0);
  // Equal as floats, different as decimals.
  assert.equal(Number("9007199254740993") === Number("9007199254740992"), true);
  assert.equal(compareDecimalStrings("9007199254740993", "9007199254740992"), 1);
  assert.equal(compareDecimalStrings("0.30000000000000000001", "0.3"), 1);
  assert.equal(compareDecimalStrings("12345678901234567890.01", "12345678901234567890.001"), 1);
});

test("numbers become plain decimal strings for comparison", () => {
  assert.equal(numberToDecimalString(42), "42");
  assert.equal(numberToDecimalString(-0.25), "-0.25");
  assert.equal(numberToDecimalString(1e21), "1000000000000000000000");
  assert.equal(numberToDecimalString(1e-7), "0.0000001");
  assert.equal(numberToDecimalString(-1.5e-9), "-0.0000000015");
  assert.equal(compareDecimalStrings(numberToDecimalString(1e-7), numberToDecimalString(2e-8)), 1);
  assert.equal(numberToDecimalString(Number.NaN), null);
});

test("sorting integers and decimals is numeric and exact, including whole numbers sent as strings", () => {
  assert.deepEqual(sorted(["10.50", "9.99", "100.00", "-5.25", "10.5"], "ascending", "decimal"), ["-5.25", "9.99", "10.50", "10.5", "100.00"]);
  assert.deepEqual(sorted([10, 9, 100, -3], "descending", "number"), [100, 10, 9, -3]);
  // SUM of integers arrives as "120": numeric order, not "100" < "20".
  assert.deepEqual(sorted(["20", "100", "3"], "ascending", "text"), ["3", "20", "100"]);
  assert.deepEqual(sorted(["9007199254740993", "9007199254740992", "9007199254740994"], "ascending", "text"),
    ["9007199254740992", "9007199254740993", "9007199254740994"]);
  // Numbers and decimal strings mixed in one column still compare exactly.
  assert.deepEqual(sorted([2, "1.5", 1, "2.25"], "ascending", "text"), [1, "1.5", 2, "2.25"]);
});

test("NULL values go last in both directions; equal values keep their order", () => {
  assert.deepEqual(sorted(["2", null, "1", undefined, "3"], "ascending"), ["1", "2", "3", null, undefined]);
  assert.deepEqual(sorted(["2", null, "1", "3"], "descending"), ["3", "2", "1", null]);
  const rows = [["a", 1], ["b", 2], ["c", 1], ["d", null], ["e", 1]];
  assert.deepEqual(column(sortRows(rows, 1, "ascending", "number")), ["a", "c", "e", "b", "d"]);
  assert.deepEqual(column(sortRows(rows, 1, "descending", "number")), ["b", "a", "c", "e", "d"]);
});

test("text, dates, date-times and booleans; 'none' restores the server's order", () => {
  assert.deepEqual(sorted(["banana", "Apple", "cherry", "item 10", "item 9"]), ["Apple", "banana", "cherry", "item 9", "item 10"]);
  assert.deepEqual(sorted(["2026-02-01", "2025-12-31", "2026-01-15"], "ascending", "date"), ["2025-12-31", "2026-01-15", "2026-02-01"]);
  assert.deepEqual(sorted(["2026-01-01T10:00:00+02:00", "2026-01-01T09:00:00+00:00"], "ascending", "datetime"),
    ["2026-01-01T10:00:00+02:00", "2026-01-01T09:00:00+00:00"]); // 08:00Z before 09:00Z
  assert.deepEqual(sorted([true, false, true], "ascending", "boolean"), [false, true, true]);
  const rows = [["b"], ["a"], ["c"]];
  assert.deepEqual(column(sortRows(rows, 0, "none")), ["b", "a", "c"]);
  assert.deepEqual(column(sortRows(rows, -1, "none")), ["b", "a", "c"]);
});

test("sorting returns a new array and never modifies the rows", () => {
  const rows = Object.freeze([Object.freeze(["b", "2.0"]), Object.freeze(["a", "10"])]);
  const result = sortRows(rows, 1, "ascending", "decimal");
  assert.notEqual(result, rows);
  assert.equal(result[0], rows[0]); // the same row arrays, reordered
  assert.deepEqual(column(rows), ["b", "a"]);
});

test("sort kinds and direction cycle", () => {
  assert.equal(sortKind([["1"], ["02139"], [null]], 0, "text"), "numeric");
  assert.equal(sortKind([["1"], ["n/a"]], 0, "text"), "text");
  assert.equal(sortKind([[null]], 0, "empty"), "text");
  assert.deepEqual(["none", "ascending", "descending", "bogus"].map(nextSortDirection), ["ascending", "descending", "none", "ascending"]);
});

test("CSV fields are quoted and escaped per RFC 4180", () => {
  assert.equal(csvField("plain"), "plain");
  assert.equal(csvField('say "hi"'), '"say ""hi"""');
  assert.equal(csvField("a,b"), '"a,b"');
  assert.equal(csvField("line1\nline2"), '"line1\nline2"');
  assert.equal(csvField("cr\rhere"), '"cr\rhere"');
  assert.equal(csvField(" padded "), '" padded "');
  assert.equal(csvField(null), "");
  assert.equal(csvField(undefined), "");
  assert.equal(csvField(true), "true");
  assert.equal(csvField({ a: [1, "x,y"] }), '"{""a"":[1,""x,y""]}"');
  assert.equal(csvField("12345678901234567890.123456789"), "12345678901234567890.123456789");
  assert.equal(csvField(1e21), "1000000000000000000000");
  assert.equal(
    toCsv(["name", "total"], [["Lamp", "10.50"], ['Desk, "oak"', null]]),
    'name,total\r\nLamp,10.50\r\n"Desk, ""oak""",\r\n',
  );
  assert.equal(toCsv(["only"], []), "only\r\n");
});

test("CSV formula injection is neutralised; real numbers are left alone", () => {
  for (const [input, output] of [
    ["=1+1", "'=1+1"],
    ["+SUM(A1:A2)", "'+SUM(A1:A2)"],
    ["-2+3", "'-2+3"],
    ["@cmd", "'@cmd"],
    ['=HYPERLINK("http://x","y")', '"\'=HYPERLINK(""http://x"",""y"")"'],
    ["  =1+1", "'  =1+1"], // no longer starts with a space, so no quotes needed
    ["\t=1", "'\t=1"],
    ["\r=1", "\"'\r=1\""],
    ["＝1+1", "'＝1+1"],
    ["-", "'-"],
  ]) {
    assert.equal(csvField(input), output, input);
  }
  assert.equal(csvField("-12.50"), "-12.50");
  assert.equal(csvField(-3), "-3");
  assert.equal(csvField("a=b"), "a=b");
  // Column names come from the generated SQL, so they are protected too.
  assert.equal(toCsv(["=cmd()"], []), "'=cmd()\r\n");
});

/** Split one CSV line the way a spreadsheet using ";" as list separator does:
 * quotes are special only at the start of a cell. */
function splitOnSemicolons(line) {
  const cells = [];
  let i = 0;
  for (;;) {
    let cell = "";
    if (line[i] === '"') {
      i += 1;
      while (i < line.length) {
        if (line[i] === '"' && line[i + 1] === '"') { cell += '"'; i += 2; continue; }
        if (line[i] === '"') { i += 1; break; }
        cell += line[i++];
      }
    }
    while (i < line.length && line[i] !== ";") cell += line[i++];
    cells.push(cell);
    if (i >= line.length) return cells;
    i += 1;
  }
}

test("semicolons are quoted, so formula text cannot become its own cell in ';' locales", () => {
  assert.equal(csvField("1;=2"), "\"1;'=2\"");
  assert.equal(csvField("a;b"), '"a;b"');
  assert.equal(csvField(";=cmd()"), "\";'=cmd()\"");
  assert.equal(csvField('x; "=1"'), "\"x; \"\"'=1\"\"\"");
  assert.equal(csvField('x;"y"'), '"x;""y"""');
  assert.equal(csvField("=1;2"), "\"'=1;2\""); // the field start is still neutralised
  assert.equal(csvField("-12.50"), "-12.50"); // real numbers untouched
  assert.equal(csvField("plain"), "plain");

  // First column: quoted, so it stays one cell even when split on ";".
  assert.deepEqual(splitOnSemicolons(toCsv(["note"], [["1;=2"]]).split("\r\n")[1]), ["1;'=2"]);
  // Any column: no ";"-split cell may start with a formula character.
  const payloads = ["1;=2", "x;=1+1;", "a; @cmd", "b;+1", "c;-2+3", 'd;"=HYPERLINK(""x"")"', "e;＝1", "=f;=g"];
  for (const payload of payloads) {
    for (const row of [[payload, "ok"], ["Lamp", payload], ["Lamp", "x", payload]]) {
      const columns = row.map((_, i) => `c${i}`);
      const line = toCsv(columns, [row]).split("\r\n")[1];
      for (const cell of splitOnSemicolons(line)) {
        assert.ok(!/^[\s"]*[=+\-@＝＋－＠]/.test(cell), `${JSON.stringify(payload)} -> cell ${JSON.stringify(cell)} in ${line}`);
      }
    }
  }
  // Column names get the same protection.
  assert.ok(splitOnSemicolons(toCsv(["a;=b"], []).split("\r\n")[0]).every((cell) => !cell.startsWith("=")));
});

test("CSV file name uses local date and time", () => {
  assert.equal(csvFileName(new Date(2026, 11, 10, 9, 5)), "querymind-results-2026-12-10-0905.csv");
});
