import assert from "node:assert/strict";
import { test } from "node:test";

import {
  MAX_PIE_SLICES, MAX_SERIES, barLayout, chartPlan, chartSeries, chartValue, columnRole, describeChart, displayValue,
  formatPercent, formatTick, isIdentifierColumn, lineLayout, niceScale, pickLabelIndexes, pieLayout, prepareChartData,
  renderChart, suggestChart, truncateLabel,
} from "../../app/static/js/charts.js";
import { inferColumnKinds } from "../../app/static/js/format.js";

const plan = (columns, rows) => chartPlan(columns, inferColumnKinds(columns, rows), rows);
const data = (columns, rows, type) => {
  const p = plan(columns, rows);
  return prepareChartData(p, rows, type ?? p.types[0]);
};

function deepFreeze(value) {
  if (value && typeof value === "object") {
    Object.values(value).forEach(deepFreeze);
    Object.freeze(value);
  }
  return value;
}

// ------------------------------------------------------------ column roles

test("identifier columns are recognised and never metrics", () => {
  for (const name of ["id", "ID", "customer_id", "order_id", "Product ID", "id_customer", "orderId", "customerID", "uuid", "row_uuid"]) {
    assert.ok(isIdentifierColumn(name), name);
  }
  for (const name of ["paid", "valid", "revenue", "orders", "android_users", "idle_minutes", "width"]) {
    assert.ok(!isIdentifierColumn(name), name);
  }
  assert.equal(columnRole("customer_id", "number", [[1]], 0), "identifier");
  const rows = [[1, "Ann", "10.00"], [2, "Bo", "20.00"]];
  assert.deepEqual(plan(["customer_id", "name", "spent"], rows).valueColumns, ["spent"]);
  // A result whose only numbers are identifiers has nothing to chart.
  assert.equal(plan(["order_id", "status"], [[1, "paid"], [2, "shipped"]]), null);
});

test("whole numbers sent as strings (SUM of integers) are metrics; codes and periods are not", () => {
  const rows = [["Lamp", "120"], ["Desk", "45"]];
  assert.deepEqual(plan(["product", "units_sold"], rows).valueColumns, ["units_sold"]);
  assert.equal(columnRole("zip", "text", [["10001"], ["94105"]], 0), "category");
  assert.equal(columnRole("postal_code", "number", [[10001]], 0), "category");
  assert.equal(columnRole("year", "decimal", [["2025.0"]], 0), "ordinal");
  assert.equal(columnRole("order_month", "number", [[3]], 0), "ordinal");
  assert.equal(columnRole("days_to_ship", "number", [[3]], 0), "metric");
  // Leading zeros mean a code, not a number.
  assert.equal(columnRole("label", "text", [["02139"], ["10001"]], 0), "category");
  // A numbered period is a label when nothing better exists, never a metric.
  const byYear = plan(["year", "revenue"], [["2024", "10.50"], ["2025", "20.25"]]);
  assert.equal(byYear.labelColumn, "year");
  assert.deepEqual(byYear.valueColumns, ["revenue"]);
  assert.deepEqual(byYear.types, ["bar"]);
});

// ------------------------------------------------------------ suitability

test("categorical labels with numeric values give a bar chart", () => {
  const rows = [["Lamp", "10.50", 30], ["Desk", "99.00", 12]];
  const suggestion = suggestChart(["name", "revenue", "orders"], ["text", "decimal", "number"], rows);
  assert.equal(suggestion.type, "bar");
  assert.equal(suggestion.labelIndex, 0);
  assert.deepEqual(suggestion.valueIndexes, [1, 2]);
  assert.equal(suggestion.labelColumn, "name");
  assert.deepEqual(suggestion.valueColumns, ["revenue", "orders"]);
  assert.deepEqual(suggestion.types, ["bar"]); // two metrics: no pie
});

