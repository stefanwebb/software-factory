// Pipeline layout: a main row of columns along the `next` edges, the waiting and ended states in a row underneath,
// and every edge's path. Pure: no DOM, no window, no S.
"use strict";

const PIPE_NODE_W = 230;
const PIPE_HEAD_H = 30;      // a box's title
const PIPE_LINE_H = 18;      // each settings line
const PIPE_CONTROLS_H = 26;  // the empty footer kept for future controls
const PIPE_GAP_X = 70;       // the least room between columns; a longer label on a `next` edge widens its gap
const PIPE_GAP_Y = 14;       // between boxes stacked in a column
const PIPE_GROUP_PAD = 10;
const PIPE_GROUP_HEAD = 26;
const PIPE_LANE = 18;        // between the horizontal runs of loops (above the main row) and of edges between rows
const PIPE_CHAR_W = 6.2;     // a label character, roughly, at the canvas's font size
const PIPE_PAD = 16;
const PIPE_LINE_INSET = 27;  // a box's padding (11 + 11) and borders (4 + 1)
const PIPE_MONO_W = 7.25;    // a settings character: 12px monospace, rounded up so a full row never overflows
const PIPE_CONT_INDENT = 2;  // a continuation row's indent, in characters

// A model, then each model it falls back to: `fable → opus`.
const withFallbacks = (model, fallbacks) => (fallbacks && fallbacks.length ? [model, ...fallbacks].join(" → ") : model);

// A step's settings, one string per line of its box.
function pipelineLines(step) {
  if (step.kind === "start") return [`label: ${step.queue_label}`];
  if (step.kind === "reviewer") {
    if (step.off) return ["off"];
    // a reviewer's box is narrower than the others: its fallbacks go on a line of their own, to read more easily
    const entry = (text, fallbacks) => [text, ...(fallbacks && fallbacks.length ? [`→ ${fallbacks.join(" → ")}`] : [])];
    return [...step.by_risk.flatMap((r) => entry(`${r.risks.join(", ")}: ${r.model}`, r.fallback_models)),
      ...step.by_surface.flatMap((s) => entry(`+ ${s.surface} surface: ${s.model}`, s.fallback_models))];
  }
  if (step.id === "merging") {
    const reruns = step.ci_reruns === 1 ? "once" : `${step.ci_reruns} times`;
    const fixes = `up to ${step.fix_attempts} fix${step.fix_attempts === 1 ? "" : "es"}`;
    // with fallbacks, the fixes go on their own line, so the merger's models read as one setting
    const merger = step.fallback_models && step.fallback_models.length
      ? [`merger: ${withFallbacks(step.model, step.fallback_models)}`, fixes] : [`merger: ${step.model}, ${fixes}`];
    return [`merge method: ${step.merge_method}`, "one PR at a time, base merged in",
      step.ci_required ? `waits for the PR's checks (${step.ci_timeout}s)` : "PR checks not required",
      // its own line: appended to the one above, it would wrap mid-setting
      ...(step.ci_required && step.ci_reruns > 0 ? [`re-runs failed jobs ${reruns}`] : []),
      ...(step.fix_attempts ? merger : ["merger off"])];
  }
  const lines = [];
  if (step.model) lines.push(`model: ${withFallbacks(step.model, step.fallback_models)}`);
  if (step.id === "build") {
    lines.push("merges the base in first", `${step.protected_paths} protected, ${step.forbidden_paths} forbidden`);
  }
  if (step.escalate_paths !== undefined) lines.push(`escalate_paths ${step.escalate_paths ? "on" : "off"}`);
  if (step.label_name) lines.push(`label: ${step.label_name}`);
  if (step.depends) lines.push("back in the queue", `held by ${step.depends}`);
  return lines;
}

// How many settings characters fit on a row of a box `w` px wide.
const pipelineLineChars = (w) => Math.floor((w - PIPE_LINE_INSET) / PIPE_MONO_W);

