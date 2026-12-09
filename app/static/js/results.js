// Results helpers: exact sorting and CSV export. No DOM, no network.
//
// Sorting never converts decimal strings to floating-point numbers: values
// are compared digit by digit, so "12345678901234567890.01" sorts correctly
// after "12345678901234567890.001" and "0.10" equals "0.1". NULL values always
// go last, whichever direction is chosen. Rows are never modified: sortRows()
// returns a new array of the same row arrays.
//
// CSV follows RFC 4180 (quoted fields, doubled quotes, CRLF); fields with a
// semicolon are quoted too, for spreadsheets that split on ";". Text that a
// spreadsheet would run as a formula is prefixed with an apostrophe.

import { isDecimalString } from "./format.js";

export const SORT_DIRECTIONS = Object.freeze(["none", "ascending", "descending"]);

/** The next direction when a column header is activated: none -> ascending -> descending -> none. */
export function nextSortDirection(current) {
  const i = SORT_DIRECTIONS.indexOf(current);
  return SORT_DIRECTIONS[(i === -1 ? 1 : i + 1) % SORT_DIRECTIONS.length]; // unknown counts as "none"
}

// --------------------------------------------------------------------------
// Exact numeric comparison
// --------------------------------------------------------------------------

/** A JavaScript number as a plain decimal string (no exponent), or null. */
export function numberToDecimalString(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  if (Number.isInteger(value)) return BigInt(value).toString();
  const text = String(value);
  if (!/e/i.test(text)) return text;
  // "1.5e-7" -> "0.00000015": shift the shortest digits JavaScript prints, so
  // the result is the number as shown, not its binary expansion.
  const [mantissa, exponentText] = text.toLowerCase().split("e");
  const negative = mantissa.startsWith("-");
  const [whole, fraction = ""] = mantissa.replace("-", "").split(".");
  const digits = whole + fraction;
  const point = whole.length + Number(exponentText);
  const plain = point <= 0
    ? `0.${"0".repeat(-point)}${digits}`
    : point >= digits.length ? digits + "0".repeat(point - digits.length) : `${digits.slice(0, point)}.${digits.slice(point)}`;
  return (negative ? "-" : "") + plain;
}

function splitDecimal(text) {
  const negative = text.startsWith("-");
  const [whole, fraction = ""] = (negative ? text.slice(1) : text).split(".");
  const intPart = whole.replace(/^0+(?=\d)/, "");
  const fracPart = fraction.replace(/0+$/, "");
  const zero = /^0*$/.test(intPart) && fracPart === "";
  return { sign: zero ? 0 : negative ? -1 : 1, intPart: zero ? "0" : intPart, fracPart };
}

/** Compare two decimal strings (/^-?\d+(\.\d+)?$/) exactly: -1, 0 or 1. */
export function compareDecimalStrings(a, b) {
  const x = splitDecimal(a);
  const y = splitDecimal(b);
  if (x.sign !== y.sign) return x.sign < y.sign ? -1 : 1;
  if (x.sign === 0) return 0;
  let magnitude = 0;
  if (x.intPart.length !== y.intPart.length) {
    magnitude = x.intPart.length < y.intPart.length ? -1 : 1;
  } else if (x.intPart !== y.intPart) {
    magnitude = x.intPart < y.intPart ? -1 : 1;
  } else {
    const width = Math.max(x.fracPart.length, y.fracPart.length);
    const fx = x.fracPart.padEnd(width, "0");
    const fy = y.fracPart.padEnd(width, "0");
    magnitude = fx === fy ? 0 : fx < fy ? -1 : 1;
  }
  return x.sign < 0 ? -magnitude : magnitude;
}

function asDecimal(value) {
  if (typeof value === "number") return numberToDecimalString(value);
  return isDecimalString(value) ? value : null;
}

// --------------------------------------------------------------------------
// Sorting
// --------------------------------------------------------------------------

const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

function compareText(a, b) {
  return collator.compare(a, b) || (a < b ? -1 : a > b ? 1 : 0);
}

const isNull = (value) => value === null || value === undefined;

/**
 * How a column sorts: "numeric" when every non-NULL value is a number or a
 * decimal string (whole numbers sent as strings included), "datetime",
 * "boolean", "json" or "text".
 */
