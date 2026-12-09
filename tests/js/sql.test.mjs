import assert from "node:assert/strict";
import { test } from "node:test";

import { TOKEN_TYPES, renderSql, tokenizeSql } from "../../app/static/js/sql.js";

const types = (sql) => tokenizeSql(sql).filter((t) => t.type !== "whitespace").map((t) => [t.type, t.text]);
const joined = (sql) => tokenizeSql(sql).map((t) => t.text).join("");

test("keywords, identifiers, functions, numbers and punctuation", () => {
  assert.deepEqual(types("SELECT count(*) AS n FROM orders o WHERE o.total >= 10.5 LIMIT 10"), [
    ["keyword", "SELECT"], ["function", "count"], ["punctuation", "("], ["operator", "*"], ["punctuation", ")"],
    ["keyword", "AS"], ["identifier", "n"], ["keyword", "FROM"], ["identifier", "orders"], ["identifier", "o"],
    ["keyword", "WHERE"], ["identifier", "o"], ["punctuation", "."], ["identifier", "total"], ["operator", ">="],
    ["number", "10.5"], ["keyword", "LIMIT"], ["number", "10"],
  ]);
  // Keywords in any case; words often used as column names are identifiers.
  assert.deepEqual(types("select date, year from t"), [
    ["keyword", "select"], ["identifier", "date"], ["punctuation", ","], ["identifier", "year"], ["keyword", "from"], ["identifier", "t"],
  ]);
  assert.deepEqual(types("1e5 .5 3. 0x1F 1_000 t1"), [
    ["number", "1e5"], ["number", ".5"], ["number", "3."], ["number", "0x1F"], ["number", "1_000"], ["identifier", "t1"],
  ]);
  assert.deepEqual(types("a::numeric || b <> c -> 'k'"), [
    ["identifier", "a"], ["operator", "::"], ["identifier", "numeric"], ["operator", "||"], ["identifier", "b"],
    ["operator", "<>"], ["identifier", "c"], ["operator", "->"], ["string", "'k'"],
  ]);
});

test("strings: doubled quotes, escape strings, dollar quoting; keywords inside strings stay strings", () => {
  assert.deepEqual(types("WHERE name = 'O''Brien -- not a comment'"), [
    ["keyword", "WHERE"], ["identifier", "name"], ["operator", "="], ["string", "'O''Brien -- not a comment'"],
  ]);
  assert.deepEqual(types("E'it\\'s' X'1F' $$a 'b' SELECT$$ $tag$x$$y$tag$"), [
    ["string", "E'it\\'s'"], ["string", "X'1F'"], ["string", "$$a 'b' SELECT$$"], ["string", "$tag$x$$y$tag$"],
  ]);
  assert.deepEqual(types('SELECT "Order Total", "a""b" FROM t WHERE x = $1'), [
    ["keyword", "SELECT"], ["quoted-identifier", '"Order Total"'], ["punctuation", ","], ["quoted-identifier", '"a""b"'],
    ["keyword", "FROM"], ["identifier", "t"], ["keyword", "WHERE"], ["identifier", "x"], ["operator", "="], ["parameter", "$1"],
  ]);
});

test("comments: line comments end at the newline, block comments nest", () => {
  assert.deepEqual(types("SELECT 1 -- 'quote' SELECT\nFROM t"), [
    ["keyword", "SELECT"], ["number", "1"], ["comment", "-- 'quote' SELECT"], ["keyword", "FROM"], ["identifier", "t"],
  ]);
  assert.deepEqual(types("/* a /* nested */ still comment */ SELECT"), [
    ["comment", "/* a /* nested */ still comment */"], ["keyword", "SELECT"],
  ]);
  assert.deepEqual(types("a - -1"), [["identifier", "a"], ["operator", "-"], ["operator", "-"], ["number", "1"]]);
});

test("unterminated and unusual input is still split without losing anything", () => {
  assert.deepEqual(types("SELECT 'open"), [["keyword", "SELECT"], ["string", "'open"]]);
  assert.deepEqual(types('SELECT "open'), [["keyword", "SELECT"], ["quoted-identifier", '"open']]);
  assert.deepEqual(types("SELECT /* open"), [["keyword", "SELECT"], ["comment", "/* open"]]);
  assert.deepEqual(types("$tag$ never closed"), [["string", "$tag$ never closed"]]);
  // Backticks are not SQL quotes; non-ASCII characters are identifier characters in PostgreSQL.
  assert.deepEqual(types("`x` § ☃"), [["other", "`"], ["identifier", "x"], ["other", "`"], ["identifier", "§"], ["identifier", "☃"]]);
  assert.deepEqual(tokenizeSql(""), []);
  assert.deepEqual(tokenizeSql(null), []);
  assert.deepEqual(tokenizeSql(42), []);
});

test("joining the tokens gives back the SQL exactly, for any input", () => {
  const samples = [
    "SELECT p.name, SUM(oi.quantity * oi.unit_price) AS revenue\nFROM products p\nJOIN order_items oi ON oi.product_id = p.id\nGROUP BY p.name\nORDER BY revenue DESC\nLIMIT 5",
    "  \t leading and trailing whitespace \r\n\r\n",
    "SELECT 'unterminated", "/* /* */", "E'\\", "$a$", "'''", '""""', "-- only a comment",
    "SELECT 'ünïcödé 😀', \"名前\" FROM t", "a\u0000b", "\uD800 lone surrogate",
  ];
  // Random strings over SQL-significant characters.
  const alphabet = ["S", "e", "'", '"', "$", "-", "/", "*", "\n", " ", "1", ".", "E", "x", "(", ")", "\\", "#", "😀"];
  let seed = 7;
  for (let n = 0; n < 500; n += 1) {
    let text = "";
    for (let k = 0; k < 30; k += 1) {
      seed = (seed * 1103515245 + 12345) % 2147483648;
      text += alphabet[seed % alphabet.length];
    }
    samples.push(text);
  }
  for (const sql of samples) {
    assert.equal(joined(sql), sql, JSON.stringify(sql));
    for (const token of tokenizeSql(sql)) {
      assert.ok(TOKEN_TYPES.includes(token.type), token.type);
      assert.ok(token.text.length > 0);
    }
  }
});

test("renderSql builds spans and text nodes only, with the exact text", () => {
  const nodes = [];
  const doc = {
    createElement: (tag) => ({ tag, className: "", textContent: "" }),
    createTextNode: (text) => ({ tag: "#text", textContent: text }),
  };
  const code = { ownerDocument: doc, replaceChildren: (...children) => nodes.push(...children) };
  const sql = "SELECT name -- <b>not markup</b>\nFROM t WHERE a = '<script>'";
  renderSql(code, sql);
  assert.equal(nodes.map((n) => n.textContent).join(""), sql);
  assert.ok(nodes.every((n) => n.tag === "span" || n.tag === "#text"));
  assert.deepEqual(nodes.filter((n) => n.tag === "span").map((n) => n.className).slice(0, 3), ["qm-sql-keyword", "qm-sql-identifier", "qm-sql-comment"]);
  assert.ok(nodes.some((n) => n.className === "qm-sql-string" && n.textContent === "'<script>'"));
});
