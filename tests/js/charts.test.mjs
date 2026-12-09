import assert from "node:assert/strict";
import { test } from "node:test";

import { chartSeries, renderChart, suggestChart } from "../../app/static/js/charts.js";

test("suggests a bar chart for text labels and a line chart for dates", () => {
  const rows = [["Lamp", "10.50", 3], ["Desk", "99.00", 1]];
  assert.deepEqual(suggestChart(["name", "revenue", "orders"], ["text", "decimal", "number"], rows), {
    type: "bar", labelIndex: 0, valueIndexes: [1, 2], labelColumn: "name", valueColumns: ["revenue", "orders"],
  });
  assert.equal(suggestChart(["day", "n"], ["date", "number"], [["2026-01-01", 1], ["2026-01-02", 2]]).type, "line");
});

test("no suggestion without a label and a numeric column, or with too few/many rows", () => {
  assert.equal(suggestChart(["a", "b"], ["text", "text"], [["x", "y"], ["z", "w"]]), null);
  assert.equal(suggestChart(["n"], ["number"], [[1], [2]]), null);
  assert.equal(suggestChart(["a", "n"], ["text", "number"], [["x", 1]]), null);
  assert.equal(suggestChart(["a", "n"], ["text", "number"], Array.from({ length: 51 }, (_, i) => [String(i), i])), null);
});

test("series keep the original decimal text alongside the plotted value", () => {
  assert.deepEqual(chartSeries([["Lamp", "10.10"], [null, null]], 0, 1), [
    { label: "Lamp", value: 10.1, text: "10.10" },
    { label: "NULL", value: null, text: "NULL" },
  ]);
});

test("rendering is not implemented yet and draws nothing", () => {
  assert.equal(renderChart({}, { columns: [], rows: [], kinds: [] }), false);
});
