// QueryMind page controller.
//
// Flow: question -> requestProposal(): a background job that api.js starts,
//       polls and claims -> (clarification | proposal)
//       -> explicit "Approve and run" -> POST /queries/executions -> results.
//
// Security rules this file follows:
// - Everything from the server or the model is inserted with textContent,
//   never as HTML.
// - The approval token lives only in `state.proposal.token` (memory). It is not
//   put in the DOM, URL, storage, logs or history, and it is dropped as soon as
//   it has been sent, unless the request certainly did not reach the server.
// - The browser never sends SQL for execution, only the token.
// - The session is an HttpOnly cookie; this page only learns who is signed in
//   (GET /auth/session). When the server says the session is gone, the page
//   drops the approval token and goes to /login.

import {
  ApiError, executeApproval, getSession, logout, requestProposal, setUnauthenticatedHandler,
} from "./api.js";
import { renderChart } from "./charts.js";
import {
  EXECUTION_NOT_ATTEMPTED, approvalRemainingMs, clockOffsetMs, describeError, formatCell, formatRemaining, inferColumnKinds, isNumericKind, pluralize,
} from "./format.js";
import { SessionHistory } from "./history.js";
import { csvFileName, nextSortDirection, sortRows, toCsv } from "./results.js";
import { renderSql } from "./sql.js";

const QUESTION_MIN = 3;
const QUESTION_MAX = 500;
const LIMIT_MIN = 1;
const LIMIT_MAX = 100;

const $ = (id) => document.getElementById(id);

const ui = {
  askForm: $("ask-form"),
  question: $("question"),
  questionCount: $("question-count"),
  rowLimit: $("row-limit"),
  askButton: $("ask-button"),
  cancelButton: $("cancel-button"),
  status: $("status-area"),
  workspaceContent: $("workspace-content"), // carries aria-busy; does not contain #status-area
  steps: $("workflow-steps"),
  welcome: $("welcome"),
  placeholder: $("proposal-placeholder"),

  clarificationCard: $("clarification-card"),
  clarificationHeading: $("clarification-heading"),
  clarificationQuestion: $("clarification-question"),
  clarificationExplanation: $("clarification-explanation"),
  clarificationForm: $("clarification-form"),
  revisedQuestion: $("revised-question"),
  clarificationDismiss: $("clarification-dismiss"),

  proposalCard: $("proposal-card"),
  proposalHeading: $("proposal-heading"),
  proposalState: $("proposal-state"),
  proposalQuestion: $("proposal-question"),
  proposalExplanation: $("proposal-explanation"),
  proposalSql: document.querySelector("#proposal-sql code"),
  proposalTables: $("proposal-tables"),
  proposalRowLimit: $("proposal-row-limit"),
  proposalLimitNote: $("proposal-limit-note"),
  proposalExpiry: $("proposal-expiry"),
  copySql: $("copy-sql"),
  copyStatus: $("copy-status"),
  discardButton: $("discard-button"),
  approveButton: $("approve-button"),
  approveBar: $("approve-bar"),

  resultsCard: $("results-card"),
  resultsHeading: $("results-heading"),
  resultsSummary: $("results-summary"),
  resultsTruncated: $("results-truncated"),
  resultsEmpty: $("results-empty"),
  resultsTableWrap: $("results-table-wrap"),
  resultsHead: $("results-head"),
  resultsBody: $("results-body"),
  downloadCsv: $("download-csv"),
  sortStatus: $("sort-status"),
  chartPanel: $("chart-panel"),

  historyList: $("history-list"),
  historyEmpty: $("history-empty"),
  historyClear: $("history-clear"),

  userArea: $("user-area"),
  userEmail: $("user-email"),
  logoutButton: $("logout-button"),
};

const LOGIN_PATH = "/login";

const state = {
  busy: false,
  proposalAbort: null, // AbortController of the proposal being generated
  proposal: null, // { token, sql, question, expiresAtMs, clockOffset, historyId, executed }
  lastQuestion: "",
  countdownTimer: null,
  results: null, // { columns, rows, kinds, rowCount, rowLimit, sort: { index, direction } } for display only
};