test("date labels give a line chart, sorted chronologically without touching the rows", () => {
  const rows = deepFreeze([["2026-03-01", "30.00"], ["2026-01-01", "10.00"], ["2026-02-01", "20.00"]]);
  const p = plan(["month", "revenue"], rows);
  assert.equal(p.labelKind, "time");
  assert.deepEqual(p.types, ["line", "bar"]);
  assert.deepEqual(p.rowIndexes, [1, 2, 0]);
  const d = prepareChartData(p, rows, "line");
  assert.deepEqual(d.points.map((pt) => pt.label), ["2026-01-01", "2026-02-01", "2026-03-01"]);
  assert.deepEqual(d.points.map((pt) => pt.values[0].text), ["10.00", "20.00", "30.00"]);
  assert.equal(rows[0][0], "2026-03-01"); // original order kept
  // The bar alternative uses the same chronological order.
  assert.deepEqual(prepareChartData(p, rows, "bar").points.map((pt) => pt.label), ["2026-01-01", "2026-02-01", "2026-03-01"]);
});

test("date-time labels: midnight values shown as dates, others to the minute; NULL times are left out and counted", () => {
  const midnight = [["2026-01-02T00:00:00+00:00", 1], ["2026-01-01T00:00:00+00:00", 2]];
  assert.deepEqual(data(["day", "n"], midnight).points.map((p) => p.label), ["2026-01-01", "2026-01-02"]);
  const rows = [["2026-01-01T10:30:00+00:00", 1], [null, 5], ["2026-01-01T09:15:00+00:00", 2]];
  const p = plan(["at", "n"], rows);
  assert.equal(p.droppedRows, 1);
  assert.deepEqual(prepareChartData(p, rows, "line").points.map((pt) => pt.label), ["2026-01-01 09:15", "2026-01-01 10:30"]);
  // Two timestamps that are the same instant are duplicates.
  assert.equal(plan(["at", "n"], [["2026-01-01T10:00:00+00:00", 1], ["2026-01-01T11:00:00+01:00", 2]]), null);
});

test("numeric series are limited to four, and the rest are counted", () => {
  const columns = ["region", "a", "b", "c", "d", "e", "f"];
  const rows = [["North", 1, 2, 3, 4, 5, 6], ["South", 6, 5, 4, 3, 2, 1]];
  const p = plan(columns, rows);
  assert.equal(MAX_SERIES, 4);
  assert.deepEqual(p.valueColumns, ["a", "b", "c", "d"]);
  assert.equal(p.omittedSeries, 2);
  assert.equal(data(columns, rows).series.length, 4);
});

test("series on a very different scale from the first are left out and named, not flattened", () => {
  const rows = [["Keyboard", "12450.50", "83", "9000.00"], ["Desk", "9800.00", "14", "7000.00"]];
  const p = plan(["product", "revenue", "units_sold", "cost"], rows);
  assert.deepEqual(p.valueColumns, ["revenue", "cost"]);
  assert.deepEqual(p.offScaleColumns, ["units_sold"]);
  assert.equal(p.omittedSeries, 0);
  // The first metric sets the scale, whichever is larger.
  assert.deepEqual(plan(["product", "units_sold", "revenue"], [["a", 5, "1000.00"], ["b", 8, "2000.00"]]).valueColumns, ["units_sold"]);
  // Zero series are always comparable.
  assert.deepEqual(plan(["product", "revenue", "refunds"], [["a", "100.00", 0], ["b", "200.00", 0]]).valueColumns, ["revenue", "refunds"]);
});

test("pie: one category and one non-negative metric, at most eight slices", () => {
  const rows = (n) => Array.from({ length: n }, (_, i) => [`cat ${i}`, String(i + 1)]);
  assert.equal(MAX_PIE_SLICES, 8);
  assert.deepEqual(plan(["category", "orders"], rows(8)).types, ["bar", "pie"]);
  assert.deepEqual(plan(["category", "orders"], rows(9)).types, ["bar"]);
  // Two metrics, or a time axis: no pie.
  assert.ok(!plan(["category", "a", "b"], [["x", 1, 2], ["y", 3, 4]]).types.includes("pie"));
  assert.ok(!plan(["day", "n"], [["2026-01-01", 1], ["2026-01-02", 2]]).types.includes("pie"));
});