// One setting split into rows: the first holds `chars` characters, each later one PIPE_CONT_INDENT fewer. A row
// breaks before the last ` → ` that fits, else after the last `, `, else at the last space, else hard at the budget.
function pipelineWrap(text, chars) {
  const rows = [];
  let rest = text;
  let budget = Math.max(1, chars);
  while (rest.length > budget) {
    const arrow = rest.lastIndexOf(" → ", budget);
    const comma = rest.lastIndexOf(", ", budget - 1);
    const space = rest.lastIndexOf(" ", budget);
    let row, next;
    if (arrow > 0) [row, next] = [rest.slice(0, arrow), rest.slice(arrow + 1)];
    else if (comma >= 0) [row, next] = [rest.slice(0, comma + 1), rest.slice(comma + 2)];
    else if (space > 0) [row, next] = [rest.slice(0, space), rest.slice(space + 1)];
    else [row, next] = [rest.slice(0, budget), rest.slice(budget)];
    rows.push(row);
    rest = next;
    budget = Math.max(1, chars - PIPE_CONT_INDENT);
  }
  rows.push(rest);
  return rows;
}

// A box's rows at `w` px wide: {text, title: the whole setting, cont: whether it continues the row above}.
function pipelineRows(step, w = PIPE_NODE_W) {
  return pipelineLines(step).flatMap((line) => pipelineWrap(line, pipelineLineChars(w))
    .map((text, i) => ({ text, title: line, cont: i > 0 })));
}

const pipelineBoxH = (step, w = PIPE_NODE_W) =>
  PIPE_HEAD_H + pipelineRows(step, w).length * PIPE_LINE_H + PIPE_CONTROLS_H;

