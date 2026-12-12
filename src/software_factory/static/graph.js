// Dependency graph layout: columns by depth, a strip for issues with no edges. Pure: no DOM, no window, no S.
"use strict";

const GRAPH_NODE_W = 230;
const GRAPH_NODE_H = 112;
const GRAPH_GAP_X = 72;
const GRAPH_GAP_Y = 20;
const GRAPH_PAD = 16;

// nodes: issue numbers; edges: [{issue, requires}], drawn from `requires` to `issue`.
function graphLayout(nodes, edges) {
  const prereqs = new Map();
  const linked = new Set();
  for (const e of edges) {
    linked.add(e.issue);
    linked.add(e.requires);
    if (!prereqs.has(e.issue)) prereqs.set(e.issue, []);
    prereqs.get(e.issue).push(e.requires);
  }
  const all = new Set([...nodes, ...linked]);

  const depth = new Map();
  const visiting = new Set();
  const depthOf = (n) => {
    if (depth.has(n)) return depth.get(n);
    if (visiting.has(n)) return 0;  // a cycle: count the node reached again as a root
    visiting.add(n);
    let d = 0;
    for (const p of prereqs.get(n) || []) d = Math.max(d, depthOf(p) + 1);
    visiting.delete(n);
    depth.set(n, d);
    return d;
  };

  const byNumber = (a, b) => a - b;
  const columns = [];
  for (const n of [...linked].sort(byNumber)) {
    const d = depthOf(n);
    while (columns.length <= d) columns.push([]);
    columns[d].push(n);
  }
  const positions = {};
  columns.forEach((col, c) => col.forEach((n, r) => {
    positions[n] = {
      col: c,
      row: r,
      x: GRAPH_PAD + c * (GRAPH_NODE_W + GRAPH_GAP_X),
      y: GRAPH_PAD + r * (GRAPH_NODE_H + GRAPH_GAP_Y),
    };
  }));
  const rows = Math.max(0, ...columns.map((col) => col.length));
  return {
    columns,
    strip: [...all].filter((n) => !linked.has(n)).sort(byNumber),
    positions,
    width: columns.length ? 2 * GRAPH_PAD + columns.length * GRAPH_NODE_W + (columns.length - 1) * GRAPH_GAP_X : 0,
    height: rows ? 2 * GRAPH_PAD + rows * GRAPH_NODE_H + (rows - 1) * GRAPH_GAP_Y : 0,
  };
}

if (typeof module === "object" && module.exports) module.exports = { graphLayout };