test("pie: negative values, NULL values and a zero total rule it out", () => {
  assert.deepEqual(plan(["account", "balance"], [["a", "10.00"], ["b", "-5.00"]]).types, ["bar"]);
  assert.deepEqual(plan(["account", "balance"], [["a", "10.00"], ["b", null]]).types, ["bar"]);
  assert.deepEqual(plan(["status", "n"], [["open", 0], ["closed", 0]]).types, ["bar"]);
  // pieLayout itself refuses the same inputs.
  const zero = { type: "pie", series: ["n"], labelColumn: "s", points: [{ label: "a", values: [{ value: 0, text: "0" }] }, { label: "b", values: [{ value: 0, text: "0" }] }] };
  assert.equal(pieLayout(zero, 400), null);
  const negative = { ...zero, points: [{ label: "a", values: [{ value: 5, text: "5" }] }, { label: "b", values: [{ value: -1, text: "-1" }] }] };
  assert.equal(pieLayout(negative, 400), null);
});

test("a zero-total bar chart is still safe to draw", () => {
  const layout = barLayout(data(["status", "n"], [["open", 0], ["closed", 0]]), 500);
  assert.deepEqual([layout.scale.min, layout.scale.max], [0, 1]);
  assert.ok(layout.bars.every((bar) => bar.width === 0 && Number.isFinite(bar.x)));
});

test("NULL and malformed values: gaps, not invented numbers", () => {
  const rows = [["Lamp", "10.00"], ["Desk", null], ["Rug", "5.50"]];
  const d = data(["product", "revenue"], rows);
  assert.deepEqual(d.points.map((p) => p.values[0].value), [10, null, 5.5]);
  assert.equal(d.points[1].values[0].text, "NULL");
  assert.equal(barLayout(d, 500).bars.length, 2);
  // A column mixing numbers and other text is text, so it is not a metric.
  assert.equal(plan(["product", "revenue"], [["Lamp", "10.00"], ["Desk", "n/a"]]), null);
  // A metric with no values at all is not drawn.
  assert.equal(plan(["product", "revenue"], [["Lamp", null], ["Desk", null]]), null);
  assert.equal(chartValue("1e5"), null);
  assert.equal(chartValue(Number.NaN), null);
  assert.equal(chartValue(true), null);
  assert.equal(chartValue("12.50"), 12.5);
});

test("empty, single-row, oversized, duplicate-label and malformed results are not charted", () => {
  assert.equal(plan(["a", "n"], []), null);
  assert.equal(plan(["a", "n"], [["x", 1]]), null);
  assert.equal(plan(["a", "n"], Array.from({ length: 51 }, (_, i) => [String(i), i])), null);
  assert.equal(plan(["a", "b"], [["x", "y"], ["z", "w"]]), null); // no numbers
  assert.equal(plan(["n"], [[1], [2]]), null); // no labels
  assert.equal(plan(["flag", "n"], [[true, 1], [false, 2]]), null); // booleans are not labels
  // Several rows per label means more than one dimension: merging them would mislead.
  assert.equal(plan(["category", "year_label", "n"], [["a", "x", 1], ["a", "y", 2]]), null);
  assert.equal(chartPlan(["a", "n"], ["text", "number"], [["x", 1], ["y"]]), null);
  assert.equal(chartPlan(["a", "n"], ["text"], [["x", 1], ["y", 2]]), null);
  assert.equal(chartPlan(null, null, null), null);
  assert.equal(chartPlan([], [], [[], []]), null);
});

test("original rows are never modified and points are fresh objects", () => {
  const rows = deepFreeze([["Lamp", "10.50", 1], ["Desk", "2.25", 7], ["Rug", null, 3]]);
  const before = JSON.stringify(rows);
  const p = plan(["product", "revenue", "units"], rows);
  for (const type of p.types) {
    const d = prepareChartData(p, rows, type);
    barLayout(d, 600);
    assert.notEqual(d.points[0].values, rows[0]);
  }
  assert.equal(JSON.stringify(rows), before);
});

test("values keep their exact text; Number is used only for positions", () => {
  const d = data(["product", "revenue"], [["Lamp", "12345678901234567890.123456789"], ["Desk", "0.10"]]);
  assert.equal(d.points[0].values[0].text, "12,345,678,901,234,567,890.123456789");
  assert.equal(d.points[1].values[0].text, "0.10");
  assert.equal(displayValue(null), "NULL");
  assert.equal(displayValue(7), "7");
  const layout = barLayout(d, 600);
  assert.ok(layout.bars[0].title.endsWith("12,345,678,901,234,567,890.123456789"));
});

