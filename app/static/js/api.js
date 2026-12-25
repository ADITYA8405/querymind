// The UI's only connection to the backend: same-origin requests.
//
// - getSession()                     -> GET  /auth/session
// - login(email, password)           -> POST /auth/login
// - logout()                         -> POST /auth/logout
// - requestProposal(question, limit) -> POST /queries/proposals, which starts a
//   background job; then GET /queries/proposals/<task id> until it is finished,
//   then POST .../claim for the proposal. Cancelling sends DELETE.
// - executeApproval(token)           -> POST /queries/executions, with the
//   approval token as the entire request body. The browser never sends SQL,
//   tables or limits for execution; the server runs exactly what it approved.
//
// The session itself is an HttpOnly cookie this code cannot read. The CSRF
// token from the server is kept in this module's memory only (never in
// storage, the DOM or the URL) and sent as X-CSRF-Token on every request that
// is not a GET.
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

/** What a failed fetch, or a failed read of its answer, means for the caller. */
function connectionError(error) {
  if (error?.name === "AbortError") return error; // cancelled by the user
  return new ApiError({ status: 0, code: "network_error", message: "Could not reach the QueryMind server. Check that it is running, then try again." });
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
    throw connectionError(error);
  }

  let data = null;
  if (response.status !== 204) {
    try {
      data = await response.json();
    } catch (error) {
      // Not JSON is a SyntaxError; anything else ended the answer half-way.
      if (!(error instanceof SyntaxError)) throw connectionError(error);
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

// --------------------------------------------------------------------------
// Proposals: generated in the background, so the page polls for the outcome
// --------------------------------------------------------------------------

const POLL_MS = 1000;
const SLOW_POLL_MS = 2000; // once it has taken longer than SLOW_POLL_AFTER_MS
const SLOW_POLL_AFTER_MS = 10_000;
// The server gives up after 90 seconds at most (45 queued, 45 running) and says
// so; this only ends the wait if its answers never settle.
export const MAX_WAIT_MS = 100_000;
const MAX_ATTEMPTS = 3; // for each poll and claim: one lost request does not lose the job
const CANCEL_WAIT_MS = 2000;

// Settles once the server has answered the last cancellation (or will not).
let cancelling = Promise.resolve();
// The job of a question whose outcome could not be fetched: { question, limit,
// taskUrl }. Asking the same again collects it instead of paying for a new one.
let uncollected = null;

/** Resolves after `ms`; rejects with the signal's AbortError if aborted first. */
function pause(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(signal.reason);
    const onAbort = () => { clearTimeout(timer); reject(signal.reason); };
    const timer = setTimeout(() => { signal?.removeEventListener("abort", onAbort); resolve(); }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

/** Like `promise`, but rejects as soon as the signal aborts. `promise` itself goes on. */
function orAborted(promise, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) reject(signal.reason);
    signal?.addEventListener("abort", () => reject(signal.reason), { once: true });
    promise.then(resolve, reject);
  });
}

/** The request failed, not the job: a "model_…" error is what became of the job. */
function isTemporary(error) {
  return error instanceof ApiError && (error.status === 0 || (error.status === 503 && !error.code.startsWith("model_")));
}

/** For requests that are safe to repeat: tries again if the server cannot be reached. */
async function sendPatiently(url, options) {
  for (let attempt = 1; ; attempt += 1) {
    try {
      return await send(url, options);
    } catch (error) {
      if (!isTemporary(error) || attempt === MAX_ATTEMPTS) throw error;
    }
    await pause(POLL_MS, options.signal);
  }
}

/** Tell the server nobody is waiting. Best effort: the job expires anyway. */
function cancelJob(taskUrl) {
  return send(taskUrl, { method: "DELETE" }).then(() => {}, () => {});
}

/** Submit the question; returns the URL of its job. */
async function submitJob(question, limit, signal) {
  // A cancelled job counts towards the server's limit until its DELETE arrives.
  await Promise.race([cancelling, pause(CANCEL_WAIT_MS, signal)]);
  // Not aborted along with the rest: only its response says which job to cancel.
  const accepted = send(PROPOSALS_URL, { body: { question, limit } }).then(({ data }) => {
    if (!isString(data.task_id) || !data.task_id) throw badResponse(202);
    return `${PROPOSALS_URL}/${encodeURIComponent(data.task_id)}`;
  });
  try {
    return await orAborted(accepted, signal);
  } catch (error) {
    if (signal?.aborted) cancelling = accepted.then(cancelJob, () => {});
    throw error;
  }
}

async function waitUntilFinished(taskUrl, { signal, onStatus }) {
  const started = Date.now();
  for (;;) {
    const waited = Date.now() - started;
    if (waited >= MAX_WAIT_MS) {
      throw new ApiError({ status: 504, code: "generation_timeout", message: "The query was not generated in time. Try again." });
    }
    await pause(waited < SLOW_POLL_AFTER_MS ? POLL_MS : SLOW_POLL_MS, signal);
    const { data: { status } } = await sendPatiently(taskUrl, { method: "GET", signal });
    if (status === "completed" || status === "failed") return;
    if (status !== "pending" && status !== "processing") throw badResponse(200);
    onStatus?.(status);
  }
}

/**
 * The proposal or clarification for a question, or an ApiError with the reason
 * there is none. `onStatus` hears "pending" or "processing" after each poll.
 */
export async function requestProposal(question, limit, { signal, onStatus } = {}) {
  async function collect(taskUrl) {
    try {
      await waitUntilFinished(taskUrl, { signal, onStatus });
      return await sendPatiently(`${taskUrl}/claim`, { signal }); // repeating a claim gives the same approval
    } catch (error) {
      if (error?.name === "AbortError" || error?.code === "generation_timeout") {
        cancelling = cancelJob(taskUrl);
      } else if (isTemporary(error) || error?.code === "csrf_failed") {
        uncollected = { question, limit, taskUrl };
      }
      throw error;
    }
  }

  const earlier = uncollected?.question === question && uncollected.limit === limit ? uncollected.taskUrl : null;
  uncollected = null;
  let claimed = null;
  if (earlier) {
    try {
      claimed = await collect(earlier);
    } catch (error) {
      if (error?.code !== "proposal_not_found") throw error; // expired meanwhile: ask again below
    }
  }
  claimed ??= await collect(await submitJob(question, limit, signal));
  const { data, serverDate } = claimed;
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