const history = new SessionHistory(20);

// --------------------------------------------------------------------------
// Small DOM helpers (text only)
// --------------------------------------------------------------------------

function el(tag, { className = "", text = null, attrs = {} } = {}, children = []) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== null) node.textContent = text;
  for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
  for (const child of children) node.append(child);
  return node;
}

function show(node, visible) {
  node.hidden = !visible;
}

function setButtonBusy(button, busy, busyLabel) {
  const spinner = button.querySelector(".spinner-border");
  const label = button.querySelector(".qm-label");
  if (!button.dataset.idleLabel) button.dataset.idleLabel = label.textContent;
  spinner.hidden = !busy;
  label.textContent = busy ? busyLabel : button.dataset.idleLabel;
}

function setStatus(kind, title, message = "", { fields = [], actions = [] } = {}) {
  ui.status.replaceChildren();
  if (!kind) return;
  const alertClass = { error: "alert-danger", info: "alert-secondary", warning: "alert-warning", success: "alert-success" }[kind];
  const box = el("div", { className: `alert ${alertClass} mb-0`, attrs: { role: kind === "error" ? "alert" : "status" } });
  box.append(el("div", { className: "fw-semibold", text: title }));
  if (message) box.append(el("div", { className: "small mt-1", text: message }));
  if (fields.length) box.append(el("ul", { className: "small mb-0 mt-1" }, fields.map((f) => el("li", { text: f }))));
  if (actions.length) {
    const bar = el("div", { className: "d-flex flex-wrap gap-2 mt-2" });
    for (const { label, onClick, primary } of actions) {
      const button = el("button", { className: `btn btn-sm ${primary ? "btn-primary" : "btn-outline-secondary"}`, text: label, attrs: { type: "button" } });
      button.addEventListener("click", onClick);
      bar.append(button);
    }
    box.append(bar);
  }
  ui.status.append(box);
}

// --------------------------------------------------------------------------
// Busy state
// --------------------------------------------------------------------------

function setBusy(busy, mode = null) {
  state.busy = busy;
  ui.workspaceContent.setAttribute("aria-busy", busy ? "true" : "false");
  show(ui.placeholder, busy && mode === "proposal");
  ui.question.readOnly = busy;
  ui.rowLimit.disabled = busy;
  ui.askButton.disabled = busy;
  setButtonBusy(ui.askButton, busy && mode === "proposal", "Generating…");
  show(ui.cancelButton, busy && mode === "proposal");
  ui.revisedQuestion.readOnly = busy;
  $("clarification-submit").disabled = busy;
  for (const button of document.querySelectorAll(".qm-example")) button.disabled = busy;
  for (const button of ui.historyList.querySelectorAll("button")) button.disabled = busy;
  refreshProposalButtons(mode === "execution");
  ui.downloadCsv.disabled = busy;
  updateWorkspace();
}

// --------------------------------------------------------------------------
// Workflow position and the empty workspace
// --------------------------------------------------------------------------

const STEPS = ["ask", "review", "results"];

/** Mark the current step: text, number and aria-current, never colour alone. */
function setStep(current) {
  const at = STEPS.indexOf(current);
  for (const item of ui.steps.querySelectorAll("li")) {
    const i = STEPS.indexOf(item.dataset.step);
    const stateName = i < at ? "done" : i === at ? "current" : "upcoming";
    item.dataset.state = stateName;
    if (stateName === "current") item.setAttribute("aria-current", "step");
    else item.removeAttribute("aria-current");
    item.querySelector(".qm-step-num").textContent = stateName === "done" ? "✓" : String(i + 1);
    item.querySelector(".qm-step-state").textContent = stateName === "done" ? " (done)" : stateName === "current" ? " (current step)" : "";
  }
}

/** Show the examples only while nothing else is on the page; keep the step marker in sync. */
function updateWorkspace() {
  const proposalVisible = !ui.proposalCard.hidden;
  const resultsVisible = !ui.resultsCard.hidden;
  const clarifying = !ui.clarificationCard.hidden;
  show(ui.welcome, !state.busy && !proposalVisible && !resultsVisible && !clarifying);
  setStep(resultsVisible ? "results" : proposalVisible ? "review" : "ask");
}