test("chartSeries keeps the original decimal text alongside the plotted value", () => {
  assert.deepEqual(chartSeries([["Lamp", "10.10"], [null, null]], 0, 1), [
    { label: "Lamp", value: 10.1, text: "10.10" },
    { label: "NULL", value: null, text: "NULL" },
  ]);
});

// ------------------------------------------------------------ scales and text

test("niceScale: round steps, always includes zero", () => {
  assert.deepEqual(niceScale(3, 97, 5), { min: 0, max: 100, step: 20, ticks: [0, 20, 40, 60, 80, 100] });
  assert.deepEqual(niceScale(-12, 30, 4), { min: -20, max: 40, step: 20, ticks: [-20, 0, 20, 40] });
  assert.deepEqual(niceScale(0, 0, 5), { min: 0, max: 1, step: 0.2, ticks: [0, 0.2, 0.4, 0.6, 0.8, 1] });
  assert.deepEqual(niceScale(-5, -5, 5).ticks, [-5, -4, -3, -2, -1, 0]);
  assert.deepEqual(niceScale(0.1, 0.3, 4).ticks, [0, 0.1, 0.2, 0.3]); // no 0.30000000000000004
  assert.equal(niceScale(Number.NaN, 1), null);
});

test("tick, percent and label text", () => {
  assert.equal(formatTick(2500, 500), "2,500");
  assert.equal(formatTick(0.25, 0.25), "0.25");
  assert.equal(formatTick(-0, 1), "0");
  assert.equal(formatTick(2500000, 500000), "2.5M");
  assert.equal(formatPercent(0.125), "12.5%");
  assert.equal(formatPercent(0.0004), "<0.1%");
  assert.equal(formatPercent(0), "0%");
  assert.equal(formatPercent(1), "100%");
  assert.equal(truncateLabel("Wireless keyboard", 8), "Wireles…");
  assert.equal(truncateLabel("Desk", 8), "Desk");
  assert.deepEqual(pickLabelIndexes(3, 600, 10), [0, 1, 2]);
  assert.deepEqual(pickLabelIndexes(40, 300, 10), [0, 20, 39]); // regular step, last always labelled
  assert.deepEqual(pickLabelIndexes(6, 344, 10), [0, 2, 5]); // a label next to the last one is dropped
});

// ------------------------------------------------------------ geometry

test("bar geometry: zero baseline, proportional lengths, negative bars to the left", () => {
  const d = data(["account", "balance"], [["a", "50"], ["b", "100"], ["c", "-50"]]);
  const layout = barLayout(d, 600);
  const [a, b, c] = layout.bars;
  assert.ok(layout.scale.min <= -50 && layout.scale.max >= 100 && layout.scale.ticks.includes(0));
  assert.ok(Math.abs(b.width - 2 * a.width) < 0.05);
  assert.equal(a.x, layout.zeroX);
  assert.ok(c.x < layout.zeroX && Math.abs(c.x + c.width - layout.zeroX) < 0.05);
  assert.ok(layout.bars.every((bar) => bar.x >= layout.plot.left && bar.x + bar.width <= layout.plot.right + 0.01));
  assert.equal(layout.labels.length, 3);
  assert.equal(layout.height, layout.plot.bottom + 28);
});

test("bar geometry: series in a group do not overlap, and long labels are shortened", () => {
  const d = data(["product", "revenue", "units"], [["An extremely long product name indeed", "10", 2], ["Desk", "20", 4]]);
  const layout = barLayout(d, 320);
  const [first, second] = layout.bars.filter((bar) => bar.point === 0);
  assert.ok(second.y >= first.y + first.height);
  assert.ok(layout.labels[0].text.endsWith("…"));
  assert.equal(layout.labels[0].full, "An extremely long product name indeed");
  assert.ok(layout.width >= 280);
});

