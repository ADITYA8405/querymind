// Charts for query results, drawn as hand-written SVG.
//
// Three layers:
// 1. chartPlan(): decides whether a result can be charted honestly and how
//    (label column, metric columns, suitable chart types). Pure.
// 2. prepareChartData() and the *Layout() functions: data points and SVG
//    geometry. Pure, so they are tested without a browser (tests/js/charts.test.mjs).
// 3. renderChart(): builds the panel with document.createElementNS and
//    textContent only. No markup strings, no inline styles (the
//    Content-Security-Policy allows stylesheets from this server only): colours
//    and dash patterns come from classes in querymind.css.
//
// Values: decimals arrive as exact strings. They are converted to Number only
// to compute positions; every label and tooltip shows the original text. The
// result rows are never modified. The results table stays the exact,
// accessible view of the data; the chart is a visual aid next to it.

import { groupDigits, isDecimalString, isNumericKind } from "./format.js";

export const MIN_CHART_ROWS = 2;
export const MAX_CHART_ROWS = 50;
export const MAX_SERIES = 4;
export const MAX_PIE_SLICES = 8;
/** Series more than this many times larger or smaller than the first would be flattened: left out. */
export const MAX_SCALE_RATIO = 10;

const SVG_NS = "http://www.w3.org/2000/svg";
const CHAR_WIDTH = 7; // rough width of one 12px character, for fitting labels
const MIN_WIDTH = 280;
const MAX_WIDTH = 1200;
const DEFAULT_WIDTH = 640;
const PATTERNS = 4; // solid, diagonal, dots, cross: series differ by more than colour
const PALETTE = 8;

const CHART_NAMES = { bar: "Bar", line: "Line", pie: "Pie" };

// --------------------------------------------------------------------------
// Column roles
// --------------------------------------------------------------------------

const INTEGER_STRING_RE = /^-?(0|[1-9]\d*)$/;
// Numbers that name a period are positions on a time axis, not measurements.
const PERIOD_NAME_RE = /(^|[_\s])(year|isoyear|quarter|month|week|isoweek|day|weekday|dow|isodow|doy|hour|minute)([_\s]|$)/i;
// Numbers that are codes (postal codes, phone numbers) are labels, not measurements.
const CODE_NAME_RE = /(^|[_\s])(zip|zipcode|postal|postcode|phone|code|sku|isbn|ean|upc)([_\s]|$)/i;

/** True for identifier columns (id, customer_id, orderId, ...), which are never metrics. */
export function isIdentifierColumn(name) {
  const text = String(name ?? "").trim();
  return /^id$/i.test(text) || /[_\s-]id$/i.test(text) || /^id[_\s-]/i.test(text)
    || /[a-z0-9](Id|ID)$/.test(text) || /(^|[_\s])(uuid|guid)$/i.test(text);
}

/** A column of whole numbers sent as strings (SUM or COUNT of integers arrive as numeric). */
function isIntegerStringColumn(rows, index) {
  let seen = false;
  for (const row of rows) {
    const value = row[index];
    if (value === null || value === undefined) continue;
    if (typeof value !== "string" || !INTEGER_STRING_RE.test(value)) return false;
    seen = true;
  }
  return seen;
}

/**
 * What a column can be in a chart: "metric", "category" or "time" (a label),
 * "ordinal" (a numbered period, a label of last resort), "identifier", or null.
 */
export function columnRole(name, kind, rows, index) {
  if (isIdentifierColumn(name)) return "identifier";
  const numeric = isNumericKind(kind) || (kind === "text" && isIntegerStringColumn(rows, index));
  if (numeric) {
    if (PERIOD_NAME_RE.test(String(name))) return "ordinal";
    if (CODE_NAME_RE.test(String(name))) return "category";
    return "metric";
  }
  if (kind === "date" || kind === "datetime") return "time";
  if (kind === "text") return "category";
  return null; // boolean, json, empty
}

// --------------------------------------------------------------------------
// Values
// --------------------------------------------------------------------------

/** A value as a Number for drawing, or null when it cannot be drawn. */
export function chartValue(raw) {
  if (typeof raw === "number") return Number.isFinite(raw) ? raw : null;
  if (isDecimalString(raw)) {
    const value = Number(raw);
    return Number.isFinite(value) ? value : null;
  }
  return null;
}

/** A value as display text, keeping every digit of the original. */
export function displayValue(raw) {
  if (raw === null || raw === undefined) return "NULL";
  if (isDecimalString(raw)) return groupDigits(raw);
  return String(raw);
}

function labelText(raw) {
  return raw === null || raw === undefined ? "NULL" : String(raw);
}