function refreshProposalButtons(executing = false) {
  const proposal = state.proposal;
  const usable = Boolean(proposal?.token) && !isExpired(proposal);
  ui.approveButton.disabled = state.busy || !usable;
  ui.discardButton.disabled = state.busy || !proposal || proposal.executed;
  // Once the approval is used, expired or refused there is nothing left to approve.
  const finished = Boolean(proposal) && !proposal.token && !executing;
  show(ui.approveButton, !finished);
  show(ui.discardButton, !finished);
  show(ui.approveBar, !finished); // nothing left to approve: the badge shows the outcome
  setButtonBusy(ui.approveButton, executing, "Running…");
}

// --------------------------------------------------------------------------
// Asking a question
// --------------------------------------------------------------------------

function readLimit() {
  const raw = ui.rowLimit.value.trim();
  if (!/^\d+$/.test(raw)) return null;
  const limit = Number(raw);
  return limit >= LIMIT_MIN && limit <= LIMIT_MAX ? limit : null;
}

function checkQuestion(question) {
  if (question.length < QUESTION_MIN) return `Please enter at least ${QUESTION_MIN} characters.`;
  if (question.length > QUESTION_MAX) return `Please keep your question under ${QUESTION_MAX} characters.`;
  return null;
}

async function submitQuestion(rawQuestion) {
  if (state.busy) return;
  const question = rawQuestion.trim();
  const problem = checkQuestion(question);
  const limit = readLimit();
  if (problem || limit === null) {
    setStatus("warning", "Please check your input", problem ?? `Max rows must be a whole number from ${LIMIT_MIN} to ${LIMIT_MAX}.`);
    (problem ? ui.question : ui.rowLimit).focus();
    return;
  }

  ui.question.value = question;
  updateCount();
  state.lastQuestion = question;
  clearProposal();
  show(ui.clarificationCard, false);
  show(ui.resultsCard, false);
  showGenerationStatus("processing");

  const controller = new AbortController();
  state.proposalAbort = controller;
  setBusy(true, "proposal");
  try {
    const proposal = await requestProposal(question, limit, { signal: controller.signal, onStatus: showGenerationStatus });
    if (proposal.status === "clarification_required") {
      showClarification(question, proposal);
    } else {
      showProposal(question, proposal);
    }
  } catch (error) {
    if (error?.name === "AbortError") {
      setStatus("info", "Cancelled", "No query was generated.");
    } else {
      history.add({ question, outcome: "error", detail: describeError(error).title });
      showError(error, "proposal");
    }
  } finally {
    state.proposalAbort = null;
    setBusy(false);
    renderHistory();
  }
}

const GENERATION_STATUS = {
  pending: ["Your question is in the queue…", "Other questions are being answered first. This page updates by itself."],
  processing: ["Generating a SQL query…", "The language model is drafting a query. The server will check it before you see it."],
};

/** Update the message only when it changes, so screen readers do not repeat it at every poll. */
function showGenerationStatus(status) {
  const [title, message] = GENERATION_STATUS[status];
  if (ui.status.querySelector(".fw-semibold")?.textContent !== title) setStatus("info", title, message);
}

function showClarification(question, proposal) {
  setStatus(null);
  history.add({ question, outcome: "clarification", detail: "Needed more detail" });
  ui.clarificationQuestion.textContent = proposal.clarificationQuestion;
  ui.clarificationExplanation.textContent = proposal.explanation;
  ui.revisedQuestion.value = question;
  show(ui.clarificationCard, true);
  updateWorkspace();
  ui.revisedQuestion.focus();
  ui.revisedQuestion.setSelectionRange(question.length, question.length);
}

