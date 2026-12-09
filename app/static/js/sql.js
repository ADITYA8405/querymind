// SQL syntax highlighting for display only.
//
// tokenizeSql() splits SQL into tokens whose texts, joined, are exactly the
// input: nothing is added, removed or reformatted. The page shows the SQL the
// server approved, character for character; highlighting only wraps tokens in
// <span> elements built with textContent. The browser never edits, rewrites or
// sends SQL: execution uses the approval token alone.
//
// It is a highlighter, not a parser: malformed input (an unterminated string
// or comment) is still split losslessly, with the rest of the text in the open
// token.

export const TOKEN_TYPES = Object.freeze([
  "keyword", "function", "identifier", "quoted-identifier", "string", "number", "comment",
  "operator", "punctuation", "parameter", "whitespace", "other",
]);

// Reserved words and common clause words in PostgreSQL SELECT statements.
// Words often used as column names (date, year, time, ...) are left out, so
// such columns are not shown as keywords.
const KEYWORDS = new Set(`
  all and any array as asc asymmetric between both by case cast collate column constraint cross current_date
  current_time current_timestamp current_user default desc distinct do else end except exists extract false
  fetch filter first following for from full group grouping having ilike in inner interval intersect into is
  isnull join last lateral leading left like limit local localtime localtimestamp materialized natural not
  notnull null nulls offset on only or order outer over overlaps partition preceding range recursive right
  rollup row rows select session_user similar some symmetric table then ties to trailing true unbounded union
  unknown using values when where window with within without zone at cube sets
`.trim().split(/\s+/));

const WORD_RE = /[A-Za-z_\u0080-￿][A-Za-z0-9_$\u0080-￿]*/y;
const NUMBER_RE = /0[xX][0-9a-fA-F_]+|0[oO][0-7_]+|0[bB][01_]+|(?:\d+(?:_\d+)*(?:\.(?:\d+(?:_\d+)*)?)?|\.\d+(?:_\d+)*)(?:[eE][+-]?\d+)?/y;
const WHITESPACE_RE = /\s+/y;
const DOLLAR_TAG_RE = /\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$/y;
const PARAMETER_RE = /\$\d+/y;
const OPERATOR_RE = /::|<>|<=|>=|!=|\|\||->>|->|#>>|#>|@>|<@|&&|[-+*/%<>=~!@#^&|?]/y;
const PUNCTUATION = new Set(["(", ")", ",", ";", ".", "[", "]", ":"]);

function matchAt(re, text, index) {
  re.lastIndex = index;
  const match = re.exec(text);
  return match ? match[0] : null;
}

/** Index just past a quoted run starting at `start` (quote char `q`, doubled to escape). */
function endOfQuoted(text, start, q, backslashEscapes = false) {
  let i = start + 1;
  while (i < text.length) {
    const ch = text[i];
    if (backslashEscapes && ch === "\\") {
      i += 2;
      continue;
    }
    if (ch === q) {
      if (text[i + 1] === q) {
        i += 2;
        continue;
      }
      return i + 1;
    }
    i += 1;
  }
  return text.length; // unterminated: the rest belongs to this token
}

/** Index just past a block comment starting at `start`; PostgreSQL block comments nest. */
function endOfBlockComment(text, start) {
  let depth = 0;
  let i = start;
  while (i < text.length) {
    if (text.startsWith("/*", i)) {
      depth += 1;
      i += 2;
    } else if (text.startsWith("*/", i)) {
      depth -= 1;
      i += 2;
      if (depth === 0) return i;
    } else {
      i += 1;
    }
  }
  return text.length;
}

/**
 * Tokens of `sql`: [{ type, text }]. Joining every `text` gives back `sql`
 * exactly. Non-string input gives no tokens.
 */
export function tokenizeSql(sql) {
  if (typeof sql !== "string") return [];
  const tokens = [];
  const push = (type, text) => {
    const last = tokens[tokens.length - 1];
    if (last && last.type === type && (type === "whitespace" || type === "other")) last.text += text;
    else tokens.push({ type, text });
  };
  let i = 0;
  while (i < sql.length) {
    const ch = sql[i];
    let end = -1;
    let type = null;

    const space = matchAt(WHITESPACE_RE, sql, i);
    if (space) {
      push("whitespace", space);
      i += space.length;
      continue;
    }
    if (sql.startsWith("--", i)) {
      const newline = sql.indexOf("\n", i);
      end = newline === -1 ? sql.length : newline;
      type = "comment";
    } else if (sql.startsWith("/*", i)) {
      end = endOfBlockComment(sql, i);
      type = "comment";
    } else if (ch === "'") {
      end = endOfQuoted(sql, i, "'");
      type = "string";
    } else if ((ch === "E" || ch === "e") && sql[i + 1] === "'") {
      end = endOfQuoted(sql, i + 1, "'", true);
      type = "string";
    } else if ((ch === "B" || ch === "b" || ch === "X" || ch === "x" || ch === "N" || ch === "n") && sql[i + 1] === "'") {
      end = endOfQuoted(sql, i + 1, "'");
      type = "string";
    } else if (ch === '"') {
      end = endOfQuoted(sql, i, '"');
      type = "quoted-identifier";
    } else if (ch === "$") {
      const parameter = matchAt(PARAMETER_RE, sql, i);
      const tag = parameter ? null : matchAt(DOLLAR_TAG_RE, sql, i);
      if (parameter) {
        end = i + parameter.length;
        type = "parameter";
      } else if (tag) {
        const close = sql.indexOf(tag, i + tag.length);
        end = close === -1 ? sql.length : close + tag.length;
        type = "string";
      }
    }

    if (type === null) {
      const number = /[0-9.]/.test(ch) ? matchAt(NUMBER_RE, sql, i) : null;
      const word = number ? null : matchAt(WORD_RE, sql, i);
      if (number) {
        end = i + number.length;
        type = "number";
      } else if (word) {
        end = i + word.length;
        const lower = word.toLowerCase();
        const next = sql.slice(end).match(/^\s*\(/);
        type = KEYWORDS.has(lower) ? "keyword" : next ? "function" : "identifier";
      } else {
        const operator = matchAt(OPERATOR_RE, sql, i);
        if (operator) {
          end = i + operator.length;
          type = "operator";
        } else if (PUNCTUATION.has(ch)) {
          end = i + 1;
          type = "punctuation";
        } else {
          end = i + 1;
          type = "other";
        }
      }
    }
    push(type, sql.slice(i, end));
    i = end;
  }
  return tokens;
}

/**
 * Fill `code` (a <code> element) with highlighted SQL: one <span> per
 * non-whitespace token, whitespace as plain text nodes. Text only.
 */
export function renderSql(code, sql) {
  const doc = code.ownerDocument ?? globalThis.document;
  const nodes = tokenizeSql(sql).map(({ type, text }) => {
    if (type === "whitespace") return doc.createTextNode(text);
    const span = doc.createElement("span");
    span.className = `qm-sql-${type}`;
    span.textContent = text;
    return span;
  });
  code.replaceChildren(...nodes);
}