function parseTime(raw) {
  if (typeof raw !== "string") return null;
  const time = Date.parse(raw);
  return Number.isFinite(time) ? time : null;
}

/**
 * Plot positions for one value column (kept for callers that need a single
 * series): the plotted Number next to the original text.
 */
export function chartSeries(rows, labelIndex, valueIndex) {
  return rows.map((row) => {
    const raw = row[valueIndex];
    const plotted = typeof raw === "number" ? raw : isDecimalString(raw) ? Number(raw) : null;
    return { label: row[labelIndex] === null ? "NULL" : String(row[labelIndex]), value: plotted, text: raw === null ? "NULL" : String(raw) };
  });
}

// --------------------------------------------------------------------------
// Suitability
// --------------------------------------------------------------------------

/**
 * How a result can be charted, or null when no chart would be honest:
 * {
 *   labelIndex, labelColumn, labelKind: "category" | "time" | "ordinal",
 *   valueIndexes, valueColumns,       // at most MAX_SERIES metrics
 *   omittedSeries,                    // metrics left out by the limit
 *   rowIndexes,                       // rows to draw, in drawing order
 *   droppedRows,                      // rows left out (time labels that are NULL)
 *   types,                            // suitable chart types, best first
 * }
 * Rules: 2 to 50 rows; a label column whose values are distinct (otherwise the
 * result has several dimensions and a chart would merge them); at least one
 * metric with a value; identifier columns are never metrics.
 */
export function chartPlan(columns, kinds, rows) {
  if (!Array.isArray(columns) || !Array.isArray(kinds) || !Array.isArray(rows)) return null;
  if (columns.length === 0 || kinds.length !== columns.length) return null;
  if (rows.length < MIN_CHART_ROWS || rows.length > MAX_CHART_ROWS) return null;
  if (!rows.every((row) => Array.isArray(row) && row.length === columns.length)) return null;

  const roles = columns.map((name, i) => columnRole(name, kinds[i], rows, i));
  let labelIndex = roles.findIndex((role) => role === "category" || role === "time");
  if (labelIndex === -1) labelIndex = roles.indexOf("ordinal");
  if (labelIndex === -1) return null;
  const labelKind = roles[labelIndex];

  let rowIndexes = rows.map((_, i) => i);
  if (labelKind === "time") {
    const times = new Map(rowIndexes.map((i) => [i, parseTime(rows[i][labelIndex])]));
    rowIndexes = rowIndexes.filter((i) => times.get(i) !== null).sort((a, b) => times.get(a) - times.get(b) || a - b);
    if (new Set(rowIndexes.map((i) => times.get(i))).size !== rowIndexes.length) return null;
  } else if (new Set(rowIndexes.map((i) => labelText(rows[i][labelIndex]))).size !== rowIndexes.length) {
    return null;
  }
  if (rowIndexes.length < MIN_CHART_ROWS) return null;

  const metrics = roles.flatMap((role, i) => (
    role === "metric" && i !== labelIndex && rowIndexes.some((r) => chartValue(rows[r][i]) !== null) ? [i] : []
  ));
  if (metrics.length === 0) return null;
  // One shared axis: a series on a very different scale (units next to revenue)
  // would be drawn as a flat line near zero. Keep those comparable to the first
  // metric; the others stay in the table and are named in the chart's note.
  const peak = (i) => Math.max(...rowIndexes.map((r) => Math.abs(chartValue(rows[r][i]) ?? 0)));
  const anchor = peak(metrics[0]);
  const comparable = metrics.filter((i) => {
    const p = peak(i);
    return anchor === 0 || p === 0 || (p * MAX_SCALE_RATIO >= anchor && p <= anchor * MAX_SCALE_RATIO);
  });
  const valueIndexes = comparable.slice(0, MAX_SERIES);

  const types = labelKind === "time" ? ["line", "bar"] : ["bar"];
  if (labelKind === "category" && metrics.length === 1 && rowIndexes.length <= MAX_PIE_SLICES) {
    const values = rowIndexes.map((r) => chartValue(rows[r][metrics[0]]));
    const total = values.reduce((sum, v) => sum + (v ?? 0), 0);
    if (values.every((v) => v !== null && v >= 0) && total > 0 && Number.isFinite(total)) types.push("pie");
  }

  return {
    labelIndex,
    labelColumn: columns[labelIndex],
    labelKind,
    valueIndexes,
    valueColumns: valueIndexes.map((i) => columns[i]),
    omittedSeries: comparable.length - valueIndexes.length,
    offScaleColumns: metrics.filter((i) => !comparable.includes(i)).map((i) => columns[i]),
    rowIndexes,
    droppedRows: rows.length - rowIndexes.length,
    types,
  };
}

