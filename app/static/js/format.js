// Pure display helpers: no DOM, no network. Tested with `node --test tests/js`.
//
// Result values are shown exactly as the server sent them. Decimal values
// (prices, totals, averages) arrive as strings such as "1234.50" so that no
// precision is lost; they are only ever regrouped as text here and are never
// converted to floating-point numbers.

const DECIMAL_RE = /^-?\d+(\.\d+)?$/;
const FRACTION_RE = /\.\d+$/;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const DATETIME_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})?$/;

export function isDecimalString(value) {
  return typeof value === "string" && DECIMAL_RE.test(value);
}

/** "-1234567.891" -> "-1,234,567.891", by string manipulation only. */
export function groupDigits(decimalString) {
  if (!isDecimalString(decimalString)) return decimalString;
  const negative = decimalString.startsWith("-");
  const unsigned = negative ? decimalString.slice(1) : decimalString;
  const [whole, fraction] = unsigned.split(".");
  const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return (negative ? "-" : "") + grouped + (fraction === undefined ? "" : "." + fraction);
}

function kindOf(value) {
  if (value === null || value === undefined) return null;
  if (typeof value === "number") return "number";
  if (typeof value === "boolean") return "boolean";
  if (typeof value === "string") {
    if (isDecimalString(value)) return FRACTION_RE.test(value) ? "decimal" : "integer-string";
    if (DATE_RE.test(value)) return "date";
    if (DATETIME_RE.test(value)) return "datetime";
    return "text";
  }
  return "json"; // arrays and objects (json/jsonb or array columns)
}

/**
 * One kind per column: "number", "decimal", "boolean", "date", "datetime",
 * "json", "text" or "empty" (only NULLs). A column of digit strings counts as
 * decimal only if at least one value has a fractional part, so text columns
 * such as postal codes are not mistaken for amounts.
 */
export function inferColumnKinds(columns, rows) {
  return columns.map((_, index) => {
    const kinds = new Set();
    for (const row of rows) {
      const kind = kindOf(row[index]);
      if (kind !== null) kinds.add(kind);
    }
    if (kinds.size === 0) return "empty";
    if (kinds.has("decimal") && [...kinds].every((k) => k === "decimal" || k === "integer-string")) {
      return "decimal";
    }
    if (kinds.size === 1) {
      const [only] = kinds;
      return only === "integer-string" ? "text" : only;
    }
    if ([...kinds].every((k) => k === "date" || k === "datetime")) return "datetime";
    return "text";
  });
}

export function isNumericKind(kind) {
  return kind === "number" || kind === "decimal";
}

/** What to show in one table cell: always plain text, never HTML. */
export function formatCell(value, kind) {
  if (value === null || value === undefined) {
    return { text: "NULL", className: "qm-null", title: "" };
  }
  if (kind === "decimal" && isDecimalString(value)) {
    return { text: groupDigits(value), className: "qm-num", title: value };
  }
  if (typeof value === "number") {
    return { text: String(value), className: "qm-num", title: "" };
  }
  if (typeof value === "boolean") {
    return { text: value ? "true" : "false", className: "qm-bool", title: "" };
  }
  if (typeof value === "object") {
    return { text: JSON.stringify(value), className: "qm-json", title: "" };
  }
  if (kind === "datetime" && DATETIME_RE.test(value)) {
    return { text: value.replace("T", " "), className: "", title: value };
  }
  return { text: String(value), className: "", title: "" };
}

/** Milliseconds left -> "9:05", or null once expired. */
export function formatRemaining(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return null;
  const totalSeconds = Math.ceil(ms / 1000);
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
}

/**
 * Server clock minus client clock, from a response's Date header (0 if unknown).
 * The header is truncated to whole seconds, so the server's time is somewhere
 * in [Date, Date + 1s): the upper bound is used, so a countdown based on it
 * never shows more time than the server will actually allow.
 */
export function clockOffsetMs(serverDateHeader, clientNowMs) {
  const serverMs = Date.parse(serverDateHeader ?? "");
  return Number.isFinite(serverMs) ? serverMs + 1000 - clientNowMs : 0;
}

/**
 * Stop offering an approval this long before the server's expiry. The Date
 * header only gives the server clock to within a second or two, so this keeps
 * the page from sending an approval the server would refuse as expired.
 */
export const EXPIRY_MARGIN_MS = 3000;