export function sortKind(rows, index, kind) {
  const values = rows.map((row) => row[index]).filter((value) => !isNull(value));
  if (values.length && values.every((value) => asDecimal(value) !== null)) return "numeric";
  if (kind === "date" || kind === "datetime") return "datetime";
  if (kind === "boolean") return "boolean";
  if (kind === "json") return "json";
  return "text";
}

function stringFor(value) {
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

/** Compare two non-NULL cells of one column. */
export function compareCells(a, b, how) {
  if (how === "numeric") {
    const x = asDecimal(a);
    const y = asDecimal(b);
    if (x !== null && y !== null) return compareDecimalStrings(x, y);
  }
  if (how === "datetime") {
    const x = Date.parse(a);
    const y = Date.parse(b);
    if (Number.isFinite(x) && Number.isFinite(y) && x !== y) return x < y ? -1 : 1;
  }
  if (how === "boolean" && typeof a === "boolean" && typeof b === "boolean") {
    return a === b ? 0 : a ? 1 : -1;
  }
  return compareText(stringFor(a), stringFor(b));
}

/**
 * The rows ordered by column `index` ("ascending", "descending" or "none" for
 * the server's order). Stable; NULLs last in both directions; a new array.
 */
export function sortRows(rows, index, direction, kind) {
  const order = rows.map((row, position) => ({ row, position }));
  if (direction !== "ascending" && direction !== "descending") return order.map((entry) => entry.row);
  const how = sortKind(rows, index, kind);
  const sign = direction === "descending" ? -1 : 1;
  order.sort((p, q) => {
    const a = p.row[index];
    const b = q.row[index];
    if (isNull(a) || isNull(b)) {
      if (isNull(a) && isNull(b)) return p.position - q.position;
      return isNull(a) ? 1 : -1;
    }
    return sign * compareCells(a, b, how) || p.position - q.position;
  });
  return order.map((entry) => entry.row);
}

// --------------------------------------------------------------------------
// CSV
// --------------------------------------------------------------------------

// Leading characters that make a spreadsheet treat a cell as a formula (OWASP
// CSV injection guidance), also after leading whitespace.
const FORMULA_RE = /^[\s]*[=+\-@＝＋－＠]|^[\t\r\n]/;
// A semicolon followed (after spaces or quotes) by a formula character.
const SEMICOLON_FORMULA_RE = /;([\s"]*)(?=[=+\-@＝＋－＠])/g;

/** One CSV field: exact text, formula-like text neutralised, quoted when needed. */
export function csvField(value) {
  let text;
  let numeric = false;
  if (isNull(value)) {
    text = "";
  } else if (typeof value === "number") {
    text = Number.isFinite(value) ? (numberToDecimalString(value) ?? String(value)) : "";
    numeric = true;
  } else if (typeof value === "boolean") {
    text = value ? "true" : "false";
  } else if (typeof value === "object") {
    text = JSON.stringify(value);
  } else {
    text = String(value);
    numeric = isDecimalString(text); // "-12.50" is a number, not a formula
  }
  if (!numeric) {
    if (FORMULA_RE.test(text)) text = `'${text}`;
    // Excel in locales whose list separator is ";" splits the whole line on ";"
    // (quotes count only at the start of such a cell), so "1;=2" in any column
    // would start a new cell with "=2". Neutralise a formula character that
    // would start such a cell, the same way as at the start of the field.
    text = text.replace(SEMICOLON_FORMULA_RE, ";$1'");
  }
  // Semicolons are quoted as well, so the first column stays one cell there.
  if (/[",;\r\n]/.test(text) || /^\s|\s$/.test(text)) text = `"${text.replace(/"/g, '""')}"`;
  return text;
}

/** The whole result as CSV text: a header row, then the rows, CRLF-separated. */
export function toCsv(columns, rows) {
  const lines = [columns.map(csvField).join(",")];
  for (const row of rows) lines.push(columns.map((_, i) => csvField(row[i])).join(","));
  return `${lines.join("\r\n")}\r\n`;
}

/** "querymind-results-2026-12-10-0915.csv" in local time. */
export function csvFileName(date = new Date()) {
  const pad = (n) => String(n).padStart(2, "0");
  return `querymind-results-${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}-${pad(date.getHours())}${pad(date.getMinutes())}.csv`;
}