/** The best chart for a result, or null: chartPlan() plus `type`. */
export function suggestChart(columns, kinds, rows) {
  const plan = chartPlan(columns, kinds, rows);
  return plan ? { type: plan.types[0], ...plan } : null;
}

function timeLabels(raws) {
  // Dates as given; date-times shortened to the minute, or to the day when all are midnight.
  const allMidnight = raws.every((raw) => /T00:00(:00(\.0+)?)?(Z|[+-]\d{2}:\d{2})?$/.test(raw));
  return raws.map((raw) => (raw.length <= 10 ? raw : allMidnight ? raw.slice(0, 10) : raw.slice(0, 16).replace("T", " ")));
}

/**
 * The points to draw for `type` (one of plan.types), built from fresh objects:
 * { type, labelColumn, labelKind, series: [name], points: [{ label, time, values: [{ value, text }] }], ... }
 */
export function prepareChartData(plan, rows, type) {
  if (!plan || !plan.types.includes(type)) return null;
  const raws = plan.rowIndexes.map((r) => rows[r][plan.labelIndex]);
  const labels = plan.labelKind === "time" ? timeLabels(raws) : raws.map(labelText);
  const points = plan.rowIndexes.map((r, n) => ({
    label: labels[n],
    time: plan.labelKind === "time" ? parseTime(raws[n]) : null,
    values: plan.valueIndexes.map((i) => ({ value: chartValue(rows[r][i]), text: displayValue(rows[r][i]) })),
  }));
  return {
    type,
    labelColumn: String(plan.labelColumn),
    labelKind: plan.labelKind,
    series: plan.valueColumns.map(String),
    points,
    omittedSeries: plan.omittedSeries,
    offScaleColumns: plan.offScaleColumns,
    droppedRows: plan.droppedRows,
  };
}

// --------------------------------------------------------------------------
// Scales and labels
// --------------------------------------------------------------------------

const clamp = (value, low, high) => Math.min(high, Math.max(low, value));
const round2 = (value) => Math.round(value * 100) / 100;
const clean = (value) => (Object.is(value, -0) ? 0 : Number.parseFloat(value.toPrecision(12)));

export function chartWidth(width) {
  return Number.isFinite(width) && width > 0 ? clamp(Math.round(width), MIN_WIDTH, MAX_WIDTH) : DEFAULT_WIDTH;
}

/**
 * A value axis covering [min, max] and zero, with round tick steps
 * (1, 2, 2.5 or 5 times a power of ten). All-zero data gets the axis [0, 1].
 */
export function niceScale(min, max, maxTicks = 5) {
  if (!Number.isFinite(min) || !Number.isFinite(max)) return null;
  let low = Math.min(min, max, 0);
  let high = Math.max(min, max, 0);
  if (low === high) high = low + 1;
  const rawStep = (high - low) / Math.max(1, maxTicks);
  const magnitude = 10 ** Math.floor(Math.log10(rawStep));
  const step = clean([1, 2, 2.5, 5, 10].map((m) => m * magnitude).find((s) => s >= rawStep * (1 - 1e-9)));
  low = clean(Math.floor(low / step + 1e-9) * step);
  high = clean(Math.ceil(high / step - 1e-9) * step);
  const count = Math.round((high - low) / step);
  const ticks = Array.from({ length: count + 1 }, (_, i) => clean(low + i * step));
  return { min: low, max: high, step, ticks };
}

function decimalsOf(step) {
  const text = String(clean(step));
  if (text.includes("e-")) return Number(text.split("e-")[1]);
  return text.includes(".") ? text.split(".")[1].length : 0;
}

/** Axis tick text: grouped digits, as many decimals as the step needs, compact from a million. */
export function formatTick(value, step) {
  const v = clean(value);
  if (Math.abs(v) >= 1e6) {
    const units = [[1e12, "T"], [1e9, "B"], [1e6, "M"]];
    const [size, suffix] = units.find(([s]) => Math.abs(v) >= s);
    return `${clean(v / size)}${suffix}`;
  }
  return groupDigits(v.toFixed(Math.min(decimalsOf(step), 10)));
}

/** Shorten a label to `maxChars` characters with an ellipsis. */
export function truncateLabel(text, maxChars) {
  const chars = Array.from(String(text));
  if (chars.length <= maxChars) return chars.join("");
  return chars.slice(0, Math.max(1, maxChars - 1)).join("") + "…";
}

/** Share of a total as text: "12.5%", "<0.1%" for tiny non-zero shares. */
export function formatPercent(fraction) {
  if (!(fraction > 0)) return "0%";
  const percent = fraction * 100;
  if (percent < 0.1) return "<0.1%";
  return `${clean(Number(percent.toFixed(1)))}%`;
}