test("line geometry: time-proportional x, NULL breaks the line, isolated points keep a marker", () => {
  const rows = [["2026-01-01", 10], ["2026-01-02", 20], ["2026-01-04", null], ["2026-01-05", 30], ["2026-01-11", 15], ["2026-01-12", 25]];
  const layout = lineLayout(data(["day", "n"], rows), 600);
  const [s] = layout.series;
  assert.equal(s.paths.length, 2); // [1, 2] and [5, 11, 12]
  assert.equal(s.markers.length, 5);
  const xs = s.markers.map((m) => m.x);
  // 1 day between the first two points, 6 days between 5th and 11th.
  assert.ok(Math.abs((xs[3] - xs[2]) / (xs[1] - xs[0]) - 6) < 0.01);
  assert.equal(xs[0], layout.plot.left);
  assert.equal(xs[4], layout.plot.right);
  const top = s.markers.find((m) => m.title.endsWith(": 30"));
  assert.ok(top.y < s.markers[0].y); // larger values are higher
  assert.ok(layout.yTicks.some((t) => t.text === "0"));
  // The first and last date labels, centred on the plot edges, fit inside the SVG.
  const halfLabel = (10 * 7) / 2;
  assert.ok(layout.plot.left >= halfLabel && layout.width - layout.plot.right >= halfLabel);
});

test("pie geometry: angles proportional to values, a single non-zero value is a full circle", () => {
  const layout = pieLayout(data(["status", "n"], [["a", 1], ["b", 1], ["c", 2]], "pie"), 400);
  assert.deepEqual(layout.slices.map((s) => s.percent), ["25%", "25%", "50%"]);
  assert.ok(Math.abs(layout.slices.reduce((sum, s) => sum + s.fraction, 0) - 1) < 1e-12);
  assert.match(layout.slices[0].path, /^M200 \d+(\.\d+)? L200 8 A\d+(\.\d+)? \d+(\.\d+)? 0 0 1 /); // starts at 12 o'clock
  assert.ok(layout.r > 0 && layout.cx === 200);

  const single = pieLayout(data(["status", "n"], [["a", 0], ["b", 7]], "pie"), 400);
  assert.equal(single.slices[0].empty, true);
  assert.equal(single.slices[0].path, null);
  assert.equal(single.slices[1].full, true);
  assert.equal(single.slices[1].percent, "100%");
});

test("descriptions name the chart, the columns and the extremes", () => {
  assert.equal(
    describeChart(data(["product", "revenue"], [["Lamp", "10.00"], ["Desk", "99.50"]])),
    "Bar chart of revenue by product, 2 categories. Highest: Desk (99.50). Lowest: Lamp (10.00).",
  );
  assert.equal(
    describeChart(data(["day", "a", "b"], [["2026-01-02", 1, 2], ["2026-01-01", 3, 4]])),
    "Line chart of a and b by day, 2 points from 2026-01-01 to 2026-01-02.",
  );
});

// ------------------------------------------------------------ rendering (minimal fake DOM)