function showProposal(question, proposal) {
  setStatus(null);
  const historyId = history.add({ question, outcome: "proposed", sql: proposal.sql, detail: "Awaiting approval" });
  state.proposal = {
    token: proposal.approvalToken,
    sql: proposal.sql,
    question,
    expiresAtMs: Date.parse(proposal.expiresAt),
    clockOffset: clockOffsetMs(proposal.serverDate, Date.now()),
    historyId,
    executed: false,
  };

  ui.proposalQuestion.textContent = question;
  ui.proposalExplanation.textContent = proposal.explanation;
  renderSql(ui.proposalSql, proposal.sql); // highlighted, character for character the approved SQL
  ui.proposalTables.replaceChildren(
    ...proposal.tables.map((table) => el("span", { className: "badge bg-body-secondary text-body border font-monospace", text: table })),
  );
  ui.proposalRowLimit.textContent = pluralize(proposal.rowLimit, "row");
  ui.proposalLimitNote.textContent = proposal.limitAdjusted
    ? `(QueryMind set the query's LIMIT to ${proposal.rowLimit})`
    : "";
  setProposalBadge("Awaiting approval", "text-bg-primary");
  show(ui.proposalCard, true);
  updateWorkspace();
  startCountdown();
  refreshProposalButtons();
  ui.proposalHeading.focus();
}

function setProposalBadge(text, className) {
  ui.proposalState.className = `badge ${className}`;
  ui.proposalState.textContent = text;
}

// --------------------------------------------------------------------------
// Approval expiry (the server decides; this only keeps the button honest)
// --------------------------------------------------------------------------

function remainingMs(proposal) {
  return approvalRemainingMs(proposal.expiresAtMs, Date.now(), proposal.clockOffset);
}

function isExpired(proposal) {
  return !proposal || !Number.isFinite(proposal.expiresAtMs) || remainingMs(proposal) <= 0;
}

function startCountdown() {
  stopCountdown();
  const tick = () => {
    const proposal = state.proposal;
    if (!proposal || proposal.executed) return stopCountdown();
    const left = formatRemaining(remainingMs(proposal));
    if (left) {
      ui.proposalExpiry.textContent = `Expires in ${left}`;
      return;
    }
    stopCountdown();
    proposal.token = null;
    ui.proposalExpiry.textContent = "Expired";
    setProposalBadge("Expired", "text-bg-secondary");
    history.update(proposal.historyId, { outcome: "discarded", detail: "Approval expired" });
    renderHistory();
    refreshProposalButtons();
    setStatus("warning", "Approval expired", "This proposal can no longer be run. Create a new proposal to try again.", {
      actions: [{ label: "Create a new proposal", primary: true, onClick: () => submitQuestion(proposal.question) }],
    });
  };
  tick();
  state.countdownTimer = window.setInterval(tick, 1000);
}

function stopCountdown() {
  if (state.countdownTimer !== null) window.clearInterval(state.countdownTimer);
  state.countdownTimer = null;
}

function clearProposal() {
  stopCountdown();
  const pending = state.proposal;
  if (pending?.token && !pending.executed) {
    history.update(pending.historyId, { outcome: "discarded", detail: "Replaced, not run" });
  }
  state.proposal = null;
  show(ui.proposalCard, false);
  ui.proposalSql.replaceChildren();
  updateWorkspace();
}

function discardProposal() {
  const proposal = state.proposal;
  if (!proposal || state.busy) return;
  if (proposal.token) history.update(proposal.historyId, { outcome: "discarded", detail: "Discarded, not run" });
  proposal.token = null;
  clearProposal();
  renderHistory();
  setStatus("info", "Proposal discarded", "Nothing was run. The unused approval expires on its own.");
  ui.question.focus();
}

// --------------------------------------------------------------------------
// Approving and running
// --------------------------------------------------------------------------