function valueRange(data) {
  const values = data.points.flatMap((p) => p.values.map((v) => v.value)).filter((v) => v !== null);
  return values.length ? [Math.min(...values), Math.max(...values)] : null;
}

// --------------------------------------------------------------------------
// Geometry (pure): everything an SVG needs, in pixels of the given width
// --------------------------------------------------------------------------

/**
 * Horizontal bars, one group per label (labels stay readable on narrow
 * screens). Bars start at zero, so negative values extend to the left.
 */
export function barLayout(data, width) {
  const range = valueRange(data);
  if (!range) return null;
  const W = chartWidth(width);
  const seriesCount = data.series.length;
  const longest = Math.max(1, ...data.points.map((p) => Array.from(p.label).length));
  const left = round2(clamp(Math.min(W * 0.35, longest * CHAR_WIDTH + 14), 56, 220));
  const maxChars = Math.max(4, Math.floor((left - 14) / CHAR_WIDTH));
  const right = 28;
  const top = 8;
  const bottom = 28;
  const plotWidth = Math.max(80, W - left - right);
  const scale = niceScale(range[0], range[1], clamp(Math.floor(plotWidth / 70), 3, 6));
  const barHeight = seriesCount === 1 ? 20 : 12;
  const barGap = 2;
  const groupGap = 12;
  const groupHeight = seriesCount * barHeight + (seriesCount - 1) * barGap + groupGap;
  const plotBottom = top + data.points.length * groupHeight;
  const height = plotBottom + bottom;
  const x = (v) => round2(left + ((v - scale.min) / (scale.max - scale.min)) * plotWidth);
  const zeroX = x(0);

  const bars = [];
  const labels = data.points.map((point, p) => {
    const groupTop = top + p * groupHeight + groupGap / 2;
    point.values.forEach(({ value, text }, s) => {
      if (value === null) return;
      const end = x(value);
      bars.push({
        series: s, point: p,
        x: Math.min(end, zeroX), y: round2(groupTop + s * (barHeight + barGap)),
        width: round2(Math.max(Math.abs(end - zeroX), value === 0 ? 0 : 1)), height: barHeight,
        title: `${point.label}, ${data.series[s]}: ${text}`,
      });
    });
    const missing = point.values.flatMap((v, s) => (v.value === null ? [`${data.series[s]}: NULL`] : []));
    return {
      x: round2(left - 8), y: round2(groupTop + (groupHeight - groupGap) / 2),
      text: truncateLabel(point.label, maxChars), full: point.label,
      title: [point.label, ...missing].join(", "),
    };
  });
  const ticks = scale.ticks.map((t) => ({ x: x(t), y: plotBottom + 18, text: formatTick(t, scale.step) }));
  return { kind: "bar", width: W, height, plot: { left, top, right: left + plotWidth, bottom: plotBottom }, zeroX, bars, labels, ticks, scale };
}

/**
 * Which of `count` evenly spread points get an axis label, so labels of
 * `labelChars` characters do not overlap in `plotWidth` pixels. Always
 * includes the first and the last point.
 */
export function pickLabelIndexes(count, plotWidth, labelChars) {
  const fit = Math.max(2, Math.floor(plotWidth / (Math.max(1, labelChars) * CHAR_WIDTH + 16)));
  if (count <= fit) return Array.from({ length: count }, (_, i) => i);
  const step = Math.ceil((count - 1) / (fit - 1));
  const picked = [];
  for (let i = 0; i < count - 1; i += step) picked.push(i);
  // The last point always gets its label; drop the one before if they would crowd.
  if (count - 1 - picked[picked.length - 1] <= step / 2 && picked.length > 1) picked.pop();
  picked.push(count - 1);
  return picked;
}

/**
 * A line per series over a time axis (positions proportional to time). NULL
 * values break the line; an isolated point is drawn as its marker alone.
 */
