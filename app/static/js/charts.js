// Foundation for charts. Nothing is drawn yet.
//
// app.js calls renderChart(container, result) after every successful query;
// it currently returns false and the chart panel stays hidden. To add charts,
// implement renderChart (with inline SVG or a vendored library served from
// /static, so the Content-Security-Policy stays same-origin) using the pure
// helpers below. They are tested in tests/js/charts.test.mjs.

import { isDecimalString, isNumericKind } from "./format.js";

const MAX_CHART_ROWS = 50;

/**
 * A suggested chart for a result, or null when none fits:
 * { type: "bar" | "line", labelIndex, valueIndexes }.
 * A line chart for date/time labels, a bar chart for text labels.
 */
export function suggestChart(columns, kinds, rows) {
  if (rows.length < 2 || rows.length > MAX_CHART_ROWS) return null;
  const valueIndexes = kinds.flatMap((kind, i) => (isNumericKind(kind) ? [i] : []));
  const labelIndex = kinds.findIndex((kind) => kind === "text" || kind === "date" || kind === "datetime");
  if (valueIndexes.length === 0 || labelIndex === -1) return null;
  const type = kinds[labelIndex] === "text" ? "bar" : "line";
  return { type, labelIndex, valueIndexes, labelColumn: columns[labelIndex], valueColumns: valueIndexes.map((i) => columns[i]) };
}

/**
 * Plot positions for one value column. Converting a decimal string to a
 * Number is acceptable only here, for drawing; labels and tooltips must keep
 * showing the original string (`text`).
 */
export function chartSeries(rows, labelIndex, valueIndex) {
  return rows.map((row) => {
    const raw = row[valueIndex];
    const plotted = typeof raw === "number" ? raw : isDecimalString(raw) ? Number(raw) : null;
    return { label: row[labelIndex] === null ? "NULL" : String(row[labelIndex]), value: plotted, text: raw === null ? "NULL" : String(raw) };
  });
}

/** Draw a chart into `container`; returns true if one was drawn. Not implemented yet. */
export function renderChart(container, result) {
  void container;
  void result;
  return false;
}
