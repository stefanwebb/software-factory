// Dependency graph layout: columns by depth, a strip for issues with no edges. Pure: no DOM, no window, no S.
"use strict";

const GRAPH_NODE_W = 230;
const GRAPH_NODE_H = 76;  // a node with no blocker chips
const GRAPH_CHIP_H = 24;  // each blocker chip adds one line to a node
const GRAPH_GAP_X = 72;
const GRAPH_GAP_Y = 20;
const GRAPH_PAD = 16;

// nodes: issue numbers; edges: [{issue, requires}], drawn from `requires` to `issue`;
// heights: optional {[n]: px} for nodes taller than GRAPH_NODE_H. Each column stacks its own nodes;
// rank: optional {[n]: index}: within a column and the strip, ranked nodes come first in rank order, then the rest by number.
function graphLayout(nodes, edges, heights = {}, rank = {}) {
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

  const ranked = (n) => Object.hasOwn(rank, n);
  const byRank = (a, b) => (ranked(a) && ranked(b) ? rank[a] - rank[b] : ranked(a) ? -1 : ranked(b) ? 1 : a - b);
  const columns = [];
  for (const n of [...linked].sort(byRank)) {
    const d = depthOf(n);
    while (columns.length <= d) columns.push([]);
    columns[d].push(n);
  }
  const positions = {};
  let bottom = 0;
  columns.forEach((col, c) => {
    let y = GRAPH_PAD;
    col.forEach((n, r) => {
      const h = Math.max(GRAPH_NODE_H, heights[n] || 0);
      positions[n] = { col: c, row: r, x: GRAPH_PAD + c * (GRAPH_NODE_W + GRAPH_GAP_X), y, h };
      y += h + GRAPH_GAP_Y;
    });
    bottom = Math.max(bottom, y - GRAPH_GAP_Y);
  });
  return {
    columns,
    strip: [...all].filter((n) => !linked.has(n)).sort(byRank),
    positions,
    width: columns.length ? 2 * GRAPH_PAD + columns.length * GRAPH_NODE_W + (columns.length - 1) * GRAPH_GAP_X : 0,
    height: columns.length ? bottom + GRAPH_PAD : 0,
  };
}

if (typeof module === "object" && module.exports) module.exports = { graphLayout };