export function lineLayout(data, width) {
  const range = valueRange(data);
  if (!range || data.points.some((p) => p.time === null)) return null;
  const W = chartWidth(width);
  const height = clamp(Math.round(W * 0.55), 220, 360);
  const top = 12;
  const bottom = 40;
  const halfLabel = (Math.max(...data.points.map((p) => p.label.length)) * CHAR_WIDTH) / 2;
  const right = round2(Math.max(20, halfLabel + 6)); // the last date label is centred on the right edge
  const plotHeight = height - top - bottom;
  const scale = niceScale(range[0], range[1], clamp(Math.floor(plotHeight / 45), 3, 6));
  const tickTexts = scale.ticks.map((t) => formatTick(t, scale.step));
  const left = round2(Math.max(40, halfLabel + 6, Math.max(...tickTexts.map((t) => t.length)) * CHAR_WIDTH + 14));
  const plotWidth = Math.max(80, W - left - right);
  const first = data.points[0].time;
  const last = data.points[data.points.length - 1].time;
  const x = (t) => round2(left + (last === first ? plotWidth / 2 : ((t - first) / (last - first)) * plotWidth));
  const y = (v) => round2(top + plotHeight - ((v - scale.min) / (scale.max - scale.min)) * plotHeight);

  const series = data.series.map((name, s) => {
    const segments = [];
    let current = [];
    const markers = [];
    data.points.forEach((point, p) => {
      const { value, text } = point.values[s];
      if (value === null) {
        if (current.length) segments.push(current);
        current = [];
        return;
      }
      const position = [x(point.time), y(value)];
      current.push(position);
      markers.push({ x: position[0], y: position[1], point: p, title: `${point.label}, ${name}: ${text}` });
    });
    if (current.length) segments.push(current);
    const paths = segments.filter((seg) => seg.length > 1)
      .map((seg) => seg.map(([px, py], i) => `${i ? "L" : "M"}${px} ${py}`).join(" "));
    return { series: s, name, paths, markers };
  });

  const xTicks = pickLabelIndexes(data.points.length, plotWidth, Math.max(...data.points.map((p) => p.label.length)))
    .map((i) => ({ x: x(data.points[i].time), y: top + plotHeight + 18, text: data.points[i].label }));
  const yTicks = scale.ticks.map((t, i) => ({ x: left - 8, y: y(t), text: tickTexts[i] }));
  return { kind: "line", width: W, height, plot: { left, top, right: left + plotWidth, bottom: top + plotHeight }, zeroY: y(0), series, xTicks, yTicks, scale };
}

function arcPoint(cx, cy, r, angle) {
  return [round2(cx + r * Math.cos(angle)), round2(cy + r * Math.sin(angle))];
}

/**
 * Pie slices, clockwise from 12 o'clock, for one non-negative series with a
 * positive total (anything else returns null: there is no honest pie).
 */
export function pieLayout(data, width) {
  if (data.series.length !== 1 || data.points.length > MAX_PIE_SLICES) return null;
  const values = data.points.map((p) => p.values[0].value);
  if (values.some((v) => v === null || v < 0)) return null;
  const total = values.reduce((sum, v) => sum + v, 0);
  if (!(total > 0) || !Number.isFinite(total)) return null;
  const W = chartWidth(width);
  const size = Math.min(W, 320);
  const cx = round2(W / 2);
  const cy = round2(size / 2);
  const r = round2(size / 2 - 8);
  let angle = -Math.PI / 2;
  const slices = data.points.map((point, i) => {
    const fraction = values[i] / total;
    const start = angle;
    const end = angle + fraction * 2 * Math.PI;
    angle = end;
    const full = fraction >= 1 - 1e-9;
    const [x0, y0] = arcPoint(cx, cy, r, start);
    const [x1, y1] = arcPoint(cx, cy, r, end);
    const largeArc = end - start > Math.PI ? 1 : 0;
    const [lx, ly] = arcPoint(cx, cy, r * 0.62, (start + end) / 2);
    return {
      index: i, label: point.label, text: point.values[0].text, fraction, percent: formatPercent(fraction),
      full, empty: fraction === 0,
      path: full || fraction === 0 ? null : `M${cx} ${cy} L${x0} ${y0} A${r} ${r} 0 ${largeArc} 1 ${x1} ${y1} Z`,
      labelX: lx, labelY: ly, showLabel: fraction >= 0.06,
      title: `${point.label}, ${data.series[0]}: ${point.values[0].text} (${formatPercent(fraction)})`,
    };
  });
  return { kind: "pie", width: W, height: size, cx, cy, r, total, slices };
}

/** One sentence for screen readers and the SVG <title>. */
export function describeChart(data) {
  const what = data.series.length === 1 ? data.series[0] : `${data.series.slice(0, -1).join(", ")} and ${data.series[data.series.length - 1]}`;
  const name = `${CHART_NAMES[data.type]} chart of ${what} by ${data.labelColumn}`;
  const n = data.points.length;
  if (data.type === "line") {
    return `${name}, ${n} points from ${data.points[0].label} to ${data.points[n - 1].label}.`;
  }
  if (data.series.length === 1) {
    const drawn = data.points.filter((p) => p.values[0].value !== null);
    if (drawn.length) {
      const high = drawn.reduce((a, b) => (b.values[0].value > a.values[0].value ? b : a));
      const low = drawn.reduce((a, b) => (b.values[0].value < a.values[0].value ? b : a));
      const unit = data.type === "pie" ? "slices" : "categories";
      return `${name}, ${n} ${unit}. Highest: ${high.label} (${high.values[0].text}). Lowest: ${low.label} (${low.values[0].text}).`;
    }
  }
  return `${name}, ${n} categories.`;
}