async function approveAndRun() {
  const proposal = state.proposal;
  if (state.busy || !proposal?.token || isExpired(proposal)) return;

  const token = proposal.token;
  proposal.token = null; // one-time: never sent twice unless it certainly did not arrive
  setStatus("info", "Running the approved query…", "Read-only, with the server's time and row limits.");
  setBusy(true, "execution");
  const started = performance.now();
  try {
    const result = await executeApproval(token);
    result.elapsedMs = performance.now() - started;
    proposal.executed = true;
    stopCountdown();
    ui.proposalExpiry.textContent = "Used";
    setProposalBadge("Executed", "text-bg-success");
    history.update(proposal.historyId, { outcome: "succeeded", detail: pluralize(result.rowCount, "row") });
    setStatus(null);
    showResults(result);
  } catch (error) {
    const info = describeError(error);
    if (error instanceof ApiError && EXECUTION_NOT_ATTEMPTED.has(error.code) && !isExpired(proposal)) {
      proposal.token = token; // the approval was not consumed; it may be retried
    } else {
      proposal.executed = true;
      stopCountdown();
      ui.proposalExpiry.textContent = "No longer usable";
      setProposalBadge("Not run", "text-bg-danger");
      history.update(proposal.historyId, { outcome: "failed", detail: info.title });
    }
    showError(error, "execution");
  } finally {
    setBusy(false);
    renderHistory();
  }
}

// --------------------------------------------------------------------------
// Results
// --------------------------------------------------------------------------

function showResults(result) {
  const { columns, rows, rowCount, rowLimit } = result;
  const kinds = inferColumnKinds(columns, rows);
  state.results = { columns, rows, kinds, rowCount, rowLimit, sort: { index: -1, direction: "none" } };

  const truncated = rowCount > 0 && rowCount >= rowLimit;
  const stats = [
    [pluralize(rowCount, "row"), "qm-stat-primary"],
    [`limit ${rowLimit}`, ""],
    [truncated ? "may be more rows" : "all matching rows", truncated ? "qm-stat-warning" : ""],
  ];
  if (Number.isFinite(result.elapsedMs)) stats.push([`response in ${(result.elapsedMs / 1000).toFixed(2)} s`, ""]);
  stats.push([`ran at ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`, ""]);
  ui.resultsSummary.replaceChildren(...stats.map(([text, className]) => el("li", { className: `qm-stat ${className}`.trim(), text })));
  ui.resultsTruncated.textContent = truncated
    ? `Showing the first ${pluralize(rowLimit, "row")}, the row limit for this query. There may be more matching rows.`
    : "";
  show(ui.resultsTruncated, truncated);
  ui.sortStatus.textContent = "";

  renderResultsTable();
  show(ui.resultsEmpty, rows.length === 0);
  show(ui.resultsTableWrap, rows.length > 0);
  ui.downloadCsv.disabled = rows.length === 0;
  show(ui.downloadCsv, rows.length > 0);
  // renderChart clears the previous chart and draws one only when the result suits it.
  ui.chartPanel.replaceChildren();
  show(ui.chartPanel, renderChart(ui.chartPanel, { columns, rows, kinds }));
  show(ui.resultsCard, true);
  updateWorkspace();
  ui.resultsHeading.focus();
}

const SORT_LABELS = { ascending: "ascending", descending: "descending", none: "not sorted" };

/** Header buttons that sort, and the body in the chosen order. The chart keeps the server's order. */
function renderResultsTable() {
  const { columns, rows, kinds, sort } = state.results;
  ui.resultsHead.replaceChildren(
    el("th", { className: "qm-rownum", text: "#", attrs: { scope: "col" } }),
    ...columns.map((name, i) => {
      const direction = sort.index === i ? sort.direction : "none";
      const indicator = { ascending: "▲", descending: "▼", none: "↕" }[direction];
      const button = el("button", {
        className: `qm-sort-button${direction === "none" ? "" : " qm-sorted"}`,
        attrs: { type: "button", title: `Sort by ${name}` },
      }, [
        el("span", { className: "qm-col-name", text: name }),
        el("span", { className: "qm-sort-indicator", text: indicator, attrs: { "aria-hidden": "true" } }),
      ]);
      button.addEventListener("click", () => sortBy(i));
      const th = el("th", { className: isNumericKind(kinds[i]) ? "text-end" : "", attrs: { scope: "col" } }, [button]);
      if (direction !== "none") th.setAttribute("aria-sort", direction);
      return th;
    }),
  );
  const ordered = sortRows(rows, sort.index, sort.direction, kinds[sort.index]);
  const fragment = document.createDocumentFragment();
  ordered.forEach((row, rowIndex) => {
    const tr = el("tr", {}, [el("td", { className: "qm-rownum", text: String(rowIndex + 1) })]);
    columns.forEach((_, i) => {
      const cell = formatCell(row[i], kinds[i]);
      const td = el("td", { className: cell.className, text: cell.text });
      if (cell.title) td.title = cell.title;
      tr.append(td);
    });
    fragment.append(tr);
  });
  ui.resultsBody.replaceChildren(fragment);
}

