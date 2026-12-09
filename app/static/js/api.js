// The UI's only connection to the backend: same-origin requests.
//
// - getSession()                     -> GET  /auth/session
// - login(email, password)           -> POST /auth/login
// - logout()                         -> POST /auth/logout
// - requestProposal(question, limit) -> POST /queries/proposals
// - executeApproval(token)           -> POST /queries/executions, with the
//   approval token as the entire request body. The browser never sends SQL,
//   tables or limits for execution; the server runs exactly what it approved.
//
// The session itself is an HttpOnly cookie this code cannot read. The CSRF
// token from the server is kept in this module's memory only (never in
// storage, the DOM or the URL) and sent as X-CSRF-Token on every POST.
// The password is sent once, in the login request body, and not kept.

export const SESSION_URL = "/auth/session";
export const LOGIN_URL = "/auth/login";
export const LOGOUT_URL = "/auth/logout";
export const PROPOSALS_URL = "/queries/proposals";
export const EXECUTIONS_URL = "/queries/executions";
export const CSRF_HEADER = "X-CSRF-Token";

/** Codes meaning "no signed-in session": the page should go to /login. */
export const SIGNED_OUT_CODES = new Set(["not_authenticated", "session_expired"]);

let csrfToken = null;
let unauthenticatedHandler = null;

export class ApiError extends Error {
  constructor({ status, code, message, fields = [] }) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.fields = fields;
  }
}

/** Called (once per failing request) when the server says the session is gone. */
export function setUnauthenticatedHandler(handler) {
  unauthenticatedHandler = typeof handler === "function" ? handler : null;
}

/** Forget the CSRF token (after sign-out, or when the session is gone). */
export function forgetCredentials() {
  csrfToken = null;
}

export function hasCsrfToken() {
  return typeof csrfToken === "string" && csrfToken.length > 0;
}

function badResponse(status) {
  return new ApiError({ status, code: "bad_response", message: "The server returned a response the interface could not read." });
}

async function send(url, { method = "POST", body, signal } = {}) {
  const headers = { Accept: "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET" && hasCsrfToken()) headers[CSRF_HEADER] = csrfToken;
  let response;
  try {
    response = await fetch(url, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
      cache: "no-store",
      credentials: "same-origin",
      redirect: "error",
    });
  } catch (error) {
    if (error?.name === "AbortError") throw error;
    throw new ApiError({ status: 0, code: "network_error", message: "Could not reach the QueryMind server. Check that it is running, then try again." });
  }

  let data = null;
  if (response.status !== 204) {
    try {
      data = await response.json();
    } catch {
      data = null;
    }
  }

  if (!response.ok) {
    const error = data?.error;
    const apiError = new ApiError({
      status: response.status,
      code: typeof error?.code === "string" ? error.code : "http_error",
      message: typeof error?.message === "string" ? error.message : `The server returned an error (HTTP ${response.status}).`,
      fields: Array.isArray(error?.fields) ? error.fields : [],
    });
    if (response.status === 401 && SIGNED_OUT_CODES.has(apiError.code)) {
      forgetCredentials();
      unauthenticatedHandler?.(apiError);
    } else if (apiError.code === "csrf_failed" && url !== SESSION_URL) {
      // The request was refused before anything ran. Fetch a fresh token so
      // that the user's next attempt can succeed; never resend automatically.
      try { await getSession(); } catch { /* reported through the original error */ }
    }
    throw apiError;
  }
  if (response.status === 204) return { data: null, serverDate: response.headers.get("Date") };
  if (data === null || typeof data !== "object" || Array.isArray(data)) throw badResponse(response.status);
  return { data, serverDate: response.headers.get("Date") };
}

const isString = (value) => typeof value === "string";

function readSession(data) {
  const user = data?.user;
  if (
    !user || !isString(user.id) || !isString(user.email) || !(user.display_name === null || isString(user.display_name))
    || !isString(data.csrf_token) || !data.csrf_token || !isString(data.expires_at) || !isString(data.idle_expires_at)
  ) {
    throw badResponse(200);
  }
  csrfToken = data.csrf_token;
  return {
    user: { id: user.id, email: user.email, displayName: user.display_name },
    expiresAt: data.expires_at,
    idleExpiresAt: data.idle_expires_at,
  };
}

export async function getSession() {
  const { data } = await send(SESSION_URL, { method: "GET" });
  return readSession(data);
}

export async function login(email, password) {
  forgetCredentials();
  const { data } = await send(LOGIN_URL, { body: { email, password } });
  return readSession(data);
}

export async function logout() {
  try {
    await send(LOGOUT_URL);
  } finally {
    forgetCredentials();
  }
}

export async function requestProposal(question, limit, options = {}) {
  const { data, serverDate } = await send(PROPOSALS_URL, { body: { question, limit }, signal: options.signal });
  if (data.status === "clarification_required") {
    if (!isString(data.explanation) || !isString(data.clarification_question)) throw badResponse(200);
    return { status: data.status, explanation: data.explanation, clarificationQuestion: data.clarification_question };
  }
  if (
    data.status !== "ready" || !isString(data.approval_token) || !isString(data.sql) || !isString(data.explanation)
    || !Array.isArray(data.tables) || !Number.isInteger(data.row_limit) || !isString(data.expires_at)
  ) {
    throw badResponse(200);
  }
  return {
    status: "ready",
    approvalId: String(data.approval_id),
    approvalToken: data.approval_token,
    sql: data.sql,
    explanation: data.explanation,
    tables: data.tables.map(String),
    rowLimit: data.row_limit,
    limitAdjusted: data.limit_adjusted === true,
    expiresAt: data.expires_at,
    serverDate,
  };
}

export async function executeApproval(approvalToken) {
  const { data } = await send(EXECUTIONS_URL, { body: { approval_token: approvalToken } });
  if (!Array.isArray(data.columns) || !Array.isArray(data.rows) || !Number.isInteger(data.row_count)) {
    throw badResponse(200);
  }
  return {
    approvalId: String(data.approval_id),
    columns: data.columns.map(String),
    rows: data.rows,
    rowCount: data.row_count,
    rowLimit: data.row_limit,
  };
}