// --------------------------------------------------------------------------
// Rendering (DOM): text and attributes only
// --------------------------------------------------------------------------

let renderCount = 0;
const observers = new WeakMap(); // container -> ResizeObserver of its current chart

function svg(doc, tag, attrs = {}, children = []) {
  const node = doc.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value !== null && value !== undefined) node.setAttribute(name, String(value));
  }
  for (const child of children) node.append(child);
  return node;
}

function svgText(doc, attrs, text) {
  const node = svg(doc, "text", attrs);
  node.textContent = text;
  return node;
}

function svgTitle(doc, text) {
  const node = svg(doc, "title");
  node.textContent = text;
  return node;
}

function html(doc, tag, { className = "", text = null, attrs = {} } = {}, children = []) {
  const node = doc.createElement(tag);
  if (className) node.setAttribute("class", className);
  if (text !== null) node.textContent = text;
  for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, String(value));
  for (const child of children) node.append(child);
  return node;
}

function patternDefs(doc, uid, count) {
  const marks = [
    () => [],
    () => [svg(doc, "path", { d: "M-1 1 L1 -1 M0 8 L8 0 M7 9 L9 7", class: "qm-pattern-mark" })],
    () => [svg(doc, "circle", { cx: 2, cy: 2, r: 1.3, class: "qm-pattern-dot" }), svg(doc, "circle", { cx: 6, cy: 6, r: 1.3, class: "qm-pattern-dot" })],
    () => [svg(doc, "path", { d: "M0 4 L8 4 M4 0 L4 8", class: "qm-pattern-mark" })],
  ];
  return svg(doc, "defs", {}, Array.from({ length: count }, (_, i) => svg(doc, "pattern", {
    id: `${uid}-p${i}`, width: 8, height: 8, patternUnits: "userSpaceOnUse",
  }, [svg(doc, "rect", { width: 8, height: 8, class: `qm-fill-${i % PALETTE}` }), ...marks[i % PATTERNS]()])));
}

function marker(doc, shape, x, y, className) {
  const size = 4;
  if (shape === 0) return svg(doc, "circle", { cx: x, cy: y, r: size, class: className });
  if (shape === 1) return svg(doc, "rect", { x: round2(x - size), y: round2(y - size), width: size * 2, height: size * 2, class: className });
  const points = shape === 2
    ? [[x, y - size - 1], [x + size + 1, y + size], [x - size - 1, y + size]]
    : [[x, y - size - 1], [x + size + 1, y], [x, y + size + 1], [x - size - 1, y]];
  return svg(doc, "polygon", { points: points.map(([px, py]) => `${round2(px)},${round2(py)}`).join(" "), class: className });
}

function drawBar(doc, layout, uid) {
  const { plot } = layout;
  const parts = [];
  for (const tick of layout.ticks) {
    parts.push(svg(doc, "line", { x1: tick.x, x2: tick.x, y1: plot.top, y2: plot.bottom, class: "qm-grid" }));
    parts.push(svgText(doc, { x: tick.x, y: tick.y, "text-anchor": "middle", class: "qm-tick" }, tick.text));
  }
  parts.push(svg(doc, "line", { x1: layout.zeroX, x2: layout.zeroX, y1: plot.top, y2: plot.bottom, class: "qm-axis" }));
  for (const label of layout.labels) {
    parts.push(svgText(doc, { x: label.x, y: label.y, "text-anchor": "end", "dominant-baseline": "middle", class: "qm-tick" }, label.text));
    parts[parts.length - 1].append(svgTitle(doc, label.title));
  }
  for (const bar of layout.bars) {
    parts.push(svg(doc, "rect", {
      x: bar.x, y: bar.y, width: bar.width, height: bar.height, fill: `url(#${uid}-p${bar.series})`,
      class: `qm-bar qm-stroke-${bar.series}`,
    }, [svgTitle(doc, bar.title)]));
  }
  return parts;
}