function sortBy(index) {
  const results = state.results;
  if (!results) return;
  const direction = nextSortDirection(results.sort.index === index ? results.sort.direction : "none");
  results.sort = { index: direction === "none" ? -1 : index, direction };
  renderResultsTable();
  // Keep keyboard focus on the same header after the header row is rebuilt.
  ui.resultsHead.querySelectorAll(".qm-sort-button")[index]?.focus();
  ui.sortStatus.textContent = direction === "none"
    ? "Rows are in their original order."
    : `Sorted by ${results.columns[index]}, ${SORT_LABELS[direction]}.`;
}

/** The rows as CSV, in the order shown, downloaded from memory (no request is made). */
function downloadCsv() {
  const results = state.results;
  if (!results || results.rows.length === 0) return;
  const { columns, rows, kinds, sort } = results;
  const csv = toCsv(columns, sortRows(rows, sort.index, sort.direction, kinds[sort.index]));
  const url = URL.createObjectURL(new Blob(["\uFEFF", csv], { type: "text/csv;charset=utf-8" }));
  const link = el("a", { attrs: { href: url, download: csvFileName() } });
  link.hidden = true;
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// --------------------------------------------------------------------------
// Errors
// --------------------------------------------------------------------------

function showError(error, context) {
  if (!(error instanceof ApiError)) console.error(error); // a bug in this page, not a server error
  const info = describeError(error);
  if (context === "session") {
    setStatus("error", info.title, info.message);
    return;
  }
  const actions = [];
  const question = state.proposal?.question ?? state.lastQuestion;
  if (info.action === "retry" && context === "execution" && state.proposal?.token) {
    actions.push({ label: "Try again", primary: true, onClick: approveAndRun });
  } else if (info.action === "retry" || info.action === "new_proposal") {
    const label = context === "execution" || info.action === "new_proposal" ? "Create a new proposal" : "Try again";
    actions.push({ label, primary: true, onClick: () => submitQuestion(question) });
  }
  if (info.action === "rephrase" || info.action === "new_proposal" || info.action === "retry") {
    actions.push({ label: "Edit question", onClick: () => { ui.question.focus(); ui.question.select(); } });
  }
  setStatus("error", info.title, info.message, { fields: info.fields, actions });
}

// --------------------------------------------------------------------------
// History (this tab only)
// --------------------------------------------------------------------------

const OUTCOME_BADGES = {
  clarification: ["Clarify", "text-bg-warning"],
  proposed: ["Proposed", "text-bg-primary"],
  succeeded: ["Ran", "text-bg-success"],
  failed: ["Failed", "text-bg-danger"],
  discarded: ["Not run", "text-bg-secondary"],
  error: ["Error", "text-bg-danger"],
};

function renderHistory() {
  const entries = history.list();
  show(ui.historyEmpty, entries.length === 0);
  ui.historyClear.disabled = entries.length === 0;
  ui.historyList.replaceChildren(...entries.map((entry) => {
    const [label, badgeClass] = OUTCOME_BADGES[entry.outcome];
    const item = el("li", { className: "list-group-item" });
    const top = el("div", { className: "d-flex align-items-start gap-2" }, [
      el("span", { className: `badge ${badgeClass} mt-1`, text: label }),
      el("span", { className: "qm-question small flex-grow-1", text: entry.question }),
    ]);
    const meta = el("div", { className: "d-flex align-items-center gap-2 mt-1 small text-body-secondary" }, [
      el("span", { text: entry.at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) }),
      el("span", { className: "me-auto qm-question", text: entry.detail }),
    ]);
    const reuse = el("button", { className: "btn btn-sm btn-link p-0 text-nowrap", text: "Ask again", attrs: { type: "button" } });
    reuse.disabled = state.busy;
    reuse.addEventListener("click", () => {
      ui.question.value = entry.question;
      updateCount();
      ui.question.focus();
    });
    meta.append(reuse);
    item.append(top, meta);
    if (entry.sql) {
      item.append(el("details", { className: "mt-1" }, [
        el("summary", { className: "small text-body-secondary", text: "SQL" }),
        el("pre", { className: "mb-0 mt-1 p-2 bg-body-tertiary rounded" }, [el("code", { text: entry.sql })]),
      ]));
    }
    return item;
  }));
}

