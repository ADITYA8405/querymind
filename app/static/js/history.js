// Query history for this browser tab only.
//
// The backend has no history endpoint, so nothing is persisted: entries live
// in memory and are gone on reload. Entries are built from a fixed list of
// fields, so approval tokens can never end up here.

const OUTCOMES = new Set(["clarification", "proposed", "succeeded", "failed", "discarded", "error"]);

export class SessionHistory {
  constructor(limit = 20) {
    this.limit = limit;
    this.entries = [];
    this.nextId = 1;
  }

  add({ question, outcome, sql = null, detail = "" }, now = new Date()) {
    const entry = { id: this.nextId++, question: String(question), outcome: "proposed", sql: null, detail: "", at: now };
    this.entries.unshift(entry);
    this.entries.length = Math.min(this.entries.length, this.limit);
    this.update(entry.id, { outcome, sql, detail });
    return entry.id;
  }

  update(id, { outcome, sql, detail } = {}) {
    const entry = this.entries.find((e) => e.id === id);
    if (!entry) return;
    if (outcome !== undefined) {
      if (!OUTCOMES.has(outcome)) throw new Error(`unknown outcome ${outcome}`);
      entry.outcome = outcome;
    }
    if (sql !== undefined) entry.sql = sql === null ? null : String(sql);
    if (detail !== undefined) entry.detail = String(detail);
  }

  list() {
    return this.entries.map((entry) => ({ ...entry }));
  }

  clear() {
    this.entries = [];
  }
}