// steps, groups, edges: as GET …/pipeline returns them. A group is one unit, and so is every step outside a group.
// Returns {units, members, paths, width, height}: units[id] and members[stepId] are boxes {x, y, w, h}
// (units also have col and row: "main" | "exit"), and paths[i] is edges[i]'s {d, lx, ly, anchor}.
function pipelineLayout(steps, groups, edges) {
  const unitOf = new Map();
  for (const g of groups) unitOf.set(g.id, g.id);
  for (const s of steps) unitOf.set(s.id, s.group || s.id);
  const order = [...groups.map((g) => g.id), ...steps.filter((s) => !s.group).map((s) => s.id)];
  const memberSteps = new Map(groups.map((g) => [g.id, steps.filter((s) => s.group === g.id)]));
  const memberW = PIPE_NODE_W - 2 * PIPE_GROUP_PAD;
  const sizeOf = (u) => {
    const members = memberSteps.get(u);
    if (!members) return pipelineBoxH(steps.find((s) => s.id === u));
    return PIPE_GROUP_HEAD + members.reduce((sum, m) => sum + pipelineBoxH(m, memberW) + PIPE_GAP_Y, 0) - PIPE_GAP_Y + PIPE_GROUP_PAD;
  };
  const ends = edges.map((e) => ({ e, a: unitOf.get(e.from), b: unitOf.get(e.to) }));

  // the main row: units touched by a `next` edge, each in the column of the longest `next` path to it
  const main = new Set();
  const prereqs = new Map();
  for (const { e, a, b } of ends) {
    if (e.kind !== "next") continue;
    main.add(a);
    main.add(b);
    if (!prereqs.has(b)) prereqs.set(b, []);
    prereqs.get(b).push(a);
  }
  const col = new Map();
  const visiting = new Set();
  const colOf = (u) => {
    if (col.has(u)) return col.get(u);
    if (visiting.has(u)) return 0;  // a cycle: count the unit reached again as a root
    visiting.add(u);
    let c = 0;
    for (const p of prereqs.get(u) || []) c = Math.max(c, colOf(p) + 1);
    visiting.delete(u);
    col.set(u, c);
    return c;
  };
  for (const u of order) if (main.has(u)) colOf(u);

  // the exit row: everything else, under the source of the first edge that reaches it
  const stacks = new Map();
  for (const u of order) {
    if (main.has(u)) continue;
    const first = ends.find(({ e, b }) => b === u && e.kind === "exit");
    const c = first && col.has(first.a) ? col.get(first.a) : 0;
    col.set(u, c);
    if (!stacks.has(c)) stacks.set(c, []);
    stacks.get(c).push(u);
  }

  const columns = Math.max(0, ...col.values()) + 1;
  // each gap between columns is wide enough for the labels of the `next` edges that cross it
  const gaps = Array(Math.max(0, columns - 1)).fill(PIPE_GAP_X);
  for (const { e, a, b } of ends) {
    if (e.kind !== "next" || col.get(b) !== col.get(a) + 1) continue;
    gaps[col.get(a)] = Math.max(gaps[col.get(a)], Math.ceil(e.label.length * PIPE_CHAR_W) + 24);
  }
  const xs = [PIPE_PAD];
  for (let c = 1; c < columns; c++) xs.push(xs[c - 1] + PIPE_NODE_W + gaps[c - 1]);

  // edges that turn back along the main row run above it, one lane each; edges between the rows run between them
  const rowOf = (u) => (main.has(u) ? "main" : "exit");
  const span = ({ a, b }) => col.get(a) - col.get(b);  // the shortest loop runs closest to the row
  const loops = ends.filter(({ a, b }) => rowOf(a) === "main" && rowOf(b) === "main" && col.get(b) <= col.get(a))
    .sort((p, q) => span(p) - span(q));
  const across = ends.filter(({ a, b }) => rowOf(a) !== rowOf(b));
  const mainH = Math.max(0, ...[...main].map(sizeOf));
  const mainTop = PIPE_PAD + (loops.length ? (loops.length + 1) * PIPE_LANE : 0);
  const mainMid = mainTop + mainH / 2;
  const exitTop = mainTop + mainH + (across.length + 1) * PIPE_LANE;

  const units = {};
  for (const u of main) {
    const h = sizeOf(u);
    units[u] = { col: col.get(u), row: "main", x: xs[col.get(u)], y: mainMid - h / 2, w: PIPE_NODE_W, h };
  }
  let bottom = main.size ? mainTop + mainH : PIPE_PAD;
  for (const [c, stack] of stacks) {
    let y = main.size ? exitTop : PIPE_PAD;
    stack.forEach((u, i) => {
      const h = sizeOf(u);
      units[u] = { col: c, row: "exit", stack: i, x: xs[c], y, w: PIPE_NODE_W, h };
      y += h + PIPE_GAP_Y;
    });
    bottom = Math.max(bottom, y - PIPE_GAP_Y);
  }
  const members = {};
  for (const [g, list] of memberSteps) {
    const frame = units[g];
    if (!frame) continue;
    let y = frame.y + PIPE_GROUP_HEAD;
    for (const m of list) {
      const h = pipelineBoxH(m, memberW);
      members[m.id] = { x: frame.x + PIPE_GROUP_PAD, y, w: memberW, h };
      y += h + PIPE_GAP_Y;
    }
  }

  // ports: each side of a box spreads the edges that leave or enter it
  const boxOf = (id) => members[id] || units[unitOf.get(id)];
  const sideOf = (u, other, end) => {
    if (rowOf(u) !== rowOf(other)) {
      if (units[u].stack) return "left";  // under another box in its stack: come in from the side
      return rowOf(u) === "main" ? "bottom" : "top";
    }
    if (loops.includes(end)) return "top";
    return end.a === u ? "right" : "left";
  };
  const ports = new Map();
  const portOf = (id, side) => {
    const key = `${id} ${side}`;
    if (!ports.has(key)) ports.set(key, []);
    return ports.get(key);
  };
  const plan = ends.map((end) => {
    const from = { id: end.e.from, side: sideOf(end.a, end.b, end) };
    const to = { id: end.e.to, side: sideOf(end.b, end.a, end) };
    portOf(from.id, from.side).push(end);
    portOf(to.id, to.side).push(end);
    return { end, from, to };
  });
  // along a side, order the edges by where their other end is, so they don't cross on the way
  const otherX = new Map();
  for (const { end, from, to } of plan) {
    const x = (p) => (p.side === "left" ? boxOf(p.id).x - PIPE_GAP_X / 2 : boxOf(p.id).x + boxOf(p.id).w / 2);
    otherX.set(end, { [from.id]: x(to), [to.id]: x(from) });
  }
  for (const [key, list] of ports) {
    const id = key.slice(0, key.lastIndexOf(" "));
    list.sort((p, q) => (loops.includes(p) ? -1 : 1) * (otherX.get(p)[id] - otherX.get(q)[id]));
  }
  const point = ({ id, side }, end) => {
    const box = boxOf(id);
    const list = portOf(id, side);
    const f = (list.indexOf(end) + 1) / (list.length + 1);
    if (side === "top") return [box.x + box.w * f, box.y];
    if (side === "bottom") return [box.x + box.w * f, box.y + box.h];
    if (side === "left") return [box.x, box.y + box.h * f];
    return [box.x + box.w, box.y + box.h * f];
  };

  const paths = plan.map(({ end, from, to }) => {
    const [x1, y1] = point(from, end);
    const [x2, y2] = point(to, end);
    if (loops.includes(end)) {
      const lane = mainTop - (loops.indexOf(end) + 1) * PIPE_LANE;
      return { d: `M${x1} ${y1}V${lane}H${x2}V${y2}`, lx: (x1 + x2) / 2, ly: lane - 4, anchor: "middle" };
    }
    if (across.includes(end)) {
      const lane = mainTop + mainH + (across.indexOf(end) + 1) * PIPE_LANE;
      if (to.side === "left" || from.side === "left") {
        // into (or out of) a stacked box's side, through the gap left of its column
        const [sx, sy, ex, ey] = to.side === "left" ? [x1, y1, x2, y2] : [x2, y2, x1, y1];
        const channel = ex - PIPE_GAP_X / 2 + (across.indexOf(end) % 3) * 8;
        const d = `M${sx} ${sy}V${lane}H${channel}V${ey}H${ex}`;
        return { d: to.side === "left" ? d : `M${ex} ${ey}H${channel}V${lane}H${sx}V${sy}`,
          lx: Math.min(sx, channel) + 4, ly: lane - 4, anchor: "start" };
      }
      return { d: `M${x1} ${y1}V${lane}H${x2}V${y2}`, lx: Math.min(x1, x2) + 4, ly: lane - 4, anchor: "start" };
    }
    if (y1 === y2) return { d: `M${x1} ${y1}H${x2}`, lx: (x1 + x2) / 2, ly: y1 - 6, anchor: "middle" };
    const mid = (x1 + x2) / 2;
    return { d: `M${x1} ${y1}C${mid} ${y1} ${mid} ${y2} ${x2} ${y2}`, lx: mid, ly: (y1 + y2) / 2 - 6, anchor: "middle" };
  });

  return {
    units,
    members,
    paths,
    width: columns && Object.keys(units).length ? xs[columns - 1] + PIPE_NODE_W + PIPE_PAD : 0,
    height: Object.keys(units).length ? bottom + PIPE_PAD : 0,
  };
}