// --------------------------------------------------------------------------
// Wiring
// --------------------------------------------------------------------------

function updateCount() {
  ui.questionCount.textContent = `${ui.question.value.length} / ${QUESTION_MAX}`;
}

function applyColorScheme() {
  const dark = window.matchMedia("(prefers-color-scheme: dark)");
  const apply = () => document.documentElement.setAttribute("data-bs-theme", dark.matches ? "dark" : "light");
  apply();
  dark.addEventListener("change", apply);
}

async function copySql() {
  const sql = state.proposal?.sql;
  if (!sql) return;
  try {
    await navigator.clipboard.writeText(sql);
    ui.copySql.textContent = "Copied ✓";
    ui.copyStatus.textContent = "SQL copied to the clipboard.";
  } catch {
    // No clipboard access: select the SQL so the user can copy it themselves.
    window.getSelection()?.selectAllChildren(ui.proposalSql);
    ui.copySql.textContent = "Press Ctrl+C";
    ui.copyStatus.textContent = "Could not copy automatically. The SQL is selected; press Ctrl+C (⌘+C on Mac) to copy it.";
  }
  window.clearTimeout(copySql.timer);
  copySql.timer = window.setTimeout(() => {
    ui.copySql.textContent = "Copy SQL";
    ui.copyStatus.textContent = "";
  }, 2500);
}

// --------------------------------------------------------------------------
// Session
// --------------------------------------------------------------------------

function goToLogin() {
  // Drop everything this page holds for the session before leaving.
  if (state.proposal) state.proposal.token = null;
  state.proposalAbort?.abort();
  window.location.replace(LOGIN_PATH);
}

async function signOut() {
  ui.logoutButton.disabled = true;
  try {
    await logout();
    goToLogin();
  } catch (error) {
    ui.logoutButton.disabled = false;
    showError(error, "session");
  }
}

async function loadSession() {
  try {
    const session = await getSession();
    ui.userEmail.textContent = session.user.email;
    show(ui.userArea, true);
    return true;
  } catch (error) {
    if (!(error instanceof ApiError && error.status === 401)) showError(error, "session");
    return false;
  }
}

async function init() {
  applyColorScheme();
  setUnauthenticatedHandler(goToLogin);
  ui.logoutButton.addEventListener("click", signOut);
  ui.askForm.addEventListener("submit", (event) => {
    event.preventDefault();
    submitQuestion(ui.question.value);
  });
  ui.question.addEventListener("input", updateCount);
  ui.question.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      submitQuestion(ui.question.value);
    }
  });
  ui.cancelButton.addEventListener("click", () => state.proposalAbort?.abort());
  for (const button of document.querySelectorAll(".qm-example")) {
    button.addEventListener("click", () => {
      ui.question.value = button.textContent.trim();
      updateCount();
      ui.question.focus();
    });
  }

  ui.clarificationForm.addEventListener("submit", (event) => {
    event.preventDefault();
    submitQuestion(ui.revisedQuestion.value);
  });
  ui.clarificationDismiss.addEventListener("click", () => {
    show(ui.clarificationCard, false);
    updateWorkspace();
    ui.question.focus();
  });

  ui.approveButton.addEventListener("click", approveAndRun);
  ui.discardButton.addEventListener("click", discardProposal);
  ui.copySql.addEventListener("click", copySql);
  ui.downloadCsv.addEventListener("click", downloadCsv);
  ui.historyClear.addEventListener("click", () => {
    history.clear();
    renderHistory();
  });

  updateCount();
  renderHistory();
  updateWorkspace();
  if (await loadSession()) ui.question.focus();
}

init();