function drawLine(doc, layout) {
  const { plot } = layout;
  const parts = [];
  for (const tick of layout.yTicks) {
    parts.push(svg(doc, "line", { x1: plot.left, x2: plot.right, y1: tick.y, y2: tick.y, class: "qm-grid" }));
    parts.push(svgText(doc, { x: tick.x, y: tick.y, "text-anchor": "end", "dominant-baseline": "middle", class: "qm-tick" }, tick.text));
  }
  parts.push(svg(doc, "line", { x1: plot.left, x2: plot.right, y1: layout.zeroY, y2: layout.zeroY, class: "qm-axis" }));
  for (const tick of layout.xTicks) {
    parts.push(svg(doc, "line", { x1: tick.x, x2: tick.x, y1: plot.bottom, y2: plot.bottom + 5, class: "qm-axis" }));
    parts.push(svgText(doc, { x: tick.x, y: tick.y, "text-anchor": "middle", class: "qm-tick" }, tick.text));
  }
  for (const series of layout.series) {
    for (const d of series.paths) {
      parts.push(svg(doc, "path", { d, class: `qm-line qm-stroke-${series.series} qm-dash-${series.series}` }));
    }
    for (const point of series.markers) {
      parts.push(svg(doc, "g", {}, [
        marker(doc, series.series, point.x, point.y, `qm-marker qm-fill-${series.series}`),
        svgTitle(doc, point.title),
      ]));
    }
  }
  return parts;
}

function drawPie(doc, layout, uid) {
  const parts = [];
  for (const slice of layout.slices) {
    if (slice.empty) continue;
    const attrs = { fill: `url(#${uid}-p${slice.index})`, class: "qm-slice" };
    const shape = slice.full
      ? svg(doc, "circle", { cx: layout.cx, cy: layout.cy, r: layout.r, ...attrs })
      : svg(doc, "path", { d: slice.path, ...attrs });
    shape.append(svgTitle(doc, slice.title));
    parts.push(shape);
  }
  for (const slice of layout.slices) {
    if (!slice.showLabel) continue;
    parts.push(svgText(doc, {
      x: slice.labelX, y: slice.labelY, "text-anchor": "middle", "dominant-baseline": "middle", class: "qm-slice-label",
    }, slice.percent));
  }
  return parts;
}

function legendSwatch(doc, type, index, uid) {
  const children = type === "line"
    ? [svg(doc, "line", { x1: 1, x2: 23, y1: 7, y2: 7, class: `qm-line qm-stroke-${index} qm-dash-${index}` }),
      marker(doc, index, 12, 7, `qm-marker qm-fill-${index}`)]
    : [svg(doc, "rect", { x: 1, y: 1, width: 22, height: 12, rx: 2, fill: `url(#${uid}-p${index})`, class: `qm-bar qm-stroke-${index}` })];
  return svg(doc, "svg", { width: 24, height: 14, viewBox: "0 0 24 14", "aria-hidden": "true", focusable: "false", class: "qm-swatch" }, children);
}

function buildLegend(doc, data, layout, uid) {
  let items = [];
  if (data.type === "pie") {
    items = layout.slices.map((slice) => [slice.index, `${slice.label}: ${slice.text} (${slice.percent})`]);
  } else if (data.series.length > 1) {
    items = data.series.map((name, i) => [i, name]);
  }
  if (!items.length) return null;
  return html(doc, "ul", { className: "qm-chart-legend list-unstyled small mb-0", attrs: { "aria-label": "Legend" } },
    items.map(([index, text]) => html(doc, "li", { className: "d-flex align-items-center gap-2" }, [
      legendSwatch(doc, data.type, index, uid),
      html(doc, "span", { className: "qm-legend-text", text }),
    ])));
}

/** The SVG and legend for `data` at `width`, or null when the layout is impossible. */
export function buildChart(doc, data, width) {
  const layout = data.type === "bar" ? barLayout(data, width) : data.type === "line" ? lineLayout(data, width) : pieLayout(data, width);
  if (!layout) return null;
  const uid = `qm-chart-${++renderCount}`;
  const summary = describeChart(data);
  const patterns = data.type === "pie" ? data.points.length : data.type === "bar" ? data.series.length : 0;
  const body = data.type === "bar" ? drawBar(doc, layout, uid) : data.type === "line" ? drawLine(doc, layout) : drawPie(doc, layout, uid);
  const title = svgTitle(doc, summary);
  title.setAttribute("id", `${uid}-title`);
  const chart = svg(doc, "svg", {
    viewBox: `0 0 ${layout.width} ${layout.height}`, width: layout.width, height: layout.height,
    role: "img", "aria-label": summary, class: `qm-chart-svg qm-chart-${data.type}`, preserveAspectRatio: "xMidYMin meet",
  }, [title, ...(patterns ? [patternDefs(doc, uid, patterns)] : []), ...body]);
  return { svg: chart, legend: buildLegend(doc, data, layout, uid), summary, layout };
}