class FakeNode {
  constructor(tag, namespace, doc) {
    this.tagName = tag;
    this.namespaceURI = namespace;
    this.ownerDocument = doc;
    this.attributes = new Map();
    this.children = [];
    this.listeners = {};
    this.text = "";
    this.clientWidth = 0;
  }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  getAttribute(name) { return this.attributes.get(name) ?? null; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  get firstChild() { return this.children[0] ?? null; }
  set textContent(value) { this.text = String(value); this.children = []; }
  get textContent() { return this.text + this.children.map((c) => c.textContent).join(""); }
  addEventListener(type, handler) { (this.listeners[type] ??= []).push(handler); }
  dispatch(type) { for (const handler of this.listeners[type] ?? []) handler(); }
  *walk() { yield this; for (const child of this.children) yield* child.walk(); }
  findAll(predicate) { return [...this.walk()].filter(predicate); }
}

function fakeContainer(width = 600) {
  const doc = {
    createElement: (tag) => new FakeNode(tag, "html", doc),
    createElementNS: (ns, tag) => new FakeNode(tag, ns, doc),
  };
  const container = new FakeNode("section", "html", doc);
  // Give every canvas a width, as a laid-out page would.
  const create = doc.createElement;
  doc.createElement = (tag) => Object.assign(create(tag), { clientWidth: width });
  return container;
}

const SVG_NS = "http://www.w3.org/2000/svg";

test("renderChart draws an accessible SVG with text nodes and no inline styles", () => {
  const container = fakeContainer();
  const rows = [["Lamp", "10.50", 30], ["Desk", "99.00", 12], ["Rug", null, 20]];
  const columns = ["product", "revenue", "units"];
  assert.equal(renderChart(container, { columns, rows, kinds: inferColumnKinds(columns, rows) }), true);

  const [chart] = container.findAll((n) => n.tagName === "svg" && n.getAttribute("role") === "img");
  assert.equal(chart.namespaceURI, SVG_NS);
  assert.match(chart.getAttribute("aria-label"), /^Bar chart of revenue and units by product, 3 categories\.$/);
  assert.equal(chart.children[0].tagName, "title");
  assert.match(chart.getAttribute("viewBox"), /^0 0 600 \d+$/);
  assert.equal(container.findAll((n) => n.tagName === "rect" && /qm-bar/.test(n.getAttribute("class"))).length, 5 + 2); // bars + legend swatches
  // Tooltips carry the exact text.
  assert.ok(container.findAll((n) => n.tagName === "title").some((t) => t.textContent === "Lamp, revenue: 10.50"));
  // Legend for two series; a note that the table has the exact values.
  assert.equal(container.findAll((n) => n.tagName === "li").length, 2);
  assert.ok(container.findAll((n) => n.tagName === "figcaption")[0].textContent.includes("exact values"));
  const offScale = fakeContainer();
  const mixed = [["Lamp", "10450.50", 3], ["Desk", "9800.00", 1]];
  renderChart(offScale, { columns, rows: mixed, kinds: inferColumnKinds(columns, mixed) });
  assert.match(offScale.findAll((n) => n.tagName === "figcaption")[0].textContent, /units is on a different scale and only in the table\./);
  // No style attributes anywhere, and no event-handler attributes.
  for (const node of container.walk()) {
    assert.ok(!node.attributes.has("style"), node.tagName);
    assert.ok(![...node.attributes.keys()].some((name) => name.startsWith("on")), node.tagName);
  }
  // Only one suitable type: no selector.
  assert.equal(container.findAll((n) => n.tagName === "input").length, 0);
});

test("renderChart offers a keyboard-usable type selector and redraws on change", () => {
  const container = fakeContainer(500);
  const rows = [["shipped", 5], ["pending", 3], ["cancelled", 1]];
  const columns = ["status", "orders"];
  renderChart(container, { columns, rows, kinds: inferColumnKinds(columns, rows) });
  const radios = container.findAll((n) => n.tagName === "input");
  assert.deepEqual(radios.map((r) => [r.getAttribute("type"), r.getAttribute("value"), r.checked]), [["radio", "bar", true], ["radio", "pie", false]]);
  const labels = container.findAll((n) => n.tagName === "label");
  assert.deepEqual(labels.map((l) => l.getAttribute("for")), radios.map((r) => r.getAttribute("id")));
  assert.equal(container.findAll((n) => n.tagName === "legend")[0].textContent, "Chart type");

  radios[1].checked = true;
  radios[1].dispatch("change");
  const chart = container.findAll((n) => n.getAttribute("role") === "img")[0];
  assert.match(chart.getAttribute("aria-label"), /^Pie chart of orders by status, 3 slices\./);
  assert.equal(container.findAll((n) => n.tagName === "path" && n.getAttribute("class") === "qm-slice").length, 3);
  assert.ok(container.findAll((n) => n.tagName === "li").some((li) => li.textContent === "shipped: 5 (55.6%)"));
});

test("renderChart returns false and leaves the container empty for unsuitable results", () => {
  const container = fakeContainer();
  container.append(new FakeNode("old", "html", null));
  const empty = renderChart(container, { columns: ["a", "n"], rows: [], kinds: ["empty", "empty"] });
  assert.equal(empty, false);
  assert.equal(container.children.length, 0); // the previous chart is cleared
  assert.equal(renderChart(container, { columns: ["id", "name"], rows: [[1, "a"], [2, "b"]], kinds: ["number", "text"] }), false);
  assert.equal(renderChart(container, undefined), false);
  assert.equal(renderChart(null, { columns: [], rows: [], kinds: [] }), false);
});