// An edge's accessible name, "<from> to <to>: <label>": each end is a step's label, else a group's, else its id.
function pipelineEdgeName(edge, steps, groups) {
  const name = (id) => (steps.find((s) => s.id === id) || groups.find((g) => g.id === id) || { label: id }).label;
  return `${name(edge.from)} to ${name(edge.to)}: ${edge.label}`;
}

// ---- zoom: the view's scale, kept within PIPE_ZOOM_MIN..PIPE_ZOOM_MAX ----
const PIPE_ZOOM_MIN = 0.25;
const PIPE_ZOOM_MAX = 3;
const PIPE_ZOOM_STEP = 1.25;  // a click on Zoom in or Zoom out

const pipelineZoomClamp = (s) => Math.min(PIPE_ZOOM_MAX, Math.max(PIPE_ZOOM_MIN, s));

// The scale after a wheel event: continuous, about 20% a mouse notch (100px). A pinch arrives as ctrl+wheel with
// small deltas, so it counts for more. deltaMode 1 is lines, 2 pages.
function pipelineWheelScale(scale, deltaY, deltaMode, ctrlKey) {
  const px = deltaY * (deltaMode === 1 ? 16 : deltaMode === 2 ? 400 : 1);
  return pipelineZoomClamp(scale * Math.exp(-px * (ctrlKey ? 0.01 : 0.002)));
}

// The scroll offsets that keep the point (x, y), relative to the scroller's visible top-left, still while the scale
// goes from `scale` to `next`. (ox, oy) is where the scaled stage starts in the scroller's content.
function pipelineZoomScroll(scale, next, x, y, left, top, ox, oy) {
  if (next === scale) return { left, top };
  return { left: ox + (left + x - ox) * next / scale - x, top: oy + (top + y - oy) * next / scale - y };
}

if (typeof module === "object" && module.exports) module.exports = {
  pipelineLayout, pipelineLines, pipelineRows, pipelineWrap, pipelineEdgeName,
  PIPE_ZOOM_MIN, PIPE_ZOOM_MAX, PIPE_ZOOM_STEP, pipelineZoomClamp, pipelineWheelScale, pipelineZoomScroll,
};