function stopObserving(container) {
  observers.get(container)?.disconnect();
  observers.delete(container);
}

function notes(plan) {
  const lines = ["Drawn from the results above; the table shows the exact values."];
  if (plan.omittedSeries > 0) {
    lines.push(`Showing the first ${MAX_SERIES} numeric columns; ${plan.omittedSeries} more ${plan.omittedSeries === 1 ? "is" : "are"} only in the table.`);
  }
  if (plan.offScaleColumns.length > 0) {
    const names = plan.offScaleColumns.join(", ");
    lines.push(`${names} ${plan.offScaleColumns.length === 1 ? "is" : "are"} on a different scale and only in the table.`);
  }
  if (plan.droppedRows > 0) {
    lines.push(`${plan.droppedRows} ${plan.droppedRows === 1 ? "row has" : "rows have"} no ${plan.labelColumn} and ${plan.droppedRows === 1 ? "is" : "are"} not drawn.`);
  }
  return lines.join(" ");
}

/**
 * Draw the chart for `result` ({ columns, rows, kinds }) into `container`.
 * Returns true if a chart was drawn; false (container left empty) when the
 * result is not suitable. `options.type` picks one of the suitable types.
 */
export function renderChart(container, result, options = {}) {
  if (!container) return false;
  stopObserving(container);
  container.replaceChildren();
  const plan = chartPlan(result?.columns, result?.kinds, result?.rows);
  if (!plan) return false;
  const doc = container.ownerDocument ?? globalThis.document;
  const rows = result.rows;
  let type = plan.types.includes(options.type) ? options.type : plan.types[0];
  const id = `qm-chart-panel-${++renderCount}`;

  const heading = html(doc, "h3", { className: "h6 mb-0", text: "Chart", attrs: { id: `${id}-heading` } });
  const subtitle = html(doc, "p", { className: "qm-chart-subtitle small mb-0" });
  const header = html(doc, "div", { className: "d-flex flex-wrap align-items-center gap-2 mb-3" }, [
    html(doc, "div", { className: "me-auto" }, [heading, subtitle]),
  ]);

  if (plan.types.length > 1) {
    const group = html(doc, "div", { className: "btn-group btn-group-sm", attrs: { role: "group" } });
    for (const option of plan.types) {
      const inputId = `${id}-${option}`;
      const input = html(doc, "input", {
        className: "btn-check", attrs: { type: "radio", name: `${id}-type`, id: inputId, value: option, autocomplete: "off" },
      });
      input.checked = option === type;
      input.addEventListener("change", () => {
        if (!input.checked) return;
        type = option;
        draw();
      });
      group.append(input, html(doc, "label", { className: "btn btn-outline-light", text: CHART_NAMES[option], attrs: { for: inputId } }));
    }
    header.append(html(doc, "fieldset", { className: "qm-chart-types" }, [
      html(doc, "legend", { className: "visually-hidden", text: "Chart type" }), group,
    ]));
  }

  const canvas = html(doc, "div", { className: "qm-chart" });
  const legendSlot = html(doc, "div", { className: "qm-chart-legend-slot" });
  const caption = html(doc, "figcaption", { className: "qm-chart-note small mt-2 mb-0", text: notes(plan) });
  const figure = html(doc, "figure", { className: "mb-0", attrs: { "aria-labelledby": `${id}-heading` } }, [canvas, legendSlot, caption]);

  let drawnWidth = 0;
  function draw() {
    const data = prepareChartData(plan, rows, type);
    const width = chartWidth(canvas.clientWidth);
    const built = data && buildChart(doc, data, width);
    if (!built) return;
    drawnWidth = width;
    subtitle.textContent = `${data.series.join(", ")} by ${data.labelColumn}`;
    canvas.replaceChildren(built.svg);
    legendSlot.replaceChildren(...(built.legend ? [built.legend] : []));
  }

  container.replaceChildren(header, figure);
  draw();
  if (!canvas.firstChild) {
    container.replaceChildren();
    return false;
  }

  // Redraw at the real width once visible and whenever it changes noticeably,
  // so text stays at its normal size instead of being scaled with the SVG.
  if (typeof globalThis.ResizeObserver === "function") {
    let pending = false;
    const observer = new globalThis.ResizeObserver(() => {
      if (pending) return;
      pending = true;
      const run = () => {
        pending = false;
        const width = canvas.clientWidth;
        if (width > 0 && Math.abs(chartWidth(width) - drawnWidth) >= 8) draw();
      };
      if (typeof globalThis.requestAnimationFrame === "function") globalThis.requestAnimationFrame(run);
      else run();
    });
    observer.observe(canvas);
    observers.set(container, observer);
  }
  return true;
}