/** Time left to use an approval, by the client clock corrected with `offsetMs`. */
export function approvalRemainingMs(expiresAtMs, nowMs, offsetMs) {
  return expiresAtMs - (nowMs + offsetMs) - EXPIRY_MARGIN_MS;
}

export function pluralize(count, singular, plural = `${singular}s`) {
  return `${count} ${count === 1 ? singular : plural}`;
}

// --------------------------------------------------------------------------
// Errors: the server's message is fixed, client-safe text (always rendered as
// text). This adds a title and the next step the user can take.
// --------------------------------------------------------------------------

// action: "new_proposal" (ask the same question again for a fresh approval),
// "retry" (repeat the same request), "rephrase" (edit the question) or null.
const ERROR_GUIDE = {
  network_error: ["Cannot reach QueryMind", "retry"],
  bad_response: ["Unexpected response", "retry"],
  http_error: ["Server error", "retry"],
  invalid_request: ["Please check your input", "rephrase"],

  not_authenticated: ["Signed out", null],
  session_expired: ["Session ended", null],
  csrf_failed: ["Security check failed", "retry"],
  origin_not_allowed: ["Request blocked", null],
  invalid_credentials: ["Sign-in failed", null],
  too_many_attempts: ["Too many sign-in attempts", null],
  auth_not_configured: ["Sign-in not configured", null],
  auth_unavailable: ["Sign-in temporarily unavailable", "retry"],
  database_not_configured: ["Database not configured", null],

  approval_expired: ["Approval expired", "new_proposal"],
  approval_already_used: ["Approval already used", "new_proposal"],
  approval_no_longer_valid: ["Query no longer allowed", "new_proposal"],
  invalid_approval: ["Approval not accepted", "new_proposal"],
  approval_not_configured: ["Approvals are not configured", null],
  approval_store_unavailable: ["Approvals temporarily unavailable", "retry"],

  model_not_configured: ["Language model not configured", null],
  model_rate_limited: ["Language model busy", "retry"],
  model_unavailable: ["Language model unavailable", "retry"],
  model_timeout: ["Language model timed out", "retry"],
  model_error: ["No proposal produced", "rephrase"],
  malformed_proposal: ["No proposal produced", "rephrase"],
  generation_timeout: ["Generating the query took too long", "retry"],
  proposal_queue_unavailable: ["Query generation unavailable", "retry"],
  too_many_questions: ["Too many questions at once", "retry"],
  proposal_not_found: ["Request no longer available", "retry"],
  proposal_not_ready: ["Still generating", "retry"],

  execution_not_configured: ["Query execution not configured", null],
  timeout: ["Query timed out", "new_proposal"],
  database_unavailable: ["Database unavailable", "new_proposal"],
  unsafe_session: ["Query not run", "new_proposal"],
  permission_denied: ["Access denied", "rephrase"],
  read_only_violation: ["Query not allowed", "rephrase"],
  resource_limit: ["Query too expensive", "rephrase"],
  execution_failed: ["Query failed", "rephrase"],
};

// Any other code on a proposal is the SQL validator rejecting generated SQL.
const VALIDATION_GUIDE = ["Generated query rejected by safety checks", "rephrase"];

/** Codes for which the approval was certainly not consumed, so it may be retried.
 * The sign-in and request checks all run before the approval is touched. */
export const EXECUTION_NOT_ATTEMPTED = new Set([
  "network_error", "execution_not_configured", "approval_not_configured",
  "csrf_failed", "origin_not_allowed", "auth_unavailable", "auth_not_configured", "database_not_configured",
]);

export function describeError(error) {
  const code = typeof error?.code === "string" ? error.code : "unexpected_error";
  const [title, action] = ERROR_GUIDE[code] ?? (error?.status === 422 ? VALIDATION_GUIDE : ["Something went wrong", "retry"]);
  const message = typeof error?.message === "string" && error.message ? error.message : "The request failed.";
  const fields = Array.isArray(error?.fields)
    ? error.fields.map((field) => {
        const loc = Array.isArray(field?.loc) ? field.loc.filter((part) => part !== "body").join(".") : "";
        const msg = typeof field?.msg === "string" ? field.msg : "";
        return loc ? `${loc}: ${msg}` : msg;
      }).filter(Boolean)
    : [];
  return { code, title, message, fields, action };
}
