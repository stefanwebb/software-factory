// Software factory UI: a board of jobs and a live view of each headless Claude run, for every
// repository the machine's one server looks after.
"use strict";

const RUNNING = ["intake", "spec", "build", "review", "approve", "merging"];
const WAITING = ["needs-info", "needs-human", "approved", "cancelled", "paused"];
// The steps a running job can be paused after (not merging).
const PAUSABLE = ["intake", "spec", "build", "review", "approve"];
const STEPS = ["intake", "spec", "build", "review", "approve", "merge"];
// A running job holds one of the `concurrency` slots, except while it waits for its turn to merge.
const holdsSlot = (j) => RUNNING.includes(j.stage) && !(j.merge_position > 0);

const S = {
  repos: {},     // name → { name, path, error, state, jobs, issues, queueOrder, deps, queueLoad }, for every repository on the list
  order: [],     // their names, in the list's order
  repo: null,    // the one being shown; state, jobs, issues, queueOrder, deps and queueLoad below are always its
  booted: false, // whether the server has told us the list yet
  es: null,
  state: null,
  jobs: {},
  issues: [],
  queueOrder: [],  // the Queue column's saved order; empty when the default order applies
  selected: null,
  tab: "live",
  run: null,
  follow: true,
  runES: null,
  lastSeq: -1,
  file: null,
  actionKey: null,
  queueLoad: "idle",  // idle | loading | failed | ok: the last queue refresh from GitHub
  deps: { edges: [], cycles: [] },  // `requires` edges between issues, and the cycles left out of them
  view: "board",  // a FRONT_VIEWS key, or job | blank (no repository to show) | settings (the machine's)
  settings: null,  // the last GET /api/settings, while the Settings view is open
  front: "board",  // the FRONT_VIEWS key last shown, where the job view's back link goes
  openSuggestions: new Set(),  // `jobId/id` of suggestion Details left open, and "handled" for the disclosure
  usagePeriod: "all",  // all | 7d | 30d: the Usage view's period, not kept across reloads
  usageSort: { key: "cost_usd", dir: -1 },  // the Usage view's job table order
  beside: null,  // embedded: the { repo, job } open in the editor's job tab beside this board (its jobTab message)
  comments: null,  // embedded: { repo, job, list }, the shown job's unsent line comments (its comments message)
  extension: null,  // embedded: { state, detail }, the extension's update state for Settings (its extension message)
  changeShas: null,  // { repo, job, base, head }: the commits of the shown job's last /changes
  stopped: false,  // the server was shut down from this page: no reconnecting, and #stopped instead of #down
};

// The front views, one tab each under the top bar: their address after #/r/<repo>, and the job view's back link.
// Adding one takes an entry here, an <a data-view> in index.html and its section's show/hide rules in app.css.
const FRONT_VIEWS = {
  board: { label: "Board", rest: "", back: "Back to the board" },
  graph: { label: "Graph", rest: "/graph", back: "Back to the graph" },
  pipeline: { label: "Pipeline", rest: "/pipeline", back: "Back to the pipeline" },
  usage: { label: "Usage", rest: "/usage", back: "Back to usage" },
  tests: { label: "Tests", rest: "/tests", back: "Back to the tests" },
  feedback: { label: "Feedback", rest: "/feedback", back: "Back to the feedback view" },
};
const isFront = (view) => Object.hasOwn(FRONT_VIEWS, view);

// ---- helpers -----------------------------------------------------------------

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(el.dataset, v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

// h() for inline SVG: same attribute rules, strings only ever become text nodes.
function svg(tag, attrs, ...children) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

const $ = (id) => document.getElementById(id);
const fill = (el, ...kids) => el.replaceChildren(...kids.flat(Infinity).filter((k) => k !== null && k !== undefined && k !== false));
const fmtUSD = (x) => (x >= 1 || x === 0 ? `$${x.toFixed(2)}` : `$${x.toFixed(3)}`);
const fmtN = (x) => (x || 0).toLocaleString();
const tokens = (t) => t.input + t.output + t.cache_read + t.cache_write;

function fmtDuration(fromIso, toIso) {
  if (!fromIso) return "";
  return fmtSeconds(((toIso ? new Date(toIso) : new Date()) - new Date(fromIso)) / 1000);
}

function fmtSeconds(seconds) {
  const s = Math.max(0, Math.round(seconds || 0));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${String(s % 60).padStart(2, "0")}s`;
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m`;
}

function since(fromIso, toIso) {
  return h("span", { class: "elapsed", dataset: { from: fromIso || "", to: toIso || "" } }, fmtDuration(fromIso, toIso));
}

function toast(text, level = "error") {
  const el = h("div", { class: `toast ${level}` }, text);
  $("toasts").append(el);
  setTimeout(() => el.remove(), level === "error" ? 9000 : 4000);
}

async function api(method, path, body) {
  const res = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: method === "GET" ? undefined : JSON.stringify(body || {}),
  });
  const ct = res.headers.get("content-type") || "";
  const data = ct.includes("json") ? await res.json() : await res.text();
  if (!res.ok) throw new Error((data && data.error) || data || res.statusText);
  return data;
}

// localStorage, where it is allowed.
function recall(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function remember(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // private windows may refuse; the choice then lasts until the page closes
  }
}

S.railOpen = recall("factory.rail") === "open";  // whether the job view's side list is expanded, for every repository
S.showDone = recall("factory.done") === "shown";  // whether the board's Done column is open; a narrow strip until asked for

async function act(button, fn) {
  // Icon buttons keep their SVGs and show they're busy; text buttons show "…" instead of their label.
  const icon = button.classList.contains("icon");
  const label = button.textContent;
  // disabling the button drops keyboard focus: note whether it had it, and its key for finding a rebuilt twin
  const hadFocus = document.activeElement === button;
  const focusKey = button.getAttribute("data-focus");
  button.disabled = true;
  if (icon) {
    button.classList.add("busy");
    button.setAttribute("aria-busy", "true");
  } else {
    button.textContent = "…";
  }
  try {
    await fn();
  } catch (e) {
    toast(e.message);
  } finally {
    button.disabled = false;
    if (icon) {
      button.classList.remove("busy");
      button.removeAttribute("aria-busy");
    } else {
      button.textContent = label;
    }
    // put focus back only if it was lost, on the button or, when it was rebuilt, on its first enabled twin
    const lost = !document.activeElement || document.activeElement === document.body;
    if (hadFocus && lost) {
      const target = button.isConnected ? button
        : focusKey ? [...document.querySelectorAll(`[data-focus="${focusKey}"]`)].find((el) => !el.disabled) : null;
      if (target) target.focus({ preventScroll: true });
    }
  }
}

// A question asked in the page: resolves true for OK, false for Cancel, Escape or any other close. Not the
// browser's own confirm, which a VS Code tab silently answers "no". Focus starts on Cancel, so a stray Enter
// doesn't go ahead, and goes back to `opener` (or, when that was rebuilt, its twin by data-focus) afterwards.
function ask(text, opener, { ok = "OK" } = {}) {
  if (document.querySelector("dialog.ask[open]")) return Promise.resolve(false);  // one question at a time
  return new Promise((resolve) => {
    let answer = false;
    const dialog = h("dialog", {
        class: "ask",
        onclose: () => {
          dialog.remove();
          const key = opener && opener.getAttribute("data-focus");
          const target = opener && opener.isConnected ? opener : key ? document.querySelector(`[data-focus="${key}"]`) : null;
          if (target) target.focus({ preventScroll: true });
          resolve(answer);
        },
      },
      h("p", {}, text),
      h("div", { class: "buttons" },
        h("button", { type: "button", autofocus: true, onclick: () => dialog.close() }, "Cancel"),
        h("button", { type: "button", class: "primary", onclick: () => { answer = true; dialog.close(); } }, ok)));
    document.body.append(dialog);
    dialog.showModal();
  });
}

// ---- embedded in VS Code --------------------------------------------------------

// `?embed=vscode`: the page framed in a VS Code editor tab. Every link and redirect changes only the hash, so the
// query, and with it the mode, lasts as long as the page and across reloads.
function embedMode(search) {
  return new URLSearchParams(search).get("embed") === "vscode";
}
const EMBED = embedMode(location.search);
if (EMBED) document.documentElement.classList.add("embedded");

// `?embed=vscode&tab=job`: the extension's job tab beside the board. It shows one job, with no job list beside it
// and no way back to the board, which has its own tab.
function jobTabMode(search) {
  return embedMode(search) && new URLSearchParams(search).get("tab") === "job";
}
const JOB_TAB = EMBED && jobTabMode(location.search);
if (JOB_TAB) document.documentElement.classList.add("job-tab");
// the job the extension opened this tab on: choosing it again shows it here rather than asking the editor
const TAB_JOB = JOB_TAB ? jobAddress(location.hash)?.job ?? null : null;

// Inside VS Code's frames the browser's own `title` tooltip doesn't show, so embedded, a control opted in by
// addTip keeps its label in data-tip (no title, so two tooltips never show) and the page draws the tooltip.
function labelTip(el, text, embed) {
  if (embed) {
    el.removeAttribute("title");
    el.setAttribute("data-tip", text);
  } else {
    el.setAttribute("title", text);
  }
}

// Where the tooltip goes: 6px below the anchor and centred on it, above it if it doesn't fit, inside the view.
function tipPosition(anchor, tip, view) {
  const gap = 6, margin = 4;
  let top = anchor.bottom + gap;
  if (top + tip.height > view.height - margin) top = anchor.top - gap - tip.height;
  top = Math.max(margin, top);
  const centred = anchor.left + anchor.width / 2 - tip.width / 2;
  const left = Math.max(margin, Math.min(centred, view.width - margin - tip.width));
  return { left, top };
}

const TIP_DELAY = 500;
let tipEl = null, tipTimer = null, tipWired = false;

function showTip(el) {
  hideTip();
  const text = el.getAttribute("data-tip");
  if (!text) return;
  if (!tipEl) tipEl = h("div", { class: "tip", "aria-hidden": "true" });
  tipEl.textContent = text;
  tipEl.style.left = tipEl.style.top = "0px";
  document.body.append(tipEl);
  const r = el.getBoundingClientRect(), t = tipEl.getBoundingClientRect();
  const { left, top } = tipPosition(r, { width: t.width, height: t.height }, { width: innerWidth, height: innerHeight });
  tipEl.style.left = `${left}px`;
  tipEl.style.top = `${top}px`;
}

function hideTip() {
  clearTimeout(tipTimer);
  tipTimer = null;
  if (tipEl) tipEl.remove();
}

// One call opts a control in: its tooltip shows after a short hover, or at once on keyboard focus.
function addTip(el) {
  if (!tipWired) {
    tipWired = true;
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") hideTip(); });  // the key still does its job
    window.addEventListener("scroll", hideTip, true);  // any scrolling pane
  }
  el.addEventListener("pointerenter", () => { hideTip(); tipTimer = setTimeout(() => showTip(el), TIP_DELAY); });
  el.addEventListener("focus", () => { if (el.matches(":focus-visible")) showTip(el); });
  for (const type of ["pointerleave", "blur", "pointerdown", "click"]) el.addEventListener(type, hideTip);
}

// A colour from the editor's theme, used only as a CSS custom property's value: hex, rgb() or hsl(), nothing else.
function isColor(v) {
  return typeof v === "string" && v.length <= 64
    && /^(?:#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})|(?:rgba?|hsla?)\([\d.,%/+\-\s]+\))$/.test(v)
    && (!globalThis.CSS?.supports || CSS.supports("color", v));
}

// The page's surface and text tokens, each from the first VS Code theme colour in its list that is set. The stage
// and verdict colours, --accent-ink and the console keep the page's own, for the editor's light or dark kind.
const THEME_MAP = {
  "--bg": ["editor.background"],
  "--tray": ["sideBar.background", "editor.background"],
  "--panel": ["editorWidget.background", "editor.background"],
  "--panel-2": ["sideBarSectionHeader.background", "sideBar.background"],
  "--border": ["contrastBorder", "panel.border", "widget.border"],
  "--text": ["foreground", "editor.foreground"],
  "--muted": ["descriptionForeground"],
  "--accent": ["textLink.foreground", "focusBorder"],
  "--accent-soft": ["list.inactiveSelectionBackground"],
};

// A theme message's { scheme, tokens } for the page, or null when its kind or colours aren't what the protocol says.
function themeTokens(kind, colors) {
  if (!["light", "dark", "high-contrast", "high-contrast-light"].includes(kind)) return null;
  if (colors === undefined) colors = {};
  if (Object.prototype.toString.call(colors) !== "[object Object]") return null;
  const tokens = {};
  for (const [token, ids] of Object.entries(THEME_MAP)) {
    const id = ids.find((i) => Object.hasOwn(colors, i) && isColor(colors[i]));
    if (id) tokens[token] = colors[id];
  }
  return { scheme: kind === "light" || kind === "high-contrast-light" ? "light" : "dark", tokens };
}

// A new theme replaces the last one whole; the tokens it leaves out follow `scheme` through their light-dark().
function applyTheme({ scheme, tokens: values }) {
  const style = document.documentElement.style;
  style.colorScheme = scheme;
  for (const token of Object.keys(THEME_MAP)) style.removeProperty(token);
  for (const [token, value] of Object.entries(values)) style.setProperty(token, value);
}

// The messages between the page and the VS Code webview that frames it (only when embedded). No version: a message
// with any other type, or that isn't an object, is ignored.
//   in  (parent → page): { type: "theme", kind: "light" | "dark" | "high-contrast" | "high-contrast-light",
//                          colors?: { "<vscode colour id>": "<css colour>", … } }
//       the editor's theme; invalid when themeTokens(kind, colors) is null
//       { type: "jobTab", repo: string | null, job: string | null }
//       the job open in the editor's job tab beside the board (both null: none is); invalid unless validJobTab(data)
//       { type: "comments", repo, job, comments: [{ id, path, line, end_line, side, commit, text }, …] }
//       the line comments written in the editor's diff of that job and not sent yet; invalid unless validComments(data)
//       { type: "extension", state: "current" | "available" | "updating" | "updated" | "failed" | "hand-built",
//         detail?: string }
//       whether the extension is up to date, for Settings; detail (a failed update's last line) only when failed, and
//       cut to MAX_DETAIL characters; invalid unless validExtension(data)
//   out (page → parent): { type: "open", url: "https://…" }
//       open this address outside the page (an outside link was clicked)
//       { type: "openJob", repo: string, job: string, issue: number, title: string }
//       show this job in the editor's job tab (a job was chosen): names only, the extension builds the address
//       { type: "review", repo: "<name>", job: "<job id>", path?: "<path>" }
//       review this job's changes (one file when `path` is given); the editor finds the commits itself
//       { type: "showComments", repo, job }
//       this page shows that job: send its comments now and whenever they change
//       { type: "deleteComment", repo, job, id }  /  { type: "commentsSent", repo, job, ids: [id, …] }
//       drop that comment / the comments that went with the feedback just accepted
//       { type: "zoomKey", action: "in" | "out" | "reset" }
//       a zoom key (Ctrl/Cmd +, -, 0) was pressed in the page, which the editor's keybindings can't see
//       { type: "updateExtension" }  /  { type: "reloadWindow" }
//       Settings' Update extension (run factory vscode) / Reload Window was pressed
// Only a vscode-webview:// parent is listened to, and the page posts only to the origin of the last message it
// accepted, never to "*" and never before one: it can't read its parent's origin otherwise.
function acceptMessage(event, parent, self) {
  if (parent === self || event.source !== parent) return null;
  const origin = event.origin;
  if (typeof origin !== "string" || !origin.startsWith("vscode-webview://")
      || origin.length <= "vscode-webview://".length) return null;
  const data = event.data;
  if (Object.prototype.toString.call(data) !== "[object Object]") return null;
  if (data.type === "theme" && themeTokens(data.kind, data.colors)) return data;
  if (data.type === "jobTab" && validJobTab(data)) return data;
  if (data.type === "comments" && validComments(data)) return data;
  if (data.type === "extension" && validExtension(data)) return data;
  return null;
}

// The extension's update states, and the most characters of a failed update's detail kept.
const EXTENSION_STATES = ["current", "available", "updating", "updated", "failed", "hand-built"];
const MAX_DETAIL = 500;

// An extension message has one of the states, and a string detail when, and only when, it is failed.
function validExtension(data) {
  return EXTENSION_STATES.includes(data.state)
    && (data.state === "failed" ? typeof data.detail === "string" : data.detail === undefined);
}

const cutDetail = (s) => Array.from(s).slice(0, MAX_DETAIL).join("");

// A job id as the extension accepts it, and a repository name: 1–100 characters, no control characters.
const JOB_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$/;
const validRepoName = (v) => typeof v === "string" && v.length >= 1 && v.length <= 100 && !/\p{Cc}/u.test(v);

// A jobTab message names a repository and a job, or neither.
function validJobTab(data) {
  if (data.repo === null && data.job === null) return true;
  return validRepoName(data.repo) && typeof data.job === "string" && JOB_ID.test(data.job);
}

// A comments message names a repository and a job, and lists comments each of the shape the extension keeps.
function validComments(data) {
  return validRepoName(data.repo) && typeof data.job === "string" && JOB_ID.test(data.job)
    && Array.isArray(data.comments) && data.comments.every(validComment);
}

function validComment(c) {
  return Object.prototype.toString.call(c) === "[object Object]"
    && typeof c.id === "string" && /^[A-Za-z0-9-]{1,64}$/.test(c.id)
    && typeof c.path === "string" && c.path.length > 0 && !/\p{Cc}/u.test(c.path)
    && Number.isInteger(c.line) && c.line >= 1
    && (c.end_line === null || (Number.isInteger(c.end_line) && c.end_line >= c.line))
    && (c.side === "new" || c.side === "old")
    && typeof c.commit === "string" && /^[0-9a-f]{40}$/.test(c.commit)
    && typeof c.text === "string";
}

// Where a comment is: "path:line" or "path:start-end", with "(old side)" for the base side.
function commentPlace(c) {
  const lines = c.end_line === null ? `${c.line}` : `${c.line}-${c.end_line}`;
  return `${c.path}:${lines}${c.side === "old" ? " (old side)" : ""}`;
}

// Whether a comment was written on an earlier round: its commit isn't the current one for its side (`shas`, the
// { base, head } of the job's last /changes). False while those aren't known.
function earlierRound(c, shas) {
  if (!shas) return false;
  return c.commit !== (c.side === "old" ? shas.base : shas.head);
}

// The comments as the feedback endpoint takes them: without the extension's ids.
function sentComments(list) {
  return list.map(({ path, line, end_line, side, commit, text }) => ({ path, line, end_line, side, commit, text }));
}

// The sentence the Merge prompts start with when comments are still unsent, or null when none are.
function unsentNote(n) {
  if (!n) return null;
  return `This job has ${n} unsent comment${n === 1 ? "" : "s"}. Merging doesn't send them.`;
}

// The repository and job a #/r/<repo>/job/<id> address names, decoded as route() does; null for any other address.
function jobAddress(hash) {
  const m = hash.match(/^#\/r\/([^/]+)\/job\/([^/]+)$/);
  if (!m) return null;
  try {
    return { repo: decodeURIComponent(m[1]), job: decodeURIComponent(m[2]) };
  } catch {
    return null;
  }
}

// The openJob message that asks the editor to show the job `hash` names in its job tab, or null when the page shows
// it itself: no parent has spoken, the address isn't a job's, the page doesn't know the job (it has no issue or
// title for it), or it is the job this page already shows (`shown`).
function editorJob(hash, parentOrigin, repos, shown) {
  if (!parentOrigin) return null;
  const at = jobAddress(hash);
  if (!at || at.job === shown) return null;
  const r = Object.hasOwn(repos, at.repo) ? repos[at.repo] : null;
  const job = r && r.jobs && Object.hasOwn(r.jobs, at.job) ? r.jobs[at.job] : null;
  if (!job) return null;
  return { type: "openJob", repo: at.repo, job: at.job, issue: job.issue, title: job.title };
}

// The zoom action a key press asks for ("in", "out" or "reset"), or null: Ctrl (Cmd on a Mac) with =, +, - or 0, and
// no other of Ctrl, Cmd and Alt.
function zoomKey(e, mac) {
  const primary = mac ? e.metaKey : e.ctrlKey;
  const other = mac ? e.ctrlKey : e.metaKey;
  if (!primary || other || e.altKey) return null;
  if (e.key === "=" || e.key === "+") return "in";
  if (e.key === "-") return "out";
  if (e.key === "0") return "reset";
  return null;
}

let parentOrigin = null;  // the origin of the last message accepted from the parent: an accepted parent once set

function postToParent(msg) {
  if (parentOrigin) window.parent.postMessage(msg, parentOrigin);
}

// An absolute https: address on another site, for the editor to open; null for anything else.
function externalUrl(href, pageOrigin) {
  let url;
  try {
    url = new URL(href, pageOrigin);
  } catch {
    return null;
  }
  return url.origin !== pageOrigin && url.protocol === "https:" ? url.href : null;
}

// Open an address in a new tab, or, embedded with a parent that has spoken, ask the editor to open it.
function openExternal(url) {
  const outside = EMBED && parentOrigin ? externalUrl(url, location.origin) : null;
  if (outside) postToParent({ type: "open", url: outside });
  else window.open(url, "_blank", "noopener");
}

// The page's ask to the editor to show a job's changes, or one file's: names only, never commits or addresses.
function reviewMessage(repo, jobId, path) {
  const msg = { type: "review", repo, job: jobId };
  if (typeof path === "string") msg.path = path;
  return msg;
}

// A pull request's files page on GitHub, or null when there is no pull request address.
function prFilesUrl(url) {
  if (typeof url !== "string" || !url) return null;
  return url.replace(/\/+$/, "") + "/files";
}

function stagePill(job) {
  const stage = job.stage;
  let cls = "";
  if (job.error && RUNNING.includes(stage)) cls = "bad";
  else if (RUNNING.includes(stage)) cls = job.active ? "info live" : "info";
  else if (stage === "needs-info" || stage === "needs-human") cls = "warn";
  else if (stage === "approved" || stage === "merged") cls = "ok";
  const label = job.error && RUNNING.includes(stage) ? `${stage} · stopped` : stage;
  return h("span", { class: `pill ${cls}` }, label);
}

function verdictPill(name, verdict) {
  const cls = { PASS: "ok", CHANGES: "warn", FAIL: "bad", invalid: "bad" }[verdict] || "";
  const mark = { PASS: "✓", CHANGES: "✗", FAIL: "✗", pending: "…" }[verdict] || "?";
  return h("span", { class: `pill ${cls}`, title: `${name}: ${verdict}` }, `${name} ${mark}`);
}

// ---- repositories ---------------------------------------------------------------

// One server looks after every repository on this machine's list. The page keeps all of their
// state, so it can count and announce what is waiting anywhere, and shows one at a time.
const repoPath = (path, name = S.repo) => `/api/repos/${encodeURIComponent(name)}${path}`;
const here = (rest = "", name = S.repo) => `#/r/${encodeURIComponent(name || "")}${rest}`;
const NO_DEPS = { edges: [], cycles: [] };
// What waits on you in a repository: its jobs in Waiting on you, and the outside pull requests the queue gave back.
const waitingIn = (r) => Object.values(r.jobs).filter((job) => bucket(job) === "waiting").length
  + ((r.state && r.state.outside) || []).filter((pr) => pr.status === "needs-you").length;

function showRepo(name) {
  if (S.repo !== name) {
    S.repo = name;
    S.selected = null;
    S.run = null;
    S.file = null;
    S.actionKey = null;
    closeRunStream();
    fill($("detail"));
    if (name) remember("factory.repo", name);
  }
  const r = S.repos[name];
  S.state = r ? r.state : null;
  S.jobs = r ? r.jobs : {};
  S.issues = r ? r.issues : [];
  S.queueOrder = r ? r.queueOrder : [];
  S.deps = r ? r.deps : NO_DEPS;
  S.queueLoad = r ? r.queueLoad : "idle";
}

// The switcher under the top bar, and everything that counts what is waiting across repositories.
function renderRepos() {
  const selected = S.view === "settings" ? null : S.repo;  // Settings is the machine's: no repository tab is the current page
  let total = 0;
  $("subbar").hidden = !EMBED && !S.order.length;  // embedded, it holds Settings: always shown
  if (EMBED) {
    for (const name of S.order) total += waitingIn(S.repos[name]);
    renderRepoSelect(repoPicker(S.order, S.repos, S.repo, recall("factory.repo")));
  } else fill($("repos"), S.order.map((name) => {
    const r = S.repos[name];
    const n = waitingIn(r);
    total += n;
    return h("a", {
        class: `repo-tab${name === selected ? " active" : ""}${r.error ? " broken" : ""}`,
        href: here(frontRest(), name),
        title: r.error ? `${r.path}\n${r.error}` : r.path,
        "aria-current": name === selected ? "page" : null,
      },
      name,
      n ? h("span", { class: "badge", title: `${n} waiting on you` }, n) : null,
      r.error ? h("span", { class: "badge bad" }, "!") : null);
  }));
  $("home").href = here();
  document.querySelectorAll(".view-toggle a").forEach((a) => {
    a.href = here(FRONT_VIEWS[a.dataset.view].rest);
    if (a.dataset.view === S.front) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  // on a phone both rows scroll sideways: keep the current tab and view in sight
  revealInRow($("repos"), $("repos").querySelector(".repo-tab.active"));
  const toggle = document.querySelector(".view-toggle");
  revealInRow(toggle, toggle.querySelector('[aria-current="page"]'));
  document.title = total ? `(${total}) Software factory` : "Software factory";
  if (navigator.setAppBadge) (total ? navigator.setAppBadge(total) : navigator.clearAppBadge()).catch(() => {});
}

// Embedded in a VS Code tab, the switcher is one drop-down: a window works in one repository, and a row of tabs
// would push the view tabs onto a second line.
function repoLabel(name, n, error) {
  return `${name}${n ? ` (${n})` : ""}${error ? " (can't load)" : ""}`;
}

// The repository the drop-down names: the one showing, else (Settings opened directly) the one route() falls back to.
function pickerRepo(order, repos, shown, last) {
  if (shown && Object.hasOwn(repos, shown)) return shown;
  if (last && Object.hasOwn(repos, last)) return last;
  return order[0] ?? null;
}

function repoPicker(order, repos, shown, last) {
  if (!order.length) return null;
  const value = pickerRepo(order, repos, shown, last);
  const r = repos[value];
  return {
    options: order.map((name) => ({ value: name, label: repoLabel(name, waitingIn(repos[name]), repos[name].error) })),
    value,
    title: r.error ? `${r.path}\n${r.error}` : r.path,
  };
}

// Where choosing a repository goes: that repository, on the current front view.
function pickAddress(name) {
  return here(frontRest(), name);
}

// One select for the page's life, so a re-render on a hub event neither closes an open list nor resets it.
let repoSelect = null;

function renderRepoSelect(picker) {
  if (!picker) {
    fill($("repos"));
    return;
  }
  repoSelect ??= h("select", { id: "repo-select", "aria-label": "Repository",
    onchange: () => { location.hash = pickAddress(repoSelect.value); } });
  const key = JSON.stringify(picker.options);
  if (repoSelect.dataset.options !== key) {
    fill(repoSelect, picker.options.map((o) => h("option", { value: o.value }, o.label)));
    repoSelect.dataset.options = key;
  }
  repoSelect.value = picker.value;
  repoSelect.title = picker.title;
  if (repoSelect.parentNode !== $("repos")) fill($("repos"), repoSelect);
}

// Scrolls a sideways-scrolling row just enough that `el` shows in full. Only the row moves, never the page,
// so not scrollIntoView. The row is `el`'s offsetParent (position: relative in app.css).
function revealInRow(container, el) {
  if (!el) return;
  const left = el.offsetLeft;
  const right = left + el.offsetWidth;
  if (left < container.scrollLeft) container.scrollLeft = left;
  else if (right > container.scrollLeft + container.clientWidth) container.scrollLeft = right - container.clientWidth;
}

// What shows instead of a board: there are no repositories, or the selected one couldn't be loaded.
function renderBlank() {
  const r = S.repos[S.repo];
  const retry = h("button", { onclick: (e) => act(e.currentTarget, () => api("POST", "/api/repos/sync")) }, "Try again");
  fill($("blank"), r
    ? h("div", { class: "empty" },
        h("h2", {}, `${r.name} couldn't be loaded`),
        h("p", { class: "why" }, r.error || "The server gave no reason."),
        h("p", { class: "fine" }, r.path),
        h("p", {}, "Fix that, then ", retry, " or take it off the list with ", h("code", {}, `factory remove ${r.name}`), "."))
    : h("div", { class: "empty" },
        h("h2", {}, "No repositories yet"),
        h("p", {}, "In a repository, run ", h("code", {}, "factory init"), " to set it up, or ",
          h("code", {}, "factory add"), " if it already has a factory/ folder. It appears here straight away.")));
}

// Read the shown repository's queue from GitHub: on every page load, and the first time a repository is shown.
function loadQueue(always) {
  const r = S.repos[S.repo];
  if (!r || !r.state || r.queueLoad === "loading") return;
  if (always || (!r.state.issues_at && r.queueLoad === "idle")) refreshQueue().catch((e) => toast(e.message));
}

// ---- notifications --------------------------------------------------------------

// Why a job needs a person, or null. notify.py has the same rule for the server's own notifications,
// which it sends only while no page that notifies is connected.
function needsYou(job) {
  if (stopped(job)) return "Stopped: resume to continue";
  if (setAside(job)) return null;  // it waits for another job to merge, not for a person
  if (job.stage === "approved") return `Approved: PR #${job.pr} is ready to merge`;
  return { "needs-info": "Intake has a question for the author", "needs-human": "Needs your decision" }[job.stage] || null;
}

const canNotify = () => !EMBED && "Notification" in window;
const notifying = () => canNotify() && Notification.permission === "granted" && recall("factory.notify") !== "off";

// Called for every change to a job, in any repository: say so when it has just started to need a person.
function announce(repo, before, job) {
  const reason = needsYou(job);
  if (!reason || (before && needsYou(before) === reason)) return;
  const text = `#${job.issue} ${job.title}: ${reason}`;
  if (document.visibilityState === "visible" && document.hasFocus()) {
    toast(S.order.length > 1 ? `${repo} · ${text}` : text, "info");  // already looking at the page
    return;
  }
  if (!notifying()) return;
  const note = new Notification(`Software factory · ${repo}`, { body: text, tag: `${repo}/${job.id}`, icon: "/static/icons/icon-192.png" });
  note.onclick = () => {
    window.focus();
    location.hash = here(`/job/${encodeURIComponent(job.id)}`, repo);
    note.close();
  };
}

function renderBell() {
  if (!canNotify()) return;
  const bell = $("bell");
  const state = Notification.permission === "denied" ? "blocked" : notifying() ? "on" : "off";
  bell.hidden = false;
  bell.disabled = state === "blocked";
  bell.classList.toggle("on", state === "on");
  bell.setAttribute("aria-pressed", String(state === "on"));
  bell.classList.toggle("blocked", state === "blocked");
  const label = {
    on: "Notifications on: click to turn off",
    off: "Notifications off: click to turn on",
    blocked: "Notifications blocked by the browser",
  }[state];
  bell.setAttribute("aria-label", label);
  bell.title = label;
}

// ---- board ---------------------------------------------------------------------

const COLUMNS = [
  { key: "queue", title: "Queue", empty: "No new issues." },
  { key: "running", title: "Running", empty: "Nothing running." },
  { key: "merging", title: "Merging", empty: "Nothing merging." },
  { key: "waiting", title: "Waiting on you", empty: "Nothing needs you." },
  { key: "suggested", title: "Next steps", empty: "No suggestions." },
  { key: "done", title: "Done", empty: "Nothing finished yet." },
];

// A job that stopped with an error stays in its stage until someone resumes it.
const stopped = (job) => !!job.error && RUNNING.includes(job.stage);
// A running job asked to pause: it holds once its current step ends.
const pausing = (job) => !!job.pause_requested && job.active && RUNNING.includes(job.stage);

// A job that intake put on hold shows as its issue, back in the queue and held by what it depends on.
const onHold = (job) => job.stage === "on-hold";

// An approved job set aside until the job its issue depends on merges: it merges by itself after that one.
const setAside = (job) => job.stage === "approved" && job.merge_after != null;

function bucket(job) {
  if (job.stage === "merged" || job.stage === "rejected") return "done";
  if (onHold(job)) return "held";
  if (stopped(job)) return "waiting";
  if (job.stage === "merging" || setAside(job)) return "merging";
  return WAITING.includes(job.stage) ? "waiting" : "running";
}

// The Merging column's order: the job whose turn it is, then the rest in line, then those without a place.
function mergeOrder(a, b) {
  const pa = typeof a.merge_position === "number" ? a.merge_position : Infinity;
  const pb = typeof b.merge_position === "number" ? b.merge_position : Infinity;
  return pa === pb ? a.id.localeCompare(b.id) : pa < pb ? -1 : 1;
}

function ordinal(n) {
  const tens = n % 100;
  const suffix = tens >= 11 && tens <= 13 ? "th" : { 1: "st", 2: "nd", 3: "rd" }[n % 10] || "th";
  return `${n}${suffix}`;
}

// Where a job in the Merging column stands, in words; null for any other job.
function mergeStatus(job) {
  if (setAside(job)) return { tone: "idle", text: `Merges after #${job.merge_after}` };
  if (job.stage !== "merging" || typeof job.merge_position !== "number") return null;
  if (job.merge_phase === "base" && job.merge_hold) {
    const hold = job.merge_hold;
    return { tone: "idle", text: `Waiting for ${hold.base}'s checks · ${hold.checks.map((c) => c.name).join(", ")}`,
      url: (hold.checks[0] || {}).url || null };
  }
  if (job.merge_position === 0) {
    const phase = {
      sync: `bringing in ${job.base}`,
      checks: "waiting for the checks",
      "fix-conflict": "the merger is fixing a conflict",
      "fix-checks": "the merger is fixing a failing check",
    }[job.merge_phase];
    return { tone: "info", text: phase ? `Merging now · ${phase}` : "Merging now" };
  }
  if (job.merge_waits_for != null) return { tone: "idle", text: `Waits for #${job.merge_waits_for} to merge first` };
  return { tone: "idle", text: `Waiting for its turn (${ordinal(job.merge_position + 1)})` };
}

function grouped() {
  // An issue is queued until a job exists for it. The jobs say so first: the issue list can lag behind them.
  const taken = new Set(Object.values(S.jobs).filter((job) => !onHold(job)).map((job) => job.issue));
  const out = {
    queue: S.issues.filter((i) => !i.job && !taken.has(i.number)),
    running: [], merging: [], waiting: [], done: [], held: [], suggested: [], handled: [],
  };
  for (const job of Object.values(S.jobs).sort((a, b) => a.id.localeCompare(b.id))) {
    out[bucket(job)].push(job);
    for (const f of job.follow_ups || []) out[f.status === "open" ? "suggested" : "handled"].push({ job, f });
  }
  // Pull requests made outside the factory and queued with `factory queue-pr`: in line in Merging, or waiting on you.
  for (const pr of (S.state && S.state.outside) || []) out[pr.status === "needs-you" ? "waiting" : "merging"].push(pr);
  out.merging.sort(mergeOrder);
  out.done.sort((a, b) => (b.ended || "").localeCompare(a.ended || ""));
  const newest = (a, b) => (b.f.at || "").localeCompare(a.f.at || "") || a.job.id.localeCompare(b.job.id)
    || a.f.id.localeCompare(b.f.id);
  out.suggested.sort(newest);
  out.handled.sort(newest);
  return out;
}

// Where a job is in the pipeline: how many steps are behind it, and the tone of the step it is on.
function progress(job) {
  const stage = job.stage;
  if (stage === "merged") return { at: STEPS.length, tone: "ok" };
  let step = stage;
  let tone = "idle";
  if (RUNNING.includes(stage)) {
    tone = stopped(job) ? "bad" : job.active ? "info live" : "info";
  } else if (stage === "approved") {
    step = "merging";
    tone = "ok";
  } else if (stage === "needs-info") {
    step = "intake";
    tone = "warn";
  } else {
    const last = job.runs[job.runs.length - 1];
    step = ((stage === "cancelled" || stage === "paused") && job.resume_stage) || (last ? last.step : "intake");
    if (stage === "needs-human") tone = "warn";
  }
  if (step === "merging" || step === "merge-gate" || step === "ci") step = "merge";
  if (step === "gate") step = "build";  // a job from when the factory ran the checks itself
  return { at: Math.max(0, STEPS.indexOf(step)), tone };
}

function track(job, labelled) {
  const { at, tone } = progress(job);
  const where = at < STEPS.length ? `Step ${at + 1} of ${STEPS.length}: ${STEPS[at]}` : "Every step is done";
  return h("div", { class: `track${labelled ? " labelled" : ""}${at === STEPS.length ? " all" : ""}`, role: "img", "aria-label": where, title: where },
    STEPS.map((s, i) => h("div", { class: `step${i < at ? " done" : i === at ? ` now ${tone}` : ""}` },
      h("i", {}), labelled ? h("span", {}, s) : null)));
}

// What a waiting job needs from a person.
function callToAction(job) {
  if (stopped(job)) return { tone: "bad", text: "Stopped · resume to continue", why: job.error };
  if (job.stage === "needs-info") return { tone: "warn", text: "Intake asked the author a question" };
  if (job.stage === "needs-human") {
    const note = (job.activity || []).findLast((a) => a.text.startsWith("needs a human: "));
    return { tone: "warn", text: "Needs your decision", why: note ? note.text.slice("needs a human: ".length) : null };
  }
  if (setAside(job)) return null;  // the Merging column says when it merges
  if (job.stage === "approved") return { tone: "ok", text: `Approved · PR #${job.pr} is ready to merge` };
  if (job.stage === "cancelled") return { tone: "idle", text: `Cancelled during ${job.resume_stage || "a step"}` };
  if (job.stage === "paused") return { tone: "idle", text: `Paused before ${job.resume_stage || "the next step"}` };
  if (pausing(job)) return { tone: "idle", text: `Pausing after ${job.stage}` };
  return null;
}

// Whether the approve step sent the job to a person (escalate_paths or the approver's ESCALATE): only then is
// Approve & merge offered.
function approveEscalation(job) {
  const requests = job.requests;
  if (job.stage !== "needs-human" || !Array.isArray(requests) || !requests.length) return false;
  const last = requests[requests.length - 1] || {};
  return last.step === "approve" && (last.cause === "escalate-paths" || last.cause === "approver-escalate");
}

// The pause control a running job offers, on its board card and its job page.
function cardPauseAction(job) {
  if (pausing(job)) return { label: "Don't pause", path: "unpause" };
  if (job.active && PAUSABLE.includes(job.stage)) return { label: "Pause", path: "pause" };
  return null;
}

function renderStats() {
  const st = S.state;
  renderAuto();
  renderBaseChecks();
  if (!st) {
    fill($("stats"));
    return;
  }
  const jobs = Object.values(S.jobs);
  const total = jobs.reduce((a, j) => a + j.totals.cost_usd, 0);
  const tok = jobs.reduce((a, j) => a + tokens(j.totals), 0);
  fill($("stats"),
    st.auto && st.auto.on
      ? autoStat(st.auto)
      : null,
    h("div", { class: "stat tokens" }, h("b", {}, fmtN(tok)), h("span", {}, "tokens")),
    h("div", { class: "stat" }, h("b", {}, fmtUSD(total)), h("span", {}, "API-equivalent")),
  );
}

// Auto-refresh in the top bar: how often it checks and when it last did, or that GitHub's API limit holds it up.
function autoStat(auto) {
  const until = (auto.paused_until || 0) * 1000;
  if (until > Date.now()) {
    return h("div", { class: "stat" }, h("b", {}, "GitHub limit used up"),
      h("span", {}, `checks resume ${new Date(until).toLocaleTimeString()}`));
  }
  const checked = auto.checked_at ? `checked ${new Date(auto.checked_at).toLocaleTimeString()}` : "waiting for first check";
  return h("div", { class: "stat" }, h("b", {}, auto.issues_interval
      ? `issues every ${auto.issues_interval}s · full check every ${auto.interval}s`
      : `every ${auto.interval}s`),
    h("span", {}, auto.slow ? `GitHub limit low · ${checked}` : checked));
}

// The top-bar pill for the base branch's own failing checks: null when nothing failed, else its tone (bad, or stale when
// the last read failed), its full and phone texts, a sentence naming every failed check, and a link (http(s) only).
function basePill(bc) {
  if (!bc || !Array.isArray(bc.failed) || !bc.failed.length) return null;
  const names = bc.failed.map((c) => c.name);
  const more = names.length > 1 ? ` +${names.length - 1}` : "";
  const first = bc.failed[0].url;
  const url = typeof first === "string" && /^https?:\/\//i.test(first) ? first : null;
  if (bc.stale) {
    return { tone: "stale", text: `${bc.branch}: ${names[0]}${more} failed · stale`, short: `${bc.branch} · stale`,
      label: `${bc.branch}'s checks couldn't be read just now; at the last read these failed: ${names.join(", ")}`, url };
  }
  const running = bc.verdict === "PENDING";
  return { tone: "bad", text: `${bc.branch} failing: ${names[0]}${more}${running ? " · running" : ""}`,
    short: `${bc.branch} failing`,
    label: `${bc.branch}'s checks are failing: ${names.join(", ")}${running ? " (others still running)" : ""}`, url };
}

function renderBaseChecks() {
  const pill = basePill(S.state && S.state.base_checks);
  if (!pill) {
    fill($("base-checks"));
    return;
  }
  const attrs = { class: `pill base-pill ${pill.tone}`, title: pill.label };
  const body = [
    h("span", { class: "long", "aria-hidden": "true" }, pill.text),
    h("span", { class: "short", "aria-hidden": "true" }, pill.short),
    h("span", { class: "visually-hidden" }, pill.label),
  ];
  fill($("base-checks"), pill.url
    ? h("a", { ...attrs, href: pill.url, target: "_blank", rel: "noopener" }, body)
    : h("span", attrs, body));
}

// The Auto-refresh toggle: disabled until the shown repository's state has loaded.
function renderAuto() {
  const btn = $("auto-refresh");
  const auto = S.state && S.state.auto;
  const on = !!(auto && auto.on);
  btn.disabled = !auto || btn.classList.contains("busy");
  btn.classList.toggle("on", on);
  btn.setAttribute("aria-pressed", String(on));
  const label = autoLabel(on);
  btn.setAttribute("aria-label", label);
  labelTip(btn, label, EMBED);
}

function autoLabel(on) {
  return on ? "Auto-refresh on: click to turn off" : "Auto-refresh off: click to turn on";
}

// Whether the job is the one open in the editor's job tab, beside this board.
const isBeside = (id) => !!S.beside && S.beside.repo === S.repo && S.beside.job === id;

function jobCard(job) {
  const finished = bucket(job) === "done";
  const need = callToAction(job) || mergeStatus(job);
  const pause = cardPauseAction(job);
  const reviews = Object.entries(job.reviews || {});
  const badges = [
    job.intake && job.intake.risk && !finished ? h("span", { class: "pill" }, `${job.intake.risk} risk`) : null,
    job.ci && !finished ? verdictPill("checks", job.ci) : null,
    ...(finished ? [] : reviews.map(([r, v]) => verdictPill(r, v))),
  ].filter(Boolean);
  return h("div", {
      class: `card${S.selected === job.id ? " selected" : ""}${isBeside(job.id) ? " beside" : ""}${finished ? " finished" : ""}`,
      role: "button",
      tabindex: "0",
      onclick: () => selectJob(job.id),
      onkeydown: (e) => { if (e.key === "Enter" && e.target === e.currentTarget) selectJob(job.id); },
    },
    h("div", { class: "line1" },
      h("span", { class: "id", title: job.id }, `#${job.issue}`),
      job.pr_url ? h("a", { class: "pr", href: job.pr_url, target: "_blank", rel: "noopener",
        onclick: (e) => e.stopPropagation() }, `PR #${job.pr} ↗`) : null,
      h("span", { class: "spacer" }),
      pause ? h("button", { type: "button", class: "icon pause-toggle",
        "aria-pressed": String(pause.path === "unpause"),
        "aria-label": `${pause.label} #${job.issue}`,
        title: `${pause.label} #${job.issue}: ${pause.path === "pause" ? "hold the job after the current step" : "let the job carry on"}`,
        dataset: { focus: `pause-${job.id}` }, onclick: (e) => {
          e.stopPropagation();
          act(e.currentTarget, () => api("POST", repoPath(`/jobs/${job.id}/${pause.path}`)));
        } }, cardIcon("M5.5 3.5v9M10.5 3.5v9")) : null,
      stagePill(job)),
    h("div", { class: "title", title: job.title }, job.title),
    finished ? null : track(job),
    need ? h("div", { class: `cta ${need.tone}`, title: need.why || null },
      need.url ? h("a", { href: need.url, target: "_blank", rel: "noopener", onclick: (e) => e.stopPropagation() },
        need.text) : need.text,
      need.why ? h("span", { class: "why" }, need.why) : null) : null,
    h("div", { class: "card-foot" },
      job.round ? h("span", { class: "round", title: `round ${job.round} of ${job.round_limit}` },
        h("span", { class: "word" }, "round "), `${job.round}/${job.round_limit}`) : null,
      h("span", { class: "spacer" }),
      h("span", {}, fmtUSD(job.totals.cost_usd)),
      h("span", {}, "·"),
      since(job.started, job.ended)),
    badges.length ? h("div", { class: "card-badges" }, badges) : null,
  );
}

// One chip per issue the queued issue `n` waits for; the reason shows on hover, and in a toast on a tap or a key,
// since a phone has no hover. It never opens the card's or the node's job.
function blockerChip(b, n) {
  const text = b.kind === "approved" ? `waiting for you to merge #${b.issue}` : `blocked by #${b.issue}`;
  return h("button", {
    type: "button", class: "pill blocked", title: b.reason, "aria-label": b.reason ? `${text}: ${b.reason}` : text,
    onclick: (e) => {
      e.stopPropagation();
      toast(b.reason ? `#${n}: ${text}: ${b.reason}` : `#${n}: ${text}`, "info");
    },
  }, text);
}

// A queued issue's Run button, on the board and in the graph: a blocked issue asks first.
async function runIssue(issue, button) {
  const blocked = issue.blocked_by || [];
  if (blocked.length) {
    const why = blocked.map((b) => `#${b.issue} (${b.reason})`).join(", ");
    if (!(await ask(`#${issue.number} is blocked by ${why}. Run it anyway?`, button))) return;
  }
  return act(button, async () => {
    const job = await api("POST", repoPath(`/issues/${issue.number}/run`));
    if (S.selected) selectJob(job.id);  // on the board or graph, the new job just appears
  });
}

// A queued issue. With `reorder` (the board's Queue column only) it gets a drag handle and Move up/Move down;
// `index` and `count` place it among the column's cards.
function issueCard(issue, { reorder = false, index = 0, count = 0 } = {}) {
  const blocked = issue.blocked_by || [];
  const n = issue.number;
  return h("div", { class: issue.blocked ? "card issue blocked" : "card issue", dataset: { n } },
    h("div", { class: reorder ? "line1 reorder" : "line1" },
      reorder ? h("button", { type: "button", class: "small ghost drag-handle", "aria-label": `Drag #${n} to reorder`,
        title: "Drag to reorder", dataset: { focus: `drag-${n}` }, onpointerdown: (e) => dragQueue(e, n) }, "⠿") : null,
      h("span", { class: "id" }, `#${n}`),
      issue.author ? h("span", { class: "by" }, `@${issue.author}`) : null,
      h("span", { class: "spacer" }),
      reorder ? [
        h("button", { type: "button", class: "small ghost move", "aria-label": `Move #${n} up`, title: "Move up",
          disabled: index === 0, dataset: { focus: `up-${n}` }, onclick: () => moveQueue(n, index - 1) }, "↑"),
        h("button", { type: "button", class: "small ghost move", "aria-label": `Move #${n} down`, title: "Move down",
          disabled: index === count - 1, dataset: { focus: `down-${n}` }, onclick: () => moveQueue(n, index + 1) }, "↓"),
      ] : null,
      h("button", { class: "small", dataset: { focus: `run-${n}` }, onclick: (e) => runIssue(issue, e.currentTarget) }, "Run")),
    h("a", { class: "title", href: issue.url, target: "_blank", rel: "noopener", title: issue.title }, issue.title),
    issue.blocked ? h("div", { class: "why" }, issue.blocked) : null,
    issue.held ? h("div", { class: "why" }, "On hold: intake found it builds on work that isn't merged yet. ",
      h("a", { href: here(`/job/${encodeURIComponent(issue.held)}`) }, "Intake's decision")) : null,
    blocked.length ? h("div", { class: "blockers" }, blocked.map((b) => blockerChip(b, n))) : null);
}

// ---- queue order ----

const sayQueue = (text) => { $("queue-live").textContent = text; };

function applyQueueOrder(r, snap) {
  r.issues = snap.issues;
  r.queueOrder = snap.queue_order || [];
  if (S.repo !== r.name) return;
  showRepo(r.name);
  renderBoard();
}

// Moves queued issue `number` to `to` among the Queue column's cards: shown at once, then saved on the server.
// If saving fails the old order comes back, unless an event has brought the server's list since.
async function moveQueue(number, to) {
  const r = S.repos[S.repo];
  if (!r) return;
  const order = grouped().queue.map((i) => i.number);
  const from = order.indexOf(number);
  if (from < 0 || to === from || to < 0 || to >= order.length) return;
  order.splice(from, 1);
  order.splice(to, 0, number);
  const rank = new Map(order.map((n, k) => [n, k]));
  const before = r.issues;
  const queued = before.filter((i) => rank.has(i.number)).sort((a, b) => rank.get(a.number) - rank.get(b.number));
  let k = 0;
  const moved = before.map((i) => (rank.has(i.number) ? queued[k++] : i));  // issues with jobs keep their places
  r.issues = moved;
  showRepo(r.name);
  renderBoard();
  sayQueue(`#${number} moved to position ${to + 1} of ${order.length}`);
  try {
    applyQueueOrder(r, await api("POST", repoPath("/queue/order", r.name), { order }));
  } catch (e) {
    if (r.issues === moved) {
      r.issues = before;
      if (S.repo === r.name) {
        showRepo(r.name);
        renderBoard();
      }
    }
    toast(e.message);
    sayQueue(`Move of #${number} failed; order restored`);
  }
}

function resetQueueOrder(button) {
  const r = S.repos[S.repo];
  if (!r) return;
  return act(button, async () => {
    applyQueueOrder(r, await api("POST", repoPath("/queue/order", r.name), { order: [] }));
    sayQueue("Queue order reset");
  });
}

// Dragging a Queue card by its handle. Pointer events, not HTML5 drag and drop, so touch screens work too.
// A marker shows where the card will land; Escape or a cancelled pointer leaves the order alone.
function dragQueue(e, number) {
  if (e.button !== 0) return;
  const handle = e.currentTarget;
  const card = handle.closest(".card");
  const cards = [...card.parentElement.querySelectorAll(".card.issue")];
  const from = cards.indexOf(card);
  const others = cards.filter((c) => c !== card);
  if (from < 0 || !others.length) return;
  e.preventDefault();
  handle.setPointerCapture(e.pointerId);
  card.classList.add("lifted");
  const marker = h("div", { class: "drop-marker", "aria-hidden": "true" });
  let to = from;
  const ctl = new AbortController();
  const finish = (drop) => {
    ctl.abort();
    marker.remove();
    card.classList.remove("lifted");
    if (handle.hasPointerCapture(e.pointerId)) handle.releasePointerCapture(e.pointerId);
    if (drop && to !== from && card.isConnected) moveQueue(number, to);
  };
  const place = (y) => {
    to = others.findIndex((c) => { const b = c.getBoundingClientRect(); return y < b.top + b.height / 2; });
    if (to < 0) to = others.length;
    if (to < others.length) others[to].before(marker);
    else cards[cards.length - 1].after(marker);
  };
  const on = { signal: ctl.signal };
  handle.addEventListener("pointermove", (ev) => place(ev.clientY), on);
  handle.addEventListener("pointerup", () => finish(true), on);
  handle.addEventListener("pointercancel", () => finish(false), on);
  document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") finish(false); }, on);
}

// What an empty Queue says: it depends on whether the issues have been read from GitHub yet.
function queueEmpty() {
  if (S.state && S.state.issues_at) return "No new issues.";
  return S.queueLoad === "failed" ? "Couldn't load issues. Reload the page or turn on Auto-refresh to try again." : "Loading issues from GitHub…";
}

// ---- next steps ----

// A <details> whose open state survives re-rendering the board.
function keptDetails(key, attrs, ...children) {
  return h("details", { ...attrs, open: S.openSuggestions.has(key),
    ontoggle: (e) => { if (e.currentTarget.open) S.openSuggestions.add(key); else S.openSuggestions.delete(key); } },
  ...children);
}

const setFollowUp = (job, f, status) =>
  api("POST", repoPath(`/jobs/${encodeURIComponent(job.id)}/follow-ups/${encodeURIComponent(f.id)}`), { status });

const fileFollowUp = (job, f) =>
  api("POST", repoPath(`/jobs/${encodeURIComponent(job.id)}/follow-ups/${encodeURIComponent(f.id)}/file`));

const jobLink = (job) => h("a", { class: "source", href: here(`/job/${encodeURIComponent(job.id)}`), title: job.title },
  `#${job.issue} · ${job.title}`);

// A suggestion card's button icon: one stroked path on a 16x16 grid, in the top bar's line style.
const cardIcon = (d) => svg("svg", { viewBox: "0 0 16 16", "aria-hidden": "true" },
  svg("path", { d, fill: "none", stroke: "currentColor", "stroke-width": "1.6", "stroke-linecap": "round",
    "stroke-linejoin": "round" }));

// One open follow-up an agent suggested: file it as a queued GitHub issue (check mark), open GitHub's pre-filled
// new-issue page to edit before submitting (pencil; the card stays until it's filed or dismissed), or dismiss it
// (cross).
function suggestionCard({ job, f }) {
  return h("div", { class: "card suggestion" },
    h("div", { class: "title", title: f.title }, f.title),
    h("div", { class: "meta" }, h("span", { class: "pill" }, f.role), jobLink(job)),
    keptDetails(`${job.id}/${f.id}`, { class: "body" }, h("summary", {}, "Details"), h("div", { class: "text" }, f.body)),
    h("div", { class: "actions" },
      h("button", { class: "icon primary", "aria-label": "File issue",
        title: "File issue: create it on GitHub and add it to the queue",
        onclick: (e) => act(e.currentTarget, () => fileFollowUp(job, f)) }, cardIcon("M3 8.5l3.2 3.2L13 4.8")),
      h("button", { class: "icon", "aria-label": "Open issue",
        title: "Open issue: edit it on GitHub's new-issue page before submitting",
        onclick: () => openExternal(f.new_issue_url) }, cardIcon("M10.6 2.4l3 3L6 13H3v-3zM9 4l3 3")),
      h("button", { class: "icon", "aria-label": "Dismiss", title: "Dismiss this suggestion",
        onclick: (e) => act(e.currentTarget, () => setFollowUp(job, f, "dismissed")) }, cardIcon("M4 4l8 8M12 4l-8 8"))));
}

// Where a pull request queued from outside the factory stands, in words.
function outsideStatus(pr) {
  if (pr.status === "needs-you") return { tone: "bad", text: "Not merged", why: pr.problem };
  if (pr.merge_position === 0) {
    const phase = { sync: `bringing in ${(S.state && S.state.config.base_branch) || "the base"}`,
      checks: "waiting for the checks" }[pr.merge_phase];
    return { tone: "info", text: phase ? `Merging now · ${phase}` : "Merging now" };
  }
  if (typeof pr.merge_position === "number") {
    return { tone: "idle", text: `Waiting for its turn (${ordinal(pr.merge_position + 1)})` };
  }
  return { tone: "idle", text: "Waiting for its turn" };
}

// A pull request made outside the factory and queued with `factory queue-pr`. No agent works on it: on its turn
// the factory brings in the base, waits for its checks and merges it. Remove takes it out of the queue; Try again
// puts one that needed you back at the end.
function outsideCard(pr) {
  const status = outsideStatus(pr);
  const button = (label, path, cls) => h("button", { type: "button", class: `small${cls ? ` ${cls}` : ""}`,
    "aria-label": `${label} PR #${pr.pr}`, title: `${label} PR #${pr.pr}`,
    onclick: (e) => act(e.currentTarget, () => api("POST", repoPath(`/outside-prs/${pr.pr}/${path}`))) }, label);
  return h("div", { class: "card outside" },
    h("div", { class: "line1" },
      h("a", { class: "pr", href: pr.url, target: "_blank", rel: "noopener" }, `PR #${pr.pr} ↗`),
      pr.author ? h("span", { class: "by", title: `by ${pr.author}` }, pr.author) : null,
      h("span", { class: "spacer" }),
      h("span", { class: "pill", title: "Made outside the factory and queued with factory queue-pr: no agent works on it" },
        "outside")),
    h("div", { class: "title", title: pr.title }, pr.title),
    h("div", { class: `cta ${status.tone}`, title: status.why || null }, status.text,
      status.why ? h("span", { class: "why" }, status.why) : null),
    h("div", { class: "actions" },
      pr.status === "needs-you" ? button("Try again", "retry", "primary") : null,
      button("Remove", "remove")));
}

// The issue a follow-up was filed as: a link when its URL is GitHub's (https), otherwise plain text.
const filedIssue = (f) => (String(f.issue_url || "").startsWith("https://")
  ? h("a", { href: f.issue_url, target: "_blank", rel: "noopener" }, `#${f.issue}`)
  : h("span", {}, `#${f.issue}`));

// Filed and dismissed suggestions: a link to the filed issue, or Restore; shown only when there are any.
function handledSuggestions(items) {
  if (!items.length) return null;
  return keptDetails("handled", { class: "handled" }, h("summary", {}, `Filed and dismissed (${items.length})`),
    items.map(({ job, f }) => h("div", { class: "handled-item" },
      h("div", { class: "title", title: f.title }, f.title),
      h("div", { class: "meta" }, h("span", { class: "pill" }, f.status), jobLink(job), h("span", { class: "spacer" }),
        f.issue ? filedIssue(f)
          : h("button", { class: "small", onclick: (e) => act(e.currentTarget, () => setFollowUp(job, f, "open")) },
            "Restore")))));
}

// `opts` goes to the Queue column's cards: only the board passes { reorder: true }.
const cardsFor = (key, items, opts = {}) => (key === "queue"
  ? items.map((issue, index) => issueCard(issue, { ...opts, index, count: items.length }))
  : key === "suggested" ? items.map(suggestionCard)
    : items.slice(0, key === "done" ? 30 : undefined).map((item) => (item.kind === "outside" ? outsideCard(item) : jobCard(item))));

// The front page: one column per bucket. Columns are built once so each keeps its scroll position.
function renderKanban(groups) {
  const root = $("kanban");
  if (!root.children.length) {
    fill(root, COLUMNS.map((c) => h("section", { class: `column ${c.key}`, dataset: { col: c.key } },
      h("header", { class: "column-head" },
        c.key === "done" ? h("button", { type: "button", class: "small ghost done-toggle", "aria-controls": "done-body",
          onclick: toggleDone }) : null,
        h("i", { class: "dot" }), h("h2", {}, c.title), h("span", { class: "count" }), h("span", { class: "caption" }),
        c.key === "queue" ? h("button", { type: "button", class: "small ghost", id: "queue-reset", hidden: true,
          title: "Go back to the default order: prerequisites first, then by issue number",
          onclick: (e) => resetQueueOrder(e.currentTarget) }, "Reset order") : null),
      h("div", { class: "column-body", id: c.key === "done" ? "done-body" : null }))));
  }
  // a move or a live update rebuilds the cards: put keyboard focus back on the same control afterwards
  const focused = root.contains(document.activeElement) ? document.activeElement.closest("[data-focus]") : null;
  const focusKey = focused ? focused.getAttribute("data-focus") : null;
  root.classList.toggle("no-done", !S.showDone);
  const st = S.state;
  const captions = st ? {
    running: `${Object.values(S.jobs).filter(holdsSlot).length}/${st.config.concurrency} slots`,
    done: groups.done.length ? fmtUSD(groups.done.reduce((a, j) => a + j.totals.cost_usd, 0)) : "",
  } : {};
  for (const c of COLUMNS) {
    const col = root.querySelector(`[data-col="${c.key}"]`);
    const items = groups[c.key];
    col.querySelector(".count").textContent = items.length;
    col.querySelector(".caption").textContent = captions[c.key] || "";
    if (c.key === "done") {
      col.classList.toggle("collapsed", !S.showDone);
      const toggle = col.querySelector(".done-toggle");
      const n = items.length;
      const label = S.showDone ? "Hide the Done column" : `Show the Done column (${n} ${n === 1 ? "job" : "jobs"})`;
      fill(toggle, h("span", { class: "done-glyph" }, S.showDone ? "»" : "«"));
      toggle.setAttribute("aria-expanded", String(S.showDone));
      toggle.setAttribute("aria-label", label);
      toggle.title = label;
      const body = col.querySelector(".column-body");
      body.hidden = !S.showDone;
      if (!S.showDone) {  // collapsed to a strip: no cards for a column nobody sees
        fill(body);
        continue;
      }
    }
    const empty = c.key === "queue" ? queueEmpty() : c.empty;
    fill(col.querySelector(".column-body"), items.length ? cardsFor(c.key, items, { reorder: true })
      : h("div", { class: "none" }, empty), c.key === "suggested" ? handledSuggestions(groups.handled) : null);
  }
  $("queue-reset").hidden = !S.queueOrder.length;
  let refocus = focusKey && root.querySelector(`[data-focus="${focusKey}"]`);
  if (refocus && refocus.disabled) {  // Move up on the new first card: Move down instead, and the other way round
    const [dir, n] = focusKey.split("-");
    refocus = root.querySelector(`[data-focus="${dir === "up" ? "down" : "up"}-${n}"]`);
  }
  if (refocus && !refocus.disabled) refocus.focus({ preventScroll: true });
}

// Opens the board's Done column, or collapses it to a narrow strip after the other columns.
function toggleDone() {
  S.showDone = !S.showDone;
  remember("factory.done", S.showDone ? "shown" : "hidden");
  renderKanban(grouped());
  $("kanban").querySelector(".done-toggle").focus();
}

// The job view's side list: the same buckets, stacked, most urgent first.
function renderRail(groups) {
  const group = (key) => {
    const c = COLUMNS.find((col) => col.key === key);
    const items = groups[key];
    return h("section", { class: "group" }, h("h2", {}, h("span", {}, c.title), h("span", {}, items.length)),
      items.length ? cardsFor(key, items) : h("div", { class: "fine" }, key === "queue" ? queueEmpty() : c.empty));
  };
  const board = $("board");
  const scroll = board.scrollTop;
  const open = S.railOpen;
  document.querySelector(".layout").classList.toggle("rail-collapsed", !open);
  const label = open ? "Hide the job list" : "Show the job list";
  fill(board,
    h("div", { class: "rail-head" },
      h("a", { class: "back", href: frontHash() }, `← ${FRONT_VIEWS[S.front].label}`),
      h("button", { type: "button", class: "small ghost rail-toggle", "aria-expanded": String(open),
        "aria-controls": "rail-groups", title: label, "aria-label": label, onclick: toggleRail }, open ? "«" : "»")),
    // Collapsed, the groups stay empty, so live updates build no cards.
    h("div", { id: "rail-groups", hidden: !open },
      open ? [group("running"), group("merging"), group("waiting"), group("queue"), groups.done.length ? group("done") : null] : null));
  board.scrollTop = scroll;
}

// Expands or collapses the side list, leaving the open job and its run stream alone.
function toggleRail() {
  S.railOpen = !S.railOpen;
  remember("factory.rail", S.railOpen ? "open" : "closed");
  renderRail(grouped());
  $("board").querySelector(".rail-toggle").focus();
}

function renderBoard() {
  renderStats();
  if (S.selected) renderRail(grouped());
  else if (S.view === "graph") renderGraph();
  else renderKanban(grouped());
}

// ---- graph -----------------------------------------------------------------------

// The graph's nodes by issue number: queued issues, unfinished jobs, then (faded) anything else an edge names.
// An issue with a job is shown as its latest job.
function graphNodes() {
  const jobFor = {};
  for (const job of Object.values(S.jobs)) {
    if (!jobFor[job.issue] || job.id > jobFor[job.issue].id) jobFor[job.issue] = job;
  }
  const issueFor = Object.fromEntries(S.issues.map((i) => [i.number, i]));
  const nodes = new Map();
  const add = (n, faded) => {
    if (!nodes.has(n)) nodes.set(n, { number: n, issue: issueFor[n] || null, job: jobFor[n] || null, faded });
  };
  for (const issue of S.issues) add(issue.number, false);
  for (const job of Object.values(S.jobs)) if (bucket(job) !== "done") add(job.issue, false);
  for (const e of S.deps.edges) {
    add(e.requires, true);
    add(e.issue, true);
  }
  return nodes;
}

function edgeText(e) {
  const issue = S.issues.find((i) => i.number === e.issue);
  const b = issue && (issue.blocked_by || []).find((x) => x.issue === e.requires);
  return `#${e.issue} requires #${e.requires}${b ? `: ${b.reason}` : ""}`;
}

function graphNode(node, pos) {
  const { number, issue, job, faded } = node;
  const blocked = (issue && issue.blocked_by) || [];
  const bare = faded && !job;  // only known as an edge's end: just its number
  const open = job ? {
    role: "button",
    tabindex: "0",
    onclick: () => selectJob(job.id),
    onkeydown: (e) => { if (e.key === "Enter" && e.target === e.currentTarget) selectJob(job.id); },
  } : {};
  let title = null;
  if (job) title = h("div", { class: "title", title: job.title }, job.title);
  else if (issue) title = h("a", { class: "title", href: issue.url, target: "_blank", rel: "noopener", title: issue.title }, issue.title);
  return h("div", {
      class: `gnode ${job ? bucket(job) : "queue"}${faded ? " faded" : ""}${job && isBeside(job.id) ? " beside" : ""}`,
      style: pos ? `left:${pos.x}px;top:${pos.y}px;width:${GRAPH_NODE_W}px;height:${pos.h}px` : null,
      dataset: { n: number, focus: `n${number}` },
      ...open,
    },
    h("div", { class: "line1" },
      h("span", { class: "id" }, `#${number}`),
      h("span", { class: "spacer" }),
      bare ? null : job ? stagePill(job) : h("span", { class: "pill" }, "queued"),
      !job && issue ? h("button", { class: "small", dataset: { focus: `r${number}` },
        onclick: (e) => runIssue(issue, e.currentTarget) }, "Run") : null),
    bare ? null : title,
    blocked.length ? h("div", { class: "blockers" }, blocked.map((b) => blockerChip(b, number))) : null);
}

// app.css's touch layout (a phone, upright or sideways), where a graph node's top line and chips are 44px tall
const TOUCH = "(max-width: 600px), (max-width: 900px) and (max-height: 500px)";
const TOUCH_LINE_EXTRA = 20;  // the top line: 44px instead of 24
const TOUCH_CHIP_H = 48;  // a 44px chip and the 4px gap above it, instead of GRAPH_CHIP_H
// turning a phone can cross into or out of it: lay the graph out again for the new sizes
matchMedia(TOUCH).addEventListener("change", () => { if (S.view === "graph") renderGraph(); });

// The front page's other view: issues in columns by dependency depth, arrows from prerequisite to dependent.
function renderGraph() {
  const root = $("graph");
  const { scrollLeft, scrollTop } = root;
  // live updates rebuild the graph: put keyboard focus back on the same node, Run button or arrow afterwards
  const focused = root.contains(document.activeElement) ? document.activeElement.closest("[data-focus]") : null;
  const focusKey = focused ? focused.getAttribute("data-focus") : null;
  const nodes = graphNodes();
  const edges = S.deps.edges;
  // blocker chips stack one per line, so a node is as tall as its chips need and every chip shows in full; on a
  // phone its top line and each chip are a 44px tap target (app.css), so the node grows to match
  const touch = !EMBED && matchMedia(TOUCH).matches;  // not in a VS Code tab, however narrow
  const nodeH = GRAPH_NODE_H + (touch ? TOUCH_LINE_EXTRA : 0);
  const chipH = touch ? TOUCH_CHIP_H : GRAPH_CHIP_H;
  const heights = {};
  for (const [n, { issue }] of nodes) heights[n] = nodeH + ((issue && issue.blocked_by) || []).length * chipH;
  // with a saved queue order, queued issues keep the Queue column's order within each column and the strip
  const rank = S.queueOrder.length ? Object.fromEntries(grouped().queue.map((i, k) => [i.number, k])) : undefined;
  const layout = graphLayout([...nodes.keys()], edges, heights, rank);
  const els = new Map();
  const edgeEls = [];
  const tipHint = "Hover over, tap or tab to an arrow to read it.";
  const tip = h("div", { class: "graph-tip", role: "status" }, tipHint);
  const highlight = (n, on) => {
    els.get(n).classList.toggle("hl", on);
    for (const { e, el } of edgeEls) {
      if (e.issue !== n && e.requires !== n) continue;
      el.classList.toggle("hl", on);
      els.get(e.issue === n ? e.requires : e.issue).classList.toggle("hl", on);
    }
  };
  const nodeEl = (n, pos) => {
    const el = graphNode(nodes.get(n), pos);
    for (const [type, on] of [["mouseenter", true], ["mouseleave", false], ["focusin", true], ["focusout", false]]) {
      el.addEventListener(type, () => highlight(n, on));
    }
    els.set(n, el);
    return el;
  };
  const cards = layout.columns.flat().map((n) => nodeEl(n, layout.positions[n]));
  const strip = layout.strip.map((n) => nodeEl(n, null));

  const mid = GRAPH_GAP_X / 2;
  const lines = edges.map((e) => {
    const a = layout.positions[e.requires];
    const b = layout.positions[e.issue];
    const x1 = a.x + GRAPH_NODE_W;
    const y1 = a.y + a.h / 2;
    const x2 = b.x;
    const y2 = b.y + b.h / 2;
    const d = `M${x1} ${y1} C${x1 + mid} ${y1} ${x2 - mid} ${y2} ${x2} ${y2}`;
    const text = edgeText(e);
    const ends = (on) => {
      el.classList.toggle("hl", on);
      els.get(e.issue).classList.toggle("hl", on);
      els.get(e.requires).classList.toggle("hl", on);
      tip.textContent = on ? text : tipHint;
    };
    const el = svg("g", {
        class: "edge", tabindex: "0", role: "img", "aria-label": text, "data-focus": `e${e.requires}-${e.issue}`,
        onmouseenter: () => ends(true), onmouseleave: () => ends(false), onfocus: () => ends(true), onblur: () => ends(false),
        onclick: () => el.focus(),  // a tap focuses it, so the tip reads it out on a phone too
      },
      svg("title", {}, text),
      svg("path", { class: "hit", d }),
      svg("path", { class: "line", d }));
    edgeEls.push({ e, el });
    return el;
  });
  const arrow = (id) => svg("marker", { id, viewBox: "0 0 10 10", refX: "9", refY: "5", markerWidth: "7", markerHeight: "7",
    orient: "auto-start-reverse" }, svg("path", { d: "M0 0L10 5L0 10z" }));

  fill(root,
    S.deps.cycles.map((c) => h("p", { class: "graph-note" },
      `Dependency cycle among ${c.map((n) => `#${n}`).join(", ")}: those declarations are ignored.`)),
    edges.length ? [
      tip,
      h("div", { class: "graph-canvas", style: `width:${layout.width}px;height:${layout.height}px` },
        svg("svg", { width: layout.width, height: layout.height },
          svg("defs", {}, arrow("graph-arrow"), arrow("graph-arrow-hl")), lines),
        cards),
    ] : h("div", { class: "graph-empty" }, "No dependencies between queued issues. A line ", h("code", {}, "Depends on #N"),
      " or ", h("code", {}, "Blocked by #N"), " in an issue's body declares one."),
    h("section", { class: "graph-strip", "aria-label": "Issues with no dependencies" },
      h("h2", {}, "No dependencies"),
      strip.length ? h("div", { class: "strip-nodes" }, strip)
        : h("div", { class: "none" }, edges.length ? "Every issue here has a dependency." : queueEmpty())));
  root.scrollLeft = scrollLeft;
  root.scrollTop = scrollTop;
  const refocus = focusKey && root.querySelector(`[data-focus="${focusKey}"]`);
  if (refocus) refocus.focus({ preventScroll: true });
}

// ---- detail ----------------------------------------------------------------------

// The address says what is showing: #/r/<repo> is that repository's board, #/r/<repo>/graph its
// dependency graph, #/r/<repo>/pipeline its pipeline as its config sets it up, #/r/<repo>/usage its tokens,
// cost and time, #/r/<repo>/tests its checks and how they have gone, #/r/<repo>/feedback what its runs tell you
// about the setup (the old #/r/<repo>/denials address goes there), and #/r/<repo>/job/<id> one of its jobs.
// #/settings belongs to no repository: the machine's list of repositories and its config.toml.
function selectJob(id) {
  location.hash = id ? here(`/job/${encodeURIComponent(id)}`) : frontHash();
}

// The front view last shown: where a job's back link goes, and what a repository's tab opens.
const frontRest = () => FRONT_VIEWS[S.front].rest;
const frontHash = () => here(frontRest());

// The front view last chosen, so an address that names no view opens it again.
const savedView = () => (isFront(recall("factory.view")) ? recall("factory.view") : "board");

// The views an address names after the repository: every front view but the board, and the old denials.
const NAMED_VIEWS = [...Object.keys(FRONT_VIEWS).filter((v) => FRONT_VIEWS[v].rest), "denials"].join("|");

function route() {
  if (location.hash === "#/settings") {  // the machine's, not a repository's: no redirect, and the tabs stay but none is selected
    const opening = S.view !== "settings";
    S.view = document.body.dataset.view = "settings";
    showBrowserWarning();
    renderRepos();
    if (opening) renderSettings();
    else renderSettingsRepos();
    return;
  }
  let name = null;
  let id = null;
  let view = null;
  const m = location.hash.match(new RegExp(`^#/r/([^/]+)(?:/(job)/([^/]+)|/(${NAMED_VIEWS}))?$`));
  const old = location.hash.match(/^#\/(?:job\/([^/]+)|(graph|tests|feedback|denials))$/);  // an address from before there were repositories
  try {
    if (m) {
      name = decodeURIComponent(m[1]);
      if (m[2]) id = decodeURIComponent(m[3]);
    } else if (old && old[1]) {
      id = decodeURIComponent(old[1]);
    }
  } catch {
    id = null;
  }
  if (id) view = "job";
  else if (m) view = m[4] || "board";
  else view = (old && old[2]) || savedView();  // no view in the address: the front view last chosen
  if (view === "denials") view = "feedback";  // the old Denials page is now the Feedback view's first section

  if (S.booted && !S.repos[name]) {  // no repository in the address, or one that isn't on the list
    if (name) [id, view] = [null, savedView()];
    const last = recall("factory.repo");
    name = S.repos[last] ? last : S.order[0] || null;
  }
  showRepo(name);
  if (S.booted) {
    const r = S.repos[name];
    if (!r || !r.state) [id, view] = [null, "blank"];
    const rest = view === "job" ? `/job/${encodeURIComponent(id)}` : isFront(view) ? FRONT_VIEWS[view].rest : "";
    if (name && location.hash !== here(rest)) history.replaceState(null, "", here(rest));
  }
  S.view = document.body.dataset.view = view;
  showBrowserWarning();
  if (isFront(view)) {
    S.front = view;
    remember("factory.view", view);
  }
  renderRepos();
  if (view === "blank") {
    renderStats();
    renderBlank();
    return;
  }
  if (view === "feedback") {
    renderFeedback();
    return;
  }
  if (view === "usage") {
    renderUsage();
    return;
  }
  if (view === "pipeline") {
    renderStats();
    renderPipeline();
    return;
  }
  if (view === "tests") {
    renderTests();
    return;
  }
  if (S.selected !== id) {
    S.selected = id;
    S.run = null;
    S.file = null;
    S.actionKey = null;
    closeRunStream();
    buildDetail();
  }
  renderBoard();
  loadQueue(false);
}

function buildDetail() {
  const job = S.jobs[S.selected];
  const detail = $("detail");
  if (!job) {
    fill(detail, h("div", { class: "empty" }, S.state ? "There is no job with that id. " : "Loading… ",
      JOB_TAB ? null : h("a", { href: frontHash() }, FRONT_VIEWS[S.front].back)));
    return;
  }
  const tabs = ["live", "files", "usage", "activity"];
  fill(detail,
    h("div", { class: "detail-head" },
      h("div", { id: "d-title" }), h("div", { id: "d-track" }), h("div", { id: "d-kpis", class: "kpis" }),
      h("div", { id: "d-leaks" }), h("div", { id: "d-banner" }), h("div", { id: "d-actions", class: "actions" }),
      h("div", { id: "d-comments" }), h("div", { id: "d-changes" })),
    h("nav", { class: "tabs" }, tabs.map((t) =>
      h("button", { class: `tab${S.tab === t ? " active" : ""}`, dataset: { tab: t }, onclick: () => setTab(t) },
        { live: "Live", files: "Files", usage: "Usage", activity: "Activity" }[t]))),
    h("div", { id: "d-body", class: "tab-body" }),
  );
  askComments();
  renderDetail(true);
}

function setTab(t) {
  S.tab = t;
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === t));
  if (t !== "live") closeRunStream();
  renderBody(true);
}

// What a person did to a job (job.actions), and who: a Tailscale login, or null for this computer.
const ACTED = { run: "run", answer: "answered", feedback: "feedback", reject: "rejected",
                merge: "merge requested", cancel: "cancelled", resume: "resumed",
                pause: "pause requested", unpause: "pause withdrawn" };
const actedText = (a) => `${ACTED[a.action] || a.action} by ${a.by ?? "this computer"}`;

function renderDetail(full) {
  const job = S.jobs[S.selected];
  if (!job || !$("d-title")) return;
  const lastAction = (job.actions || []).at(-1);
  fill($("d-title"), 
    h("div", { class: "row" }, h("h2", {}, job.title), stagePill(job)),
    h("div", { class: "links" },
      h("span", { class: "id" }, job.id),
      h("a", { href: job.issue_url, target: "_blank", rel: "noopener" }, `Issue #${job.issue} ↗`),
      job.pr_url ? h("a", { href: job.pr_url, target: "_blank", rel: "noopener" }, `PR #${job.pr} ↗`) : null,
      h("span", {}, job.branch),
      lastAction ? h("span", { class: "acted", title: lastAction.at }, actedText(lastAction)) : null),
  );
  fill($("d-track"), track(job, true));
  const t = job.totals;
  const agentRuns = job.runs.filter((r) => r.kind === "agent").length;
  fill($("d-kpis"), 
    h("div", { class: "kpi" }, h("b", {}, fmtUSD(t.cost_usd)), h("span", {}, "API-equivalent")),
    h("div", { class: "kpi" }, h("b", {}, fmtN(tokens(t))), h("span", {}, "tokens")),
    h("div", { class: "kpi" }, h("b", {}, job.round ? `${job.round}/${job.round_limit}` : "–"), h("span", {}, "round")),
    h("div", { class: "kpi" }, h("b", {}, agentRuns), h("span", {}, "agent runs")),
    h("div", { class: "kpi" }, h("b", {}, since(job.started, job.ended)), h("span", {}, "elapsed")),
    job.reviewers ? h("div", { class: "kpi" },
      h("b", {}, Object.entries(job.reviewers).map(([r, m]) => `${r}·${m}`).join("  ")), h("span", {}, "reviewers")) : null,
  );
  renderLeaks(job);
  renderBanner(job);
  renderActions(job);
  if (full) renderComments(job);
  renderChanges(job);
  renderBody(full);
}

// ---- line comments from the editor's diff (embedded only) ----

// Embedded with a parent that has spoken: ask the editor for the shown job's unsent comments. Its answer, and every
// change after, comes as a comments message.
function askComments() {
  if (!(EMBED && parentOrigin) || !S.selected) return;
  if (!S.comments || S.comments.repo !== S.repo || S.comments.job !== S.selected) S.comments = null;
  postToParent({ type: "showComments", repo: S.repo, job: S.selected });
}

// The shown job's unsent comments: empty when not embedded, before the parent has spoken or before its answer.
function unsentComments(job) {
  if (!(EMBED && parentOrigin)) return [];
  const c = S.comments;
  return c && c.repo === S.repo && c.job === job.id ? c.list : [];
}

// The commits of the job's last /changes, or null before they are known.
function changeShas(job) {
  const s = S.changeShas;
  return s && s.repo === S.repo && s.job === job.id ? s : null;
}

function renderComments(job) {
  const el = $("d-comments");
  if (!el) return;
  const known = EMBED && parentOrigin && S.comments && S.comments.repo === S.repo && S.comments.job === job.id;
  if (!known) return fill(el);
  const list = unsentComments(job);
  const shas = changeShas(job);
  // the old side of a renamed file is under its new path in the job's changed files
  const reviewPath = (c) => (c.side === "old" && shas && shas.renamed.has(c.path) ? shas.renamed.get(c.path) : c.path);
  fill(el, h("section", { class: "comments" },
    h("div", { class: "comments-head" }, list.length
      ? `${list.length} unsent comment${list.length === 1 ? "" : "s"}`
      : "No unsent comments. Comments written in the job's diff in the editor show here until they are sent."),
    list.length ? h("ul", { class: "comments-list" }, list.map((c) => h("li", {},
      h("div", { class: "comment-where" },
        h("span", { class: "comment-place" }, commentPlace(c)),
        earlierRound(c, shas) ? h("span", { class: "comment-earlier" }, "Written on an earlier round") : null),
      h("div", { class: "comment-text" }, c.text),
      h("div", { class: "buttons" },
        h("button", { type: "button", class: "small",
          onclick: () => postToParent(reviewMessage(S.repo, job.id, reviewPath(c))) }, "Open"),
        h("button", { type: "button", class: "small",
          onclick: () => postToParent({ type: "deleteComment", repo: S.repo, job: job.id, id: c.id }) }, "Delete")))))
      : null));
}

// The files the job's branch changes since its merge-base with the base. Fetched again only when the job moves
// on (stage, round, a run finishing), not on every note; the open/closed state stays while on the same job.
const CHANGE_STATUS = { added: "A", modified: "M", deleted: "D", renamed: "R" };

async function renderChanges(job) {
  const el = $("d-changes");
  const finished = job.runs.filter((r) => r.status !== "running").length;
  const inEditor = EMBED && !!parentOrigin;  // VS Code mode: Review and file rows open the editor's diff
  const key = `${job.id}:${job.stage}:${job.round}:${job.active}:${finished}:${inEditor}:${!!job.pr_url}`;
  if (el.dataset.key === key) return;
  const sameJob = el.dataset.job === job.id;
  el.dataset.key = key;
  el.dataset.job = job.id;
  let details = sameJob ? el.querySelector("details.changes") : null;
  if (!details) {
    details = h("details", { class: "changes", open: true }, h("summary", {}, "Changed files"), h("div", { class: "changes-body" }));
    fill(el, details);
  }
  const [summary, body] = [details.querySelector("summary"), details.querySelector(".changes-body")];
  let data;
  try {
    data = await api("GET", repoPath(`/jobs/${encodeURIComponent(job.id)}/changes`));
  } catch (e) {
    if (S.selected !== job.id || el.dataset.key !== key) return;
    fill(summary, "Changed files");
    fill(body, h("p", { class: "fine" }, `The changed files couldn't be loaded: ${e.message}`));
    return;
  }
  if (S.selected !== job.id || el.dataset.key !== key) return;
  if (data.available && data.base && data.head) {  // what the unsent comments' commits are compared with
    S.changeShas = { repo: S.repo, job: job.id, base: data.base.sha, head: data.head.sha,
                     renamed: new Map(data.files.filter((f) => f.old_path).map((f) => [f.old_path, f.path])) };
    renderComments(job);
  }
  const t = data.totals;
  fill(summary, "Changed files",
    data.available && t.files ? h("span", { class: "changes-totals" },
      `${t.files} ${t.files === 1 ? "file" : "files"} changed, `,
      h("span", { class: "add" }, `+${t.additions}`), " ", h("span", { class: "del" }, `−${t.deletions}`)) : null);
  if (!data.available) return fill(body, h("p", { class: "fine" }, data.message));
  if (!data.files.length) return fill(body, h("p", { class: "fine" }, "The branch doesn't change any files yet."));
  const review = inEditor
    ? h("button", { type: "button", class: "small change-review",
      onclick: () => postToParent(reviewMessage(S.repo, job.id)) }, "Review changes")
    : prFilesUrl(job.pr_url) ? h("button", { type: "button", class: "small change-review",
      onclick: () => openExternal(prFilesUrl(job.pr_url)) }, "Review changes") : null;
  const pathText = (f) => f.old_path ? `${f.old_path} → ${f.path}` : f.path;
  fill(body, review, h("ul", { class: "changes-list" }, data.files.map((f) => h("li", {},
    h("span", { class: `change-status ${f.status}`, title: f.status }, CHANGE_STATUS[f.status] || f.status),
    inEditor && !f.binary
      ? h("button", { type: "button", class: "change-path change-open",
        onclick: () => postToParent(reviewMessage(S.repo, job.id, f.path)) }, pathText(f))
      : h("span", { class: "change-path" }, pathText(f)),
    f.binary ? h("span", { class: "change-counts" }, "binary")
      : h("span", { class: "change-counts" }, h("span", { class: "add" }, `+${f.additions}`), " ",
        h("span", { class: "del" }, `−${f.deletions}`))))));
}

function renderLeaks(job) {
  const leaks = job.token_leaks || [];
  fill($("d-leaks"), leaks.length ? h("div", { class: "banner" },
    "The agents' Claude login token appeared in the output of ",
    leaks.map((l) => `${l.run} · ${l.step} · ${l.agent}`).join(", "),
    ". It was replaced with [redacted] everywhere, but revoke it: run claude setup-token, then factory token.") : null);
}

async function renderBanner(job) {
  const el = $("d-banner");
  if (job.error && RUNNING.includes(job.stage)) {
    fill(el, h("div", { class: "banner" }, job.error));
  } else if (job.stage === "approved") {
    fill(el, h("div", { class: "banner info" },
      `Approved. Merge PR #${job.pr} here or on GitHub to finish, or send feedback for another round.`));
  } else if (job.merge_phase === "base" && job.merge_hold) {
    const hold = job.merge_hold;
    const url = (hold.checks[0] || {}).url;
    fill(el, h("div", { class: "banner info" },
      `Waiting for ${hold.base}'s checks: ${hold.checks.map((c) => c.name).join(", ")} fail on ${hold.base} at `
      + `${hold.commit.slice(0, 7)} too. The factory merges this PR once they pass.`,
      url ? [" ", h("a", { href: url, target: "_blank", rel: "noopener" }, "See the failing run ↗")] : null));
  } else if (onHold(job)) {
    const waits = (job.requires || []).map((n) => `#${n}`).join(", ") || "other work";
    fill(el, h("div", { class: "banner info" },
      `On hold: this issue builds on ${waits}, which isn't merged yet. The job starts again by itself once it is.`));
  } else if (job.stage === "needs-human" || job.stage === "needs-info") {
    const file = job.stage === "needs-human" ? "decision.md" : "intake.md";
    const key = `${job.id}:${job.stage}:${job.updated}`;
    if (el.dataset.key === key) return;
    el.dataset.key = key;
    try {
      const text = await api("GET", repoPath(`/jobs/${job.id}/files/${file}`));
      const section = job.stage === "needs-human" ? "## For the human" : "## Questions";
      const body = text.includes(section) ? text.split(section)[1].split("\n## ")[0].trim() : text.split("\n").slice(1).join("\n").trim();
      fill(el, h("div", { class: "banner info" },
        job.stage === "needs-human" ? "Needs your decision: " : "Asked the author: ", "\n", body,
        approveEscalation(job) ? "\n\nWhat you can do: Approve & merge to merge it as it is, Feedback for another "
          + "round, or Reject." : null));
    } catch {
      fill(el, );
    }
  } else {
    el.dataset.key = "";
    fill(el, );
  }
}

// `allowEmpty()` says whether empty text may go (feedback with line comments may); the field clears once `onSubmit`
// succeeds.
function textForm(placeholder, submitLabel, onSubmit, cancel, { allowEmpty = () => false } = {}) {
  // on a phone the keyboard slides up over the page: once it is up, bring the field back into sight
  const ta = h("textarea", { placeholder, onfocus: () => setTimeout(() => ta.scrollIntoView({ block: "nearest" }), 300) });
  const submit = h("button", {
    class: "primary",
    onclick: (e) => act(e.currentTarget, async () => {
      if (!ta.value.trim() && !allowEmpty()) throw new Error("Write something first.");
      await onSubmit(ta.value);
      ta.value = "";
    }),
  }, submitLabel);
  return h("div", { class: "action-form" }, ta, h("div", { class: "buttons" }, submit, cancel || null));
}

function renderActions(job) {
  const key = `${job.id}:${job.stage}:${job.active}:${!!job.error}:${!!job.pause_requested}:${approveEscalation(job)}`;
  if (S.actionKey === key) return;
  S.actionKey = key;
  const el = $("d-actions");
  const post = (path, body) => api("POST", repoPath(`/jobs/${job.id}/${path}`), body);
  const btn = (label, path, cls) => h("button", { class: cls || "", onclick: (e) => act(e.currentTarget, () => post(path)) }, label);
  const rejectToggle = () => {
    const holder = h("div", { class: "action-form", style: "display:none" });
    const toggle = h("button", { class: "danger", onclick: () => {
      holder.style.display = holder.style.display === "none" ? "grid" : "none";
    } }, "Reject…");
    holder.append(textForm("Why reject it? This is posted on the issue, its PR is closed and the factory labels are removed.",
      "Reject job", (text) => post("reject", { text })));
    return [toggle, holder];
  };
  // A merge prompt's first line: how many comments are unsent when it opens, hidden when none are.
  const unsentLine = () => h("p", { class: "unsent-note", hidden: true });
  const opened = (holder, note) => {
    const text = unsentNote(unsentComments(job).length);
    fill(note, text);
    note.hidden = !text;
    holder.style.display = "grid";
  };
  const mergeToggle = () => {
    const holder = h("div", { class: "action-form", style: "display:none" });
    const note = unsentLine();
    const toggle = h("button", { class: "primary", onclick: () => {
      if (holder.style.display === "none") opened(holder, note);
      else holder.style.display = "none";
    } }, `Merge PR #${job.pr}…`);
    holder.append(note,
      `Merge PR #${job.pr} into ${job.base}? The factory merges ${job.base} into the branch, waits for the PR's `
        + "checks, has the merger agent fix a conflict or a failing check, then merges. "
        + "A merge can't be undone from here.",
      h("div", { class: "buttons" },
        h("button", { class: "primary", onclick: (e) => act(e.currentTarget, () => post("merge")) }, "Confirm merge"),
        h("button", { onclick: () => { holder.style.display = "none"; } }, "Keep it")));
    return [toggle, holder];
  };
  const approveToggle = () => {
    const holder = h("div", { class: "action-form", style: "display:none" });
    const note = unsentLine();
    const toggle = h("button", { class: "primary", onclick: () => {
      if (holder.style.display === "none") opened(holder, note);
      else holder.style.display = "none";
    } }, "Approve & merge…");
    holder.append(note,
      `Merge PR #${job.pr} into ${job.base} as it is, without another review? It goes through the merge step: `
        + `the factory merges ${job.base} into the branch, waits for the PR's checks and has the merger agent fix a `
        + "conflict or a failing check, then merges. A merge can't be undone from here.",
      h("div", { class: "buttons" },
        h("button", { class: "primary", onclick: (e) => act(e.currentTarget, () => post("approve")) },
          "Confirm approve & merge"),
        h("button", { onclick: () => { holder.style.display = "none"; } }, "Keep it")));
    return [toggle, holder];
  };
  const parts = [];
  if (job.active) {
    const pause = cardPauseAction(job);
    if (pause && pause.path === "unpause") parts.push(h("div", { class: "cta idle" }, `Pausing after ${job.stage}`));
    if (pause) parts.push(btn(pause.label, pause.path));
    parts.push(btn("Cancel", "cancel", "danger"));
  } else if (RUNNING.includes(job.stage)) {
    parts.push(btn("Resume", "resume", "primary"), btn("Cancel", "cancel", "danger"));
  } else if (job.stage === "cancelled" || job.stage === "paused") {
    parts.push(btn(`Resume at ${job.resume_stage}`, "resume", "primary"), ...rejectToggle());
  } else if (onHold(job)) {
    parts.push(btn("Run now, without waiting", "resume", "primary"), ...rejectToggle());
  } else if (job.stage === "needs-info") {
    parts.push(textForm("Answer the questions. This is posted on the issue as you, then intake runs again.",
      "Answer and re-run intake", (text) => post("answer", { text })), ...rejectToggle());
  } else if (job.stage === "needs-human" || job.stage === "approved") {
    if (job.stage === "approved") parts.push(...mergeToggle());
    if (approveEscalation(job)) parts.push(...approveToggle());
    // the unsent line comments go with the text, in one request; once it is accepted the editor drops them
    const sendFeedback = async (text) => {
      const repo = S.repo, list = unsentComments(job);
      await post("feedback", list.length ? { text, comments: sentComments(list) } : { text });
      if (list.length) postToParent({ type: "commentsSent", repo, job: job.id, ids: list.map((c) => c.id) });
    };
    parts.push(textForm("Feedback for the builder. It starts another round with a fresh round budget.",
      "Send feedback to the builder", sendFeedback, null, { allowEmpty: () => unsentComments(job).length > 0 }),
    ...rejectToggle());
  }
  fill(el, ...parts);
}

function renderBody(full) {
  const body = $("d-body");
  const job = S.jobs[S.selected];
  if (!body || !job) return;
  if (S.tab === "live") renderLive(job, full);
  else if (S.tab === "files") { if (full) renderFiles(job); }
  else if (S.tab === "usage") renderJobUsage(job);
  else renderActivity(job);
}

// ---- live tab ---------------------------------------------------------------------

function renderLive(job, full) {
  const body = $("d-body");
  if (full || !$("runs")) {
    fill(body, 
      h("div", { id: "runs", class: "runs" }),
      h("div", { class: "console-wrap" },
        h("div", { class: "console-bar" },
          h("span", { id: "console-title" }, "no run selected"),
          h("label", {}, h("input", { type: "checkbox", id: "follow", checked: S.follow ? true : null,
            onchange: (e) => { S.follow = e.target.checked; } }), "follow latest")),
        h("div", { id: "console", class: "console" }, h("div", { class: "placeholder" }, "Waiting for the first run…"))),
    );
    S.lastSeq = -1;
    const pick = S.run && job.runs.find((r) => r.id === S.run) ? S.run
      : (job.runs.filter((r) => r.status === "running").pop() || job.runs[job.runs.length - 1] || {}).id;
    if (pick) openRun(pick, true);
  }
  renderRuns(job);
}

function renderRuns(job) {
  const el = $("runs");
  if (!el) return;
  const children = [];
  let round = null;
  for (const r of job.runs) {
    if (r.round !== round) {
      round = r.round;
      children.push(h("div", { class: "round-sep" }, round ? `Round ${round}` : "Before building"));
    }
    const usd = r.kind === "agent" ? fmtUSD(r.cost_usd || 0) : "";
    const tok = Object.values(r.usage || {}).reduce((a, u) => a + tokens(u), 0);
    children.push(h("div", {
        class: `run${S.run === r.id ? " selected" : ""}`,
        onclick: () => openRun(r.id),
      },
      h("div", { class: "r1" },
        h("span", { class: `status-dot ${r.status}`, title: r.status }),
        h("span", { class: "agent" }, r.agent),
        r.model ? h("span", { class: "pill" }, r.model) : null,
        r.verdict ? verdictPill(r.step, r.verdict) : null,
        r.resumed ? h("span", { class: "pill", title: "resumed session" }, "resumed") : null),
      h("div", { class: "r2" },
        h("span", {}, r.step),
        since(r.started, r.ended),
        tok ? h("span", {}, `${fmtN(tok)} tok`) : null,
        r.denials && r.denials.length ? h("span", { class: "pill bad", title: r.denials.map((d) => `${d.tool} ${d.input}`).join("\n") }, `${r.denials.length} denied`) : null,
        h("span", { class: "cost" }, usd)),
      r.error ? h("div", { class: "r2", style: "color:var(--bad)" }, r.error.slice(0, 160)) : null,
    ));
  }
  if (!children.length) children.push(h("div", { class: "fine" }, "No runs yet."));
  fill(el, ...children);
}

function closeRunStream() {
  if (S.runES) S.runES.close();
  S.runES = null;
}

function openRun(runId, keepFollow) {
  const job = S.jobs[S.selected];
  if (!job) return;
  if (!keepFollow) {
    const latest = job.runs[job.runs.length - 1];
    S.follow = latest && latest.id === runId;
    const f = $("follow");
    if (f) f.checked = S.follow;
  }
  S.run = runId;
  S.lastSeq = -1;
  closeRunStream();
  const run = job.runs.find((r) => r.id === runId);
  $("console-title").textContent = run ? `${run.agent} · ${run.step} · ${run.session_id || run.id}` : runId;
  fill($("console"), );
  renderRuns(job);
  const es = new EventSource(repoPath(`/jobs/${encodeURIComponent(job.id)}/runs/${encodeURIComponent(runId)}/stream`));
  es.onmessage = (m) => {
    const evt = JSON.parse(m.data);
    if (evt.type === "log") {
      if (evt.seq <= S.lastSeq) return;
      S.lastSeq = evt.seq;
      appendItems(evt.items);
    }
  };
  S.runES = es;
}

function appendItems(items) {
  const con = $("console");
  if (!con) return;
  const atBottom = con.scrollHeight - con.scrollTop - con.clientHeight < 80;
  for (const it of items) {
    let el;
    if (it.k === "tool") el = h("div", { class: "it tool" }, h("b", {}, it.name), it.text);
    else if (it.k === "result") {
      const [first, ...rest] = (it.text || "(no output)").split("\n");
      el = h("details", { class: `result${it.error ? " error" : ""}` },
        h("summary", {}, first.slice(0, 200) + (rest.length ? `  (+${rest.length} lines)` : "")),
        rest.length ? h("div", { class: "it" }, rest.join("\n")) : null);
    } else if (it.k === "output") el = h("div", { class: "it output" }, "structured output\n", it.text);
    else el = h("div", { class: `it ${it.k}${it.error ? " error" : ""}` }, it.text);
    con.append(el);
  }
  if (atBottom) con.scrollTop = con.scrollHeight;
}

// ---- files, usage, activity -----------------------------------------------------------

async function renderFiles(job) {
  const body = $("d-body");
  const list = h("div", { class: "file-list" });
  const view = h("pre", { class: "file-view" }, "Select a file.");
  fill(body, h("div", { class: "pane" }, h("div", { class: "files" }, list, view)));
  const info = await api("GET", repoPath(`/jobs/${job.id}`));
  const show = async (f) => {
    S.file = f;
    list.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b.dataset.f === f));
    view.textContent = await api("GET", repoPath(`/jobs/${job.id}/files/${f}`));
  };
  fill(list, ...info.files.map((f) => h("button", { dataset: { f }, onclick: () => show(f) }, f)));
  if (!info.files.length) list.append(h("div", { class: "fine" }, "No files yet."));
  const first = S.file && info.files.includes(S.file) ? S.file : info.files[0];
  if (first) show(first);
}

function renderJobUsage(job) {
  const rows = [];
  for (const r of job.runs.filter((r) => r.kind === "agent")) {
    const entries = Object.entries(r.usage || {});
    if (!entries.length) rows.push(h("tr", {}, h("td", {}, r.step), h("td", {}, r.round || "–"), h("td", {}, r.agent),
      h("td", {}, r.model), h("td", { class: "n", colspan: 5 }, r.status === "running" ? "running…" : "no usage reported")));
    for (const [model, u] of entries) {
      rows.push(h("tr", {},
        h("td", {}, r.step + (r.status !== "ok" ? ` (${r.status})` : "")), h("td", {}, r.round || "–"), h("td", {}, r.agent),
        h("td", {}, model), h("td", { class: "n" }, fmtN(u.input)), h("td", { class: "n" }, fmtN(u.output)),
        h("td", { class: "n" }, fmtN(u.cache_read)), h("td", { class: "n" }, fmtN(u.cache_write)),
        h("td", { class: "n" }, fmtUSD(u.cost_usd))));
    }
  }
  const t = job.totals;
  fill($("d-body"), h("div", { class: "pane" },
    h("div", { class: "table-wrap" }, h("table", { class: "usage" },
      h("thead", {}, h("tr", {}, ["Step", "Round", "Agent", "Model"].map((c) => h("th", {}, c)),
        ["Input", "Output", "Cache read", "Cache write", "Cost"].map((c) => h("th", { class: "n" }, c)))),
      h("tbody", {}, rows),
      h("tfoot", {}, h("tr", {}, h("td", { colspan: 4 }, "Total"), h("td", { class: "n" }, fmtN(t.input)),
        h("td", { class: "n" }, fmtN(t.output)), h("td", { class: "n" }, fmtN(t.cache_read)),
        h("td", { class: "n" }, fmtN(t.cache_write)), h("td", { class: "n" }, fmtUSD(t.cost_usd)))))),
    h("p", { class: "fine" }, "Priced by Claude Code at API list prices. On a subscription plan this measures usage, not your bill. "
      + "The same table is kept up to date in the PR description.")));
}

function renderActivity(job) {
  const items = (job.activity || []).slice().reverse();
  const acted = (job.actions || []).slice().reverse();
  fill($("d-body"), h("div", { class: "pane" },
    acted.length ? h("h3", { class: "activity-head" }, "Actions") : null,
    acted.length ? h("ul", { class: "activity" }, acted.map((a) =>
      h("li", {}, h("time", { title: a.at }, new Date(a.at).toLocaleTimeString()), h("span", {}, actedText(a))))) : null,
    acted.length ? h("h3", { class: "activity-head" }, "Activity") : null,
    h("ul", { class: "activity" }, items.map((a) =>
      h("li", {}, h("time", { title: a.at }, new Date(a.at).toLocaleTimeString()), h("span", {}, a.text)))),
    items.length ? null : h("div", { class: "fine" }, "Nothing yet.")));
}

// ---- feedback ---------------------------------------------------------------------------

const DENIAL_TONE = { "deny-rule": "bad", allowlist: "warn", classifier: "info" };

// The Feedback view's sections, in order: each loads its own data, and says when it has none or couldn't load it.
const REPORTS = [
  {
    key: "denials",
    title: "Denials",
    load: () => api("GET", repoPath("/denials")),
    error: "Couldn't load the denials",
    isEmpty: (data) => !data.patterns.length,
    empty: "No denials recorded.",
    // Every job's refused tool calls, grouped by pattern.
    render: (data) => {
      const short = (s) => (s.length > 200 ? `${s.slice(0, 200)}…` : s);
      return [
        h("p", { class: "fine" }, `Tool calls the agents were refused, across all jobs, grouped by pattern. `
          + `Permission mode: ${data.mode}. Suggestions are lines you could add to factory/config.toml; `
          + "the factory never changes it."),
        h("div", { class: "table-wrap" }, h("table", { class: "usage denials-table" },
          h("thead", {}, h("tr", {}, ["count", "kind", "pattern", "jobs", "roles", "example", "suggestion"].map((c) =>
            h("th", { class: c === "count" || c === "jobs" ? "n" : null }, c)))),
          h("tbody", {}, data.patterns.map((g) => h("tr", {},
            h("td", { class: "n" }, fmtN(g.count)),
            h("td", {}, h("span", { class: `pill ${DENIAL_TONE[g.kind] || ""}` }, g.kind)),
            h("td", {}, h("code", {}, g.pattern)),
            h("td", { class: "n" }, fmtN(g.jobs)),
            h("td", {}, g.roles.join(", ")),
            h("td", { class: "example" }, h("code", { title: g.example }, short(g.example)),
              g.example_job ? h("div", { class: "fine" }, h("a", { href: here(`/job/${encodeURIComponent(g.example_job)}`) }, g.example_job)) : null),
            h("td", { class: "suggestion" }, g.suggestion || "—")))))),
      ];
    },
  },
  {
    key: "requests",
    title: "Requests for input",
    load: () => api("GET", repoPath("/requests")),
    error: "Couldn't load the requests for input",
    isEmpty: () => false,  // render says so itself: its empty message has a count
    // How often each step stopped a job for a person (needs-info or needs-human), and why.
    render: (data) => {
      const jobs = `${fmtN(data.jobs)} job${data.jobs === 1 ? "" : "s"}`;
      const leftOut = data.left_out > 0
        ? h("p", { class: "fine" }, `${fmtN(data.left_out)} older job${data.left_out === 1 ? "" : "s"} `
          + `${data.left_out === 1 ? "has" : "have"} no record and ${data.left_out === 1 ? "isn't" : "aren't"} counted.`)
        : null;
      if (!data.total) return [h("div", { class: "empty" }, `No requests for input recorded across ${jobs}.`), leftOut];
      return [
        h("p", { class: "fine" }, `${fmtN(data.total)} request${data.total === 1 ? "" : "s"} for input across ${jobs}.`),
        h("div", { class: "table-wrap" }, h("table", { class: "usage requests-table" },
          h("thead", {}, h("tr", {}, ["Step", "Requests", "Jobs", "Causes"].map((c) =>
            h("th", { class: c === "Requests" || c === "Jobs" ? "n" : null }, c)))),
          h("tbody", {}, data.steps.map((s) => h("tr", {},
            h("td", {}, s.label),
            h("td", { class: "n" }, fmtN(s.requests)),
            h("td", { class: "n" }, fmtN(s.jobs)),
            h("td", { class: "causes" }, s.causes.length ? s.causes.map((c) => `${c.label} ×${c.count}`).join(", ") : "—")))))),
        leftOut,
      ];
    },
  },
];

// What this repository's runs tell the operator about the setup. Each section is fetched afresh every time the
// view opens, on its own: one that fails or is slow leaves the others alone.
function renderFeedback() {
  const repo = S.repo;
  const bodies = {};
  fill($("feedback"), h("div", { class: "pane" },
    h("h2", {}, "Feedback"),
    h("p", { class: "fine" }, "What this repository's runs tell you about how the factory is set up. "
      + "This is the factory's feedback to you; the feedback you give a job is on that job's page."),
    REPORTS.map((r) => h("section", { class: "report", id: `feedback-${r.key}` },
      h("h3", {}, r.title),
      bodies[r.key] = h("div", {}, h("div", { class: "empty" }, "Loading…"))))));
  if (!S.booted) return;  // the list of repositories arrives first, and routes here again
  const current = () => S.view === "feedback" && S.repo === repo;  // drop a load the page has moved on from
  REPORTS.forEach(async (r) => {
    let data;
    try {
      data = await r.load();
    } catch (e) {
      if (current()) fill(bodies[r.key], h("div", { class: "empty" }, `${r.error}: ${e.message}`));
      return;
    }
    if (current()) fill(bodies[r.key], r.isEmpty(data) ? h("div", { class: "empty" }, r.empty) : r.render(data));
  });
}

// ---- usage -------------------------------------------------------------------------------

const USAGE_PERIODS = { all: "All time", "7d": "Last 7 days", "30d": "Last 30 days" };
const ROUND_LABELS = { before: "Before round 1 (intake, spec)", 1: "Round 1", later: "Round 2 and later" };
const isGateStep = (row) => row.step === "gate" || row.step === "merge-gate" || row.step === "ci";

const unpricedPill = (row) => (row.unpriced ? h("span", { class: "pill warn" }, `${row.unpriced} without price`) : null);

function shareBar(share) {
  const pct = Math.max(0, Math.min(1, share || 0)) * 100;
  return h("span", { class: "share" },
    h("span", { class: "share-bar" }, h("span", { style: `width:${pct.toFixed(1)}%` })),
    h("span", { class: "share-pct" }, `${Math.round(pct)}%`));
}

// A table of rows shaped like `total`: by step, by model or by round. `gate(row)` rows have no tokens or cost.
function usageTable(title, head, rows, label, total, gate = () => false) {
  const cells = (r, g) => [
    h("td", { class: "n" }, fmtN(r.runs)),
    ["input", "output", "cache_read", "cache_write"].map((k) => h("td", { class: "n" }, g ? "—" : fmtN(r[k]))),
    h("td", { class: "n" }, g ? "—" : fmtUSD(r.cost_usd)),
    h("td", {}, shareBar(r.share)),
    h("td", { class: "n" }, fmtSeconds(r.seconds)),
    h("td", { class: "n" }, r.median_seconds === null ? "—" : fmtSeconds(r.median_seconds)),
  ];
  return h("section", { class: "usage-block" }, h("h3", {}, title),
    h("div", { class: "table-wrap" }, h("table", { class: "usage" },
      h("thead", {}, h("tr", {}, h("th", {}, head),
        ["Runs", "Input", "Output", "Cache read", "Cache write", "Cost"].map((c) => h("th", { class: "n" }, c)),
        h("th", {}, "Share"), h("th", { class: "n" }, "Time"), h("th", { class: "n" }, "Median"))),
      h("tbody", {}, rows.map((r) => h("tr", {}, h("td", {}, label(r), " ", unpricedPill(r)), cells(r, gate(r))))),
      h("tfoot", {}, h("tr", {}, h("td", {}, "Total ", unpricedPill(total)), cells(total, false))))));
}

const JOB_COLUMNS = [
  { key: "issue", label: "Issue", num: true },
  { key: "title", label: "Title" },
  { key: "stage", label: "Stage" },
  { key: "rounds", label: "Rounds", num: true },
  { key: "tokens", label: "Tokens", num: true },
  { key: "cost_usd", label: "Cost", num: true },
  { key: "share", label: "Share", num: true },
  { key: "seconds", label: "Time", num: true },
];

// The job table, in S.usageSort's order; sorting only reorders the server's rows.
function usageJobTable(data) {
  const { key, dir } = S.usageSort;
  const col = JOB_COLUMNS.find((c) => c.key === key) || JOB_COLUMNS[5];
  const value = (r) => (col.num ? r[col.key] || 0 : String(r[col.key] ?? ""));
  const rows = data.by_job.slice().sort((a, b) =>
    dir * (col.num ? value(a) - value(b) : value(a).localeCompare(value(b))));
  const sortBy = (c) => (e) => {
    S.usageSort = c.key === key ? { key, dir: -dir } : { key: c.key, dir: c.num ? -1 : 1 };
    const table = usageJobTable(data);
    e.currentTarget.closest("table").replaceWith(table);
    table.querySelector(`[data-sort="${c.key}"]`).focus();
  };
  const t = data.total;
  return h("table", { class: "usage usage-jobs" },
    h("thead", {}, h("tr", {}, JOB_COLUMNS.map((c) => h("th", {
        class: c.num && c.key !== "share" ? "n" : null,
        "aria-sort": c.key === col.key ? (dir < 0 ? "descending" : "ascending") : null,
      },
      h("button", { class: "sort", dataset: { sort: c.key }, onclick: sortBy(c) },
        c.label, c.key === col.key ? (dir < 0 ? " ↓" : " ↑") : ""))))),
    h("tbody", {}, rows.map((r) => h("tr", {},
      h("td", { class: "n" }, r.issue ? `#${r.issue}` : "—"),
      h("td", { class: "title" }, h("a", { href: here(`/job/${encodeURIComponent(r.id)}`) }, r.title || r.id),
        " ", unpricedPill(r)),
      h("td", {}, r.stage ? stagePill({ stage: r.stage }) : "—"),
      h("td", { class: "n" }, r.rounds ?? "—"),
      h("td", { class: "n" }, fmtN(r.tokens)),
      h("td", { class: "n" }, fmtUSD(r.cost_usd)),
      h("td", {}, shareBar(r.share)),
      h("td", { class: "n" }, fmtSeconds(r.seconds))))),
    h("tfoot", {}, h("tr", {},
      h("td", { colspan: 4 }, "Total ", unpricedPill(t)),
      h("td", { class: "n" }, fmtN(t.tokens)), h("td", { class: "n" }, fmtUSD(t.cost_usd)),
      h("td", {}, shareBar(t.share)), h("td", { class: "n" }, fmtSeconds(t.seconds)))));
}

// Tokens, cost and time across the repository's runs; fetched when the view opens and when the period
// changes, never live.
async function renderUsage() {
  const el = $("usage-view");
  const { repo, usagePeriod: period } = S;
  const current = () => document.body.dataset.view === "usage" && S.repo === repo && S.usagePeriod === period;
  const periods = h("div", { class: "periods", role: "group", "aria-label": "Period" },
    Object.entries(USAGE_PERIODS).map(([p, label]) => h("button", {
      "aria-pressed": String(p === period),
      onclick: () => {
        if (S.usagePeriod === p) return;
        S.usagePeriod = p;
        renderUsage();
      },
    }, label)));
  const show = (...body) => fill(el, h("div", { class: "pane" }, h("h2", {}, "Usage"), periods, body));
  show(h("div", { class: "empty" }, "Loading…"));
  if (!S.booted) return;  // the list of repositories arrives first, and routes here again
  let data;
  try {
    data = await api("GET", repoPath(`/usage?period=${encodeURIComponent(period)}`));
  } catch (e) {
    if (current()) show(h("div", { class: "empty" }, `Couldn't load usage: ${e.message}`));
    return;
  }
  if (!current()) return;
  const t = data.total;
  if (!t.runs) {
    show(h("div", { class: "empty" },
      period === "all" ? "No runs recorded yet." : `No runs in the last ${parseInt(period, 10)} days.`));
    return;
  }
  show(
    h("div", { class: "kpis" },
      h("div", { class: "kpi" }, h("b", {}, fmtUSD(t.cost_usd)), h("span", {}, "API-equivalent")),
      h("div", { class: "kpi" }, h("b", {}, fmtN(t.tokens)), h("span", {}, "tokens")),
      h("div", { class: "kpi" }, h("b", {}, fmtN(t.runs)), h("span", {}, "runs")),
      h("div", { class: "kpi" }, h("b", {}, fmtSeconds(t.seconds)), h("span", {}, "agent and checks time")),
      t.unpriced ? h("div", { class: "kpi" }, h("b", {}, fmtN(t.unpriced)), h("span", {}, "runs without price")) : null),
    h("p", { class: "fine" }, "Priced by Claude Code at API list prices. On a subscription plan this measures usage, "
      + "not your bill. Runs that were cancelled or failed before finishing report tokens but no price. "
      + "Time counts agent runs and waits for PR checks only, not time waiting on you (needs info, needs you, approved); "
      + "a run still in progress counts toward time only once it ends."),
    usageTable("By step", "Step", data.by_step, (r) => (r.agent ? `review · ${r.agent}` : r.step), t, isGateStep),
    usageTable("By model", "Model", data.by_model, (r) => r.model ?? "no model (checks)", t, (r) => r.model === null),
    usageTable("By round", "Round", data.by_round, (r) => ROUND_LABELS[r.round] || r.round, t),
    h("section", { class: "usage-block" }, h("h3", {}, "By job"), h("div", { class: "table-wrap" }, usageJobTable(data))));
}

// ---- pipeline --------------------------------------------------------------------------

// A step's box: its title, its settings, and an empty footer kept for future controls. It takes focus, so a tap or
// a tab shows its lines in the tip line too. A long setting continues on indented rows, each with the whole
// setting as its tooltip.
function pipelineBox(step, pos) {
  return h("div", {
      class: `pnode ${step.kind}${step.off ? " off" : ""}`,
      style: `left:${pos.x}px;top:${pos.y}px;width:${pos.w}px;height:${pos.h}px`,
      tabindex: "0",
      role: "group",
      "aria-label": step.label,
    },
    h("div", { class: "pnode-title", title: step.label }, step.label),
    pipelineRows(step, pos.w)
      .map((r) => h("div", { class: r.cont ? "pnode-line cont" : "pnode-line", title: r.title }, r.text)),
    h("div", { class: "pnode-controls" }));
}

let pipelineFetches = 0;
let pipelineZoomAbort = new AbortController();  // the last render's zoom and pan listeners on #pipeline

// The repository's pipeline as its config sets it up; fetched each time the view opens.
async function renderPipeline() {
  const el = $("pipeline");
  pipelineZoomAbort.abort();
  pipelineZoomAbort = new AbortController();
  el.classList.remove("panning");
  const ticket = ++pipelineFetches;
  const current = () => ticket === pipelineFetches && document.body.dataset.view === "pipeline";
  fill(el, h("div", { class: "empty" }, "Loading…"));
  let data;
  try {
    data = await api("GET", repoPath("/pipeline"));
  } catch (e) {
    if (current()) fill(el, h("div", { class: "empty" }, `Couldn't load the pipeline: ${e.message}`));
    return;
  }
  if (!current()) return;
  const layout = pipelineLayout(data.steps, data.groups, data.edges);
  const els = new Map();  // step id -> its box, group id -> its frame: the ends an edge highlights
  const frames = data.groups.filter((g) => layout.units[g.id]).map((g) => {
    const pos = layout.units[g.id];
    const frame = h("div", { class: "pgroup", style: `left:${pos.x}px;top:${pos.y}px;width:${pos.w}px;height:${pos.h}px` },
      h("div", { class: "pgroup-title" }, g.label));
    els.set(g.id, frame);
    return frame;
  });
  const tipHint = "Hover over, tap or tab to an arrow to read it.";
  const tip = h("div", { class: "graph-tip", role: "status" }, tipHint);
  const boxes = data.steps.map((s) => {
    const box = pipelineBox(s, layout.members[s.id] || layout.units[s.id]);
    const said = [s.label, ...pipelineLines(s)].join(" · ");
    const shown = (on) => {
      box.classList.toggle("hl", on);
      tip.textContent = on ? said : tipHint;
    };
    box.addEventListener("focus", () => shown(true));
    box.addEventListener("blur", () => shown(false));
    box.addEventListener("click", () => box.focus());
    els.set(s.id, box);
    return box;
  });
  const edges = data.edges.map((e, i) => {
    const p = layout.paths[i];
    const text = pipelineEdgeName(e, data.steps, data.groups);
    const ends = (on) => {
      el.classList.toggle("hl", on);
      for (const id of [e.from, e.to]) els.get(id)?.classList.toggle("hl", on);
      tip.textContent = on ? text : tipHint;
    };
    const el = svg("g", {
        class: `pedge ${e.kind}`, tabindex: "0", role: "img", "aria-label": text,
        onmouseenter: () => ends(true), onmouseleave: () => ends(false), onfocus: () => ends(true), onblur: () => ends(false),
        onclick: () => el.focus(),  // a tap focuses it, so the tip reads it out on a phone too
      },
      svg("title", {}, text),
      svg("path", { class: "hit", d: p.d }),
      svg("path", { class: "line", d: p.d, "marker-end": `url(#pipe-arrow-${e.kind})` }),
      svg("text", { x: p.lx, y: p.ly, "text-anchor": p.anchor }, e.label));
    return el;
  });
  const arrow = (kind) => svg("marker", { id: `pipe-arrow-${kind}`, class: kind, viewBox: "0 0 10 10", refX: "9", refY: "5",
    markerWidth: "7", markerHeight: "7", orient: "auto-start-reverse" }, svg("path", { d: "M0 0L10 5L0 10z" }));
  const canvas = h("div", { class: "pipeline-canvas", style: `width:${layout.width}px;height:${layout.height}px` },
    frames, boxes,
    svg("svg", { width: layout.width, height: layout.height },
      svg("defs", {}, ["next", "loop", "exit", "hl"].map(arrow)), edges));
  const stage = h("div", { class: "pipeline-stage", style: `width:${layout.width}px;height:${layout.height}px` }, canvas);

  // Zoom: the canvas is scaled from its top-left, the stage sized to match so the scroll area follows it.
  // It starts at 100% on every visit and isn't saved.
  let scale = 1;
  const centre = () => [el.clientWidth / 2, el.clientHeight / 2];
  const at = (clientX, clientY) => {
    const r = el.getBoundingClientRect();
    return [clientX - r.left - el.clientLeft, clientY - r.top - el.clientTop];
  };
  const apply = (next, x, y) => {
    next = pipelineZoomClamp(next);
    if (next === scale) return;
    stage.style.width = `${layout.width * next}px`;
    stage.style.height = `${layout.height * next}px`;
    canvas.style.transform = `scale(${next})`;
    const pos = pipelineZoomScroll(scale, next, x, y, el.scrollLeft, el.scrollTop, stage.offsetLeft, stage.offsetTop);
    scale = next;
    el.scrollLeft = pos.left;
    el.scrollTop = pos.top;
    shownZoom();
  };
  const step = (next) => () => apply(next(), ...centre());
  const zoomOut = h("button", { type: "button", "aria-label": "Zoom out", onclick: step(() => scale / PIPE_ZOOM_STEP) }, "−");
  const reset = h("button", { type: "button", class: "pct", "aria-label": "Reset zoom to 100%", title: "Reset zoom to 100%",
    onclick: step(() => 1) }, "100%");
  const zoomIn = h("button", { type: "button", "aria-label": "Zoom in", onclick: step(() => scale * PIPE_ZOOM_STEP) }, "+");
  const shownZoom = () => {
    reset.textContent = `${Math.round(scale * 100)}%`;
    zoomIn.disabled = scale >= PIPE_ZOOM_MAX;
    zoomOut.disabled = scale <= PIPE_ZOOM_MIN;
  };
  const control = h("div", { class: "pipeline-zoom", role: "group", "aria-label": "Zoom" }, zoomOut, reset, zoomIn);

  const on = { signal: pipelineZoomAbort.signal };
  const active = { passive: false, signal: on.signal };
  // the wheel, and a touchpad pinch in Chrome, Edge and Firefox (ctrl+wheel); a purely sideways scroll is left alone
  el.addEventListener("wheel", (e) => {
    if (!e.deltaY) return;
    e.preventDefault();
    apply(pipelineWheelScale(scale, e.deltaY, e.deltaMode, e.ctrlKey), ...at(e.clientX, e.clientY));
  }, active);
  // a touchpad pinch in Safari
  let gestureFrom = 1;
  el.addEventListener("gesturestart", (e) => {
    e.preventDefault();
    gestureFrom = scale;
  }, active);
  el.addEventListener("gesturechange", (e) => {
    e.preventDefault();
    const point = typeof e.clientX === "number" && typeof e.clientY === "number" ? at(e.clientX, e.clientY) : centre();
    apply(gestureFrom * e.scale, ...point);
  }, active);
  el.addEventListener("gestureend", (e) => e.preventDefault(), active);
  // dragging the background with the mouse pans; boxes, edges, the control and the tip line keep their clicks
  let pan = null;
  el.addEventListener("pointerdown", (e) => {
    if (e.pointerType !== "mouse" || e.button !== 0 || e.target.closest(".pnode, .pedge, .pipeline-zoom, .graph-tip")) return;
    // not on the scroll bars: they are outside the padding box
    const [x, y] = at(e.clientX, e.clientY);
    if (x >= el.clientWidth || y >= el.clientHeight) return;
    pan = { id: e.pointerId, x: e.clientX, y: e.clientY, left: el.scrollLeft, top: el.scrollTop };
    el.setPointerCapture(e.pointerId);
    el.classList.add("panning");
  }, on);
  el.addEventListener("pointermove", (e) => {
    if (!pan || e.pointerId !== pan.id) return;
    el.scrollLeft = pan.left - (e.clientX - pan.x);
    el.scrollTop = pan.top - (e.clientY - pan.y);
  }, on);
  const stop = (e) => {
    if (!pan || e.pointerId !== pan.id) return;
    pan = null;
    el.classList.remove("panning");
  };
  el.addEventListener("pointerup", stop, on);
  el.addEventListener("pointercancel", stop, on);
  el.addEventListener("lostpointercapture", stop, on);

  fill(el, tip, stage, control);
  shownZoom();
}

// ---- tests ---------------------------------------------------------------------------

const PATH_RULES = [
  ["protected", "Protected", "the factory won't push a branch that modifies or deletes one."],
  ["forbidden", "Forbidden", "the factory won't push a branch that adds, changes, deletes or renames one."],
  ["escalate", "Escalate", "a branch that touches one always goes to a human."],
];
const VERDICT_TONE = { PASS: "ok", FAIL: "bad" };

// A job file's raw route, each segment of its path encoded on its own; opens in a new tab.
const jobFileLink = (job, path, label) => h("a", {
  href: repoPath(`/jobs/${encodeURIComponent(job)}/files/${path.split("/").map(encodeURIComponent).join("/")}`),
  target: "_blank", rel: "noopener" }, label);

// What stands between a change and a merge, and how the PR checks and reviews have gone; fetched each time the view opens.
async function renderTests() {
  const el = $("tests");
  fill(el, h("div", { class: "empty" }, "Loading…"));
  const repo = S.repo;
  let data;
  try {
    data = await api("GET", repoPath("/tests"));
  } catch (e) {
    if (document.body.dataset.view === "tests" && S.repo === repo) {
      fill(el, h("div", { class: "empty" }, `Couldn't load the tests: ${e.message}`));
    }
    return;
  }
  if (document.body.dataset.view !== "tests" || S.repo !== repo) return;  // another view or repository since
  const { checks, paths, reviewers, merge, history, summary, reviews } = data;
  const showInvalid = reviews.some((r) => r.invalid > 0);
  const reviewCols = ["reviewer", "reviews", "passed", "changes", ...(showInvalid ? ["invalid"] : [])];
  const jobLink = (j) => h("a", { href: here(`/job/${encodeURIComponent(j.job)}`) }, j.job);
  const reviewerRows = (part) => part.error ? [h("tr", {}, h("td", { colspan: 2 }, part.error))]
    : part.entries.map((e) => h("tr", {}, h("th", {}, e.name),
      h("td", {}, e.reviewers.map((r) => `${r.reviewer} (${r.model})`).join(", "))));
  fill(el, h("div", { class: "pane" },
    h("h2", {}, "What is set up"),
    h("h3", {}, "Checks"),
    checks.error ? h("p", {}, checks.error) : h("p", { class: "fine" }, checks.required
      ? `The repo's checks run on each pull request on GitHub. A PR merges only after every check on its head commit `
        + `has passed; the factory waits up to ${checks.timeout}s for them.`
      : "The factory merges without looking at the pull request's checks ([ci] required = false)."),
    checks.workflows.length ? h("ul", { class: "commands" }, checks.workflows.map((w) => h("li", {},
      h("code", {}, w.path), ` ${w.name}`, w.jobs.length ? [": ", w.jobs.map((j, i) => [i ? ", " : null, h("code", {}, j)])] : null)))
      : h("p", {}, "No workflow in .github/workflows/ of the main checkout."),
    h("h3", {}, "Path rules"),
    h("dl", { class: "rules" }, PATH_RULES.map(([key, label, what]) => [
      h("dt", {}, label, h("span", { class: "fine" }, `: ${what}`)),
      h("dd", {}, paths[key].error ? paths[key].error
        : paths[key].patterns.length ? paths[key].patterns.map((p) => h("code", {}, p)) : "None"),
    ])),
    h("h3", {}, "Reviewers"),
    h("div", { class: "table-wrap" }, h("table", { class: "usage tests-reviewers" },
      h("tbody", {}, h("tr", {}, h("th", { colspan: 2 }, "By risk")), reviewerRows(reviewers.risk),
        h("tr", {}, h("th", { colspan: 2 }, "By surface")), reviewerRows(reviewers.surface)))),
    h("h3", {}, "After approval"),
    h("p", {}, merge.auto_merge
      ? "Auto-merge: on. An APPROVE sends the job to the merge step."
      : "Auto-merge: off. The PR is marked ready for you, and the Merge button sends the job to the merge step."),
    h("p", {}, "Jobs merge one at a time. Each gets the latest base merged in, waits for its PR's checks, and is merged. ",
      merge.fix_attempts ? `A conflict or a failing check goes to the merger agent (${merge.merger}), up to `
        + `${merge.fix_attempts} time${merge.fix_attempts === 1 ? "" : "s"} per merge, then to you.`
        : "A conflict or a failing check goes to you: the merger agent is off."),
    h("p", {}, "Merge method: ", h("code", {}, String(merge.merge_method))),
    h("p", { class: "fine" }, "To change any of this, see the Writing checks guide (docs/guides/writing-checks.mdx)."),

    h("h2", {}, "How it has gone"),
    h("div", { class: "kpis" },
      h("div", { class: "kpi" }, h("b", {}, fmtN(summary.runs)), h("span", {}, "runs")),
      h("div", { class: "kpi" },
        h("b", {}, summary.pass_rate === null ? "—" : `${Math.round(summary.pass_rate * 100)}%`), h("span", {}, "pass rate")),
      h("div", { class: "kpi" },
        h("b", {}, summary.median_seconds === null ? "—" : `${Math.round(summary.median_seconds)}s`), h("span", {}, "median"))),
    summary.most_failed.length ? h("p", {}, "Failed most: ", summary.most_failed.map((j, i) => [i ? ", " : null,
      jobLink(j), ` (${j.failed})`])) : null,
    history.length ? h("div", { class: "table-wrap" }, h("table", { class: "usage tests-history" },
      h("thead", {}, h("tr", {}, ["when", "job", "round", "kind", "verdict", "seconds", "files"].map((c) =>
        h("th", { class: c === "round" || c === "seconds" ? "n" : null }, c)))),
      h("tbody", {}, history.map((e) => h("tr", {},
        h("td", {}, h("time", { datetime: e.at, title: e.at }, new Date(e.at).toLocaleString())),
        h("td", {}, jobLink(e), e.issue != null ? ` #${e.issue}` : null, e.title ? ` ${e.title}` : null),
        h("td", { class: "n" }, e.round),
        h("td", {}, e.kind),
        h("td", {}, h("span", { class: `pill ${VERDICT_TONE[e.verdict] || ""}` }, e.verdict || "?")),
        h("td", { class: "n" }, e.seconds === null ? "—" : e.seconds),
        h("td", {}, jobFileLink(e.job, e.md, e.md.split("/").pop()),
          e.log ? [" ", jobFileLink(e.job, e.log, e.log.split("/").pop())] : null))))))
      : h("div", { class: "empty" }, "No PR checks waited for yet."),
    h("h3", {}, "Review history"),
    reviews.length ? h("div", { class: "table-wrap" }, h("table", { class: "usage tests-reviews" },
      h("thead", {}, h("tr", {}, reviewCols.map((c) => h("th", { class: c === "reviewer" ? null : "n" }, c)))),
      h("tbody", {}, reviews.map((r) => h("tr", {},
        h("td", {}, r.reviewer),
        h("td", { class: "n" }, r.reviews),
        h("td", { class: "n" }, h("span", { class: "pill ok" }, r.passed)),
        h("td", { class: "n" }, h("span", { class: "pill bad" }, r.changes)),
        showInvalid ? h("td", { class: "n" }, r.invalid) : null)))))
      : h("div", { class: "empty" }, "No reviews yet.")));
}

// ---- settings ----------------------------------------------------------------------------

const LOCAL_HOSTS = ["localhost", "127.0.0.1", "::1"];

// The machine's list of repositories and its config.toml, fetched each time the view opens. Only a page on the
// computer the server runs on may change them; the server checks that too, and says so in `writable`.
async function renderSettings() {
  S.settings = null;
  fill($("settings"), h("div", { class: "pane" },
    h("h2", {}, "Settings"),
    h("p", { class: "notice", id: "settings-notice", hidden: true },
      "Settings can only be changed from the computer the factory server runs on."),
    h("h3", {}, "Repositories"),
    h("div", { id: "settings-repos" }),
    h("h3", {}, "Server and notifications"),
    h("div", { id: "settings-server" }, h("p", { class: "fine" }, "Loading…")),
    EMBED ? h("div", { id: "settings-extension" }) : null));
  renderSettingsRepos();
  renderExtensionSection();
  let data;
  try {
    data = await api("GET", "/api/settings");
  } catch (e) {
    if (S.view === "settings") fill($("settings-server"), h("p", { class: "why" }, `Couldn't load the settings: ${e.message}`));
    return;
  }
  if (S.view === "settings") showSettings(data);
}

function showSettings(data) {
  S.settings = data;
  $("settings-notice").hidden = data.writable;
  if (data.tailnet) {
    $("settings-notice").textContent = "Settings can't be changed here while the server runs with factory serve "
      + "--tailnet, whether Tailscale shares this page yet or not. Use factory add and factory remove, or edit "
      + "config.toml in the machine's folder.";
  }
  renderSettingsRepos();
  renderServerSettings();
}

// The list as the hub last sent it; drawn again on every hub event while the view is open.
function renderSettingsRepos() {
  const el = $("settings-repos");
  if (!el) return;
  // Only a page the server says may not write is read-only. The list doesn't depend on config.toml, so a
  // settings file that can't be read doesn't lock it, and the server refuses a remote write anyway.
  const off = !!S.settings && !S.settings.writable;
  const old = $("repo-path");
  const typed = old ? old.value : "";
  const typing = old && document.activeElement === old ? [old.selectionStart, old.selectionEnd] : null;
  const add = h("button", { type: "submit", class: "primary", disabled: off }, "Add");
  fill(el,
    S.order.length ? S.order.map((name) => {
      const r = S.repos[name];
      return h("div", { class: "repo-row" },
        h("div", { class: "what" },
          h("strong", {}, name),
          h("div", { class: "fine" }, r.path),
          r.error ? h("div", { class: "why" }, r.error) : h("div", { class: "fine" }, "loaded")),
        h("button", { class: "danger small", disabled: off, "aria-label": `Remove ${name}`,
                      onclick: (e) => removeRepo(e.currentTarget, name) }, "Remove"));
    }) : h("p", { class: "fine" }, "No repositories on this machine's list yet."),
    h("form", { onsubmit: (e) => { e.preventDefault(); act(add, addRepo); } },
      h("input", { type: "text", id: "repo-path", class: "path", value: typed, disabled: off, spellcheck: "false",
                   placeholder: "/full/path/to/a/repository", "aria-label": "Repository path" }),
      add));
  if (typing) {  // a hub event arrived mid-typing: carry on where the caret was
    $("repo-path").focus();
    $("repo-path").setSelectionRange(...typing);
  }
}

// What Settings says about the VS Code extension's state `ext` ({ state, detail }), and which button it offers:
// { text, button: "update" | "reload" | null, busy }.
function extensionSection(ext) {
  switch (ext.state) {
    case "current": return { text: "The VS Code extension is up to date.", button: null, busy: false };
    case "available": return { text: "A newer build of the extension is available.", button: "update", busy: false };
    case "updating": return { text: "Updating the extension…", button: "update", busy: true };
    case "updated":
      return { text: "Updated. Reload the window to use the new build.", button: "reload", busy: false };
    case "failed":
      return { text: `Couldn't update the extension: ${cutDetail(ext.detail || "")}`, button: "update", busy: false };
    default:
      return { text: "This extension was built by hand. Update it with factory vscode.", button: null, busy: false };
  }
}

// Settings' VS Code extension section, in VS Code only and once the extension has said how it is.
function renderExtensionSection() {
  const el = $("settings-extension");
  if (!el) return;
  if (!S.extension) {
    fill(el);
    return;
  }
  const { text, button, busy } = extensionSection(S.extension);
  let control = null;
  if (button === "update") {
    control = h("button", { type: "button", class: "primary", disabled: busy, onclick: () => {
      postToParent({ type: "updateExtension" });
      S.extension = { state: "updating" };  // until the extension says otherwise: a second click can't send again
      renderExtensionSection();
    } }, busy ? "…" : "Update extension");
  } else if (button === "reload") {
    control = h("button", { type: "button", class: "primary", onclick: () => postToParent({ type: "reloadWindow" }) },
      "Reload Window");
  }
  fill(el, h("h3", {}, "VS Code extension"), h("p", {}, text), control);
}

async function addRepo() {
  const res = await api("POST", "/api/repos", { path: $("repo-path").value });  // the event stream updates the tabs
  $("repo-path").value = "";
  toast(res.added ? `Added ${res.name}` : `${res.name} is already on the list`, "info");
}

async function removeRepo(button, name) {
  if (!(await ask(`Take ${name} off this machine's list? Its factory/ folder and jobs are untouched.`, button))) return;
  act(button, async () => {
    const res = await api("POST", "/api/repos/remove", { name });
    const still = res.repos.find((r) => r.name === name);
    if (still && still.error) toast(still.error);  // it still has jobs running
    else toast(`Removed ${name}`, "info");
  });
}

function renderServerSettings() {
  const data = S.settings;
  const off = !data.writable;
  const { host, port } = data.settings.server;
  const { native } = data.settings.notify;
  const about = (key, s) => h("span", { class: "fine" }, `default ${s.default}`,
    s.flag !== null && s.flag !== undefined ? [", overridden by ", h("code", {}, `factory serve --${key} ${s.flag}`)] : null);
  const save = h("button", { type: "submit", class: "primary", disabled: off }, "Save");
  fill($("settings-server"),
    h("form", { onsubmit: (e) => { e.preventDefault(); saveSettings(save); } },
      h("div", { class: "grid" },
        h("label", { for: "set-host" }, "host"),
        h("label", {}, h("input", { type: "text", id: "set-host", value: host.value, disabled: off, spellcheck: "false" }),
          about("host", host)),
        h("label", { for: "set-port" }, "port"),
        h("label", {}, h("input", { type: "number", id: "set-port", min: 1, max: 65535, value: port.value, disabled: off }),
          about("port", port)),
        h("label", { for: "set-native" }, "native"),
        h("label", {}, h("input", { type: "checkbox", id: "set-native", checked: !!native.value, disabled: off }),
          "desktop notifications when no page is open ", h("span", { class: "fine" }, `default ${native.default}`))),
      save),
    h("ul", { class: "notes" },
      h("li", {}, "host and port take effect the next time ", h("code", {}, "factory serve"), " starts. An installed app "
        + "and its notification permission belong to the old address."),
      h("li", {}, "native takes effect at once."),
      h("li", {}, "Saving rewrites config.toml without its comments.")),
    h("p", { class: "fine" }, "Machine folder: ", h("code", {}, data.home)),
    h("p", { class: "fine" }, data.token_saved ? "login token saved" : "no login token saved"),
    h("div", { class: "shutdown" },
      h("button", { class: "danger", "data-focus": "shutdown", disabled: off || S.stopped,
        onclick: (e) => shutDown(e.currentTarget) }, "Shut down server…")));
}

// How many jobs have a step running, in every repository: what `factory stop` counts from /api/state.
function runningJobs(repos) {
  return Object.values(repos).filter((r) => r.state)
    .reduce((n, r) => n + r.state.jobs.filter((j) => j.active === true).length, 0);
}

function shutdownQuestion(n) {
  const question = "Shut down the factory server? The menu bar icon closes too.";
  return n > 0 ? `${question} ${n} job(s) are running; stopping the server cancels their steps, and you can resume them later.`
    : question;
}

async function shutDown(button) {
  if (!(await ask(shutdownQuestion(runningJobs(S.repos)), button, { ok: "Shut down" }))) return;
  await act(button, async () => {
    await api("POST", "/api/shutdown", {});
    S.stopped = true;
    if (S.es) S.es.close();  // the server is going away on purpose: don't keep reconnecting
    $("conn").classList.remove("live");
    $("conn").setAttribute("aria-label", "The factory server was shut down");
    $("down").hidden = true;
    $("stopped").hidden = false;
  });
  if (S.stopped) button.disabled = true;  // act() enables it again; there's no server left to shut down
}

async function saveSettings(button) {
  const { server, notify } = S.settings.settings;
  const changes = {};
  const host = $("set-host").value.trim();
  const port = $("set-port").value.trim();
  const native = $("set-native").checked;
  if (!port) {  // a number input reads "" when empty and when it holds text that isn't a number
    toast("Enter a port number from 1 to 65535.");
    $("set-port").focus();
    return;
  }
  if (host !== String(server.host.value)) changes.host = host;
  if (port !== String(server.port.value)) changes.port = Number(port);  // the server refuses anything but 1–65535
  if (native !== !!notify.native.value) changes.native = native;
  if (!Object.keys(changes).length) {
    toast("Nothing changed.", "info");
    return;
  }
  if ("host" in changes && !LOCAL_HOSTS.includes(host) && !(await ask(
    `Listen on ${host}? This page has no login: anyone who can reach that address can drive the factory.`, button))) return;
  act(button, async () => {
    showSettings(await api("POST", "/api/settings", changes));
    toast("Settings saved.", "info");
  });
}

// ---- live updates ------------------------------------------------------------------------

// While `factory serve --tailnet` isn't sharing the page: what Tailscale said (with its link to enable Serve), or
// why its `tailscale serve` stopped, or that it was stopped because Funnel was on. Nothing once it's shared, or without --tailnet. Rebuilt only when it changes,
// so a screen reader doesn't hear it again on every hub update.
function showTailnet(status) {
  const el = $("tailnet");
  const shown = status && ["pending", "stopped", "refused"].includes(status.state) ? JSON.stringify(status) : "";
  if (el.dataset.shown === shown) return;
  el.dataset.shown = shown;
  el.hidden = !shown;
  if (!shown) return;
  el.classList.toggle("pending", status.state === "pending");
  if (status.state === "stopped") {
    fill(el, `Not shared on your tailnet any more: tailscale serve stopped: ${status.reason}. `,
      "Start ", h("code", {}, "factory serve --tailnet"), " again to share this page.");
    return;
  }
  if (status.state === "refused") {
    fill(el, `Not shared on your tailnet: ${status.reason}. `,
      "Start ", h("code", {}, "factory serve --tailnet"), " again to share this page.");
    return;
  }
  const lines = status.lines || [];
  fill(el, lines.length ? "Not shared on your tailnet yet. Tailscale says:" :
    "Not shared on your tailnet yet: tailscale serve hasn't said it's serving.",
    lines.map((line) => h("div", { class: "said" }, /^https:\/\/\S+$/.test(line)
      ? h("a", { href: line, target: "_blank", rel: "noopener" }, line) : line)),
    h("div", {}, "This page is shared by itself once Tailscale serves it."));
}

// While the selected repository's [sandbox] loopback roles have no headless browser, or one without `browser run`:
// the server's one message for it, which says why and how to fix it. Not in Settings or the blank view. Rebuilt only
// when it changes, like showTailnet.
function showBrowserWarning() {
  const el = $("browser-warning");
  const view = document.body.dataset.view;
  const status = S.repos[S.repo]?.state?.browser;
  const shown = status && ["missing", "limited"].includes(status.state) && view !== "settings" && view !== "blank"
    ? status.message : "";
  if (el.dataset.shown === shown) return;
  el.dataset.shown = shown;
  el.hidden = !shown;
  fill(el, shown);
}

// The server's list of repositories with each one's state: sent when the stream opens (so also
// after every reconnect) and whenever the list changes.
function applyHub(hub) {
  const first = !S.booted;
  const repos = {};
  for (const item of hub.repos) {
    const was = S.repos[item.name];
    const jobs = item.state ? Object.fromEntries(item.state.jobs.map((j) => [j.id, j])) : {};
    if (was && was.state) for (const job of Object.values(jobs)) announce(item.name, was.jobs[job.id], job);
    repos[item.name] = {
      name: item.name, path: item.path, error: item.error, state: item.state, jobs,
      issues: item.state ? item.state.issues : [], queueOrder: (item.state && item.state.queue_order) || [],
      deps: (item.state && item.state.dependencies) || NO_DEPS,
      queueLoad: was ? was.queueLoad : "idle",
    };
  }
  S.repos = repos;
  S.order = hub.repos.map((r) => r.name);
  S.booted = true;
  showTailnet(hub.tailnet);
  route();
  showBrowserWarning();
  if (S.selected && document.body.dataset.view === "job") {
    if (!$("d-title")) buildDetail();  // opened on a job's address before the state arrived
    else renderDetail(false);
  }
  if (first) loadQueue(true);
}

function onEvent(evt) {
  if (evt.type === "hub") {
    applyHub(evt.hub);
    return;
  }
  if (evt.type === "notice") {
    toast(evt.repo && S.order.length > 1 ? `${evt.repo}: ${evt.text}` : evt.text, evt.level);
    return;
  }
  const r = S.repos[evt.repo];
  if (!r || !r.state) return;
  const shown = evt.repo === S.repo && document.body.dataset.view !== "blank";
  if (evt.type === "state") {
    const before = r.jobs;
    r.state = evt.state;
    r.jobs = Object.fromEntries(evt.state.jobs.map((j) => [j.id, j]));
    r.issues = evt.state.issues;
    r.queueOrder = evt.state.queue_order || [];
    r.deps = evt.state.dependencies || NO_DEPS;
    for (const job of Object.values(r.jobs)) announce(r.name, before[job.id], job);
    renderRepos();
    showBrowserWarning();
    if (!shown) return;
    showRepo(r.name);
    renderBoard();
    if (S.selected && !$("d-title")) buildDetail();
    else if (S.selected && S.jobs[S.selected]) renderDetail(false);
  } else if (evt.type === "job") {
    const prev = r.jobs[evt.job.id];
    r.jobs[evt.job.id] = evt.job;
    announce(r.name, prev, evt.job);
    renderRepos();
    if (!shown) return;
    renderBoard();
    if (S.selected === evt.job.id) {
      if (!prev || !$("d-title")) buildDetail();
      else renderDetail(false);
      maybeFollow(evt.job);
    }
  } else if (evt.type === "run") {
    const job = r.jobs[evt.job];
    if (!job) return;
    const i = job.runs.findIndex((run) => run.id === evt.run.id);
    if (i >= 0) job.runs[i] = evt.run; else job.runs.push(evt.run);
    if (shown && S.selected === evt.job && S.tab === "live") {
      renderRuns(job);
      maybeFollow(job);
    }
  } else if (evt.type === "issues") {
    r.issues = evt.issues;
    r.queueOrder = evt.queue_order || [];
    r.deps = evt.dependencies || NO_DEPS;
    r.state.issues_at = evt.issues_at;
    if (!shown) return;
    showRepo(r.name);
    renderBoard();
  } else if (evt.type === "auto") {
    r.state.auto = evt.auto;
    if (shown) renderStats();
  } else if (evt.type === "base_checks") {
    r.state.base_checks = evt.base_checks;
    if (shown) renderBaseChecks();
  }
}

function maybeFollow(job) {
  if (!S.follow || S.tab !== "live" || !job.runs.length) return;
  const latest = job.runs[job.runs.length - 1];
  if (latest.id !== S.run && latest.status === "running") openRun(latest.id, true);
}

// One stream carries every repository's events. `notify=1` tells the server this page shows its own
// notifications, so the server only sends desktop ones while no such page is connected.
function connect() {
  if (S.stopped) return;  // shut down from this page (the bell calls this too): #stopped says to reload
  if (S.es) S.es.close();
  const es = new EventSource(`/api/events${notifying() ? "?notify=1" : ""}`);
  // a phone shows only the dot: the label says the state the hidden word would
  const conn = (live) => {
    if (S.stopped) return;
    $("conn").classList.toggle("live", live);
    $("conn").setAttribute("aria-label", live ? "Connected to the factory server" : "Not connected to the factory server");
    $("down").hidden = live;
  };
  es.onopen = () => conn(true);
  es.onerror = () => conn(false);
  es.onmessage = (m) => onEvent(JSON.parse(m.data));
  S.es = es;
}

$("auto-refresh").addEventListener("click", (e) => act(e.currentTarget, async () => {
  const on = !(S.state && S.state.auto && S.state.auto.on);
  await api("POST", repoPath("/queue/auto"), { on });  // the event stream carries the new state
}));

async function refreshQueue() {
  const r = S.repos[S.repo];
  if (!r) return;
  const set = (value) => {
    r.queueLoad = value;
    if (S.repo === r.name) {
      S.queueLoad = value;
      renderBoard();
    }
  };
  set("loading");
  try {
    await api("POST", repoPath("/queue/refresh", r.name));  // the event stream carries the new issues
    set("ok");
  } catch (e) {
    set("failed");
    throw e;
  }
}

$("bell").addEventListener("click", async () => {
  if (notifying()) {
    remember("factory.notify", "off");
  } else {
    if (Notification.permission !== "granted" && (await Notification.requestPermission()) !== "granted") {
      renderBell();
      return;
    }
    remember("factory.notify", "on");
    new Notification("Software factory", { body: "Notifications are on. You'll hear when a job needs you.",
                                           tag: "factory-hello", icon: "/static/icons/icon-192.png" });
  }
  renderBell();
  connect();  // tell the server whether this page notifies now
});

// ---- installing as an app ----------------------------------------------------------------

// The service worker only shows static/offline.html when the server isn't running (see sw.js).
if (!EMBED && "serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});

let installPrompt = null;
window.addEventListener("beforeinstallprompt", (e) => {
  e.preventDefault();
  installPrompt = e;
  $("install").hidden = false;
});
window.addEventListener("appinstalled", () => {
  installPrompt = null;
  $("install").hidden = true;
});
$("install").addEventListener("click", async () => {
  if (!installPrompt) return;
  installPrompt.prompt();
  await installPrompt.userChoice;
  installPrompt = null;
  $("install").hidden = true;
});

setInterval(() => {
  document.querySelectorAll(".elapsed").forEach((el) => {
    if (!el.dataset.to) el.textContent = fmtDuration(el.dataset.from, null);
  });
}, 1000);

// Every way of choosing a job changes the address. Embedded with a parent that has spoken, a job the page knows
// goes to the editor's job tab instead: the address goes back to what it was, and nothing here changes.
window.addEventListener("hashchange", (e) => {
  const msg = EMBED ? editorJob(location.hash, parentOrigin, S.repos, JOB_TAB ? TAB_JOB : null) : null;
  if (!msg) {
    route();
    return;
  }
  history.replaceState(null, "", e.oldURL);
  postToParent(msg);
});
document.addEventListener("keydown", (e) => {
  const typing = /^(TEXTAREA|INPUT|SELECT)$/.test(document.activeElement.tagName);
  // Escape in a dialog closes the dialog, not the job too; the job tab has no board to go back to
  if (e.key === "Escape" && S.selected && !JOB_TAB && !typing && !document.querySelector("dialog[open]")) selectJob(null);
});

if (EMBED) {
  // no top bar: its base pill, Auto-refresh and Settings join the row of tabs, listeners and all
  $("repos").after($("base-checks"));
  $("subbar").append($("auto-refresh"), $("settings-link"));
  for (const el of [$("auto-refresh"), $("settings-link")]) {  // drawn tooltips: the browser's don't show in VS Code
    labelTip(el, el.getAttribute("title"), true);
    addTip(el);
  }
  window.addEventListener("message", (e) => {
    const msg = acceptMessage(e, window.parent, window);
    if (!msg) return;
    const first = !parentOrigin;
    parentOrigin = e.origin;
    if (msg.type === "theme") applyTheme(themeTokens(msg.kind, msg.colors));
    if (msg.type === "jobTab") {
      S.beside = msg.repo ? { repo: msg.repo, job: msg.job } : null;
      if (S.state) renderBoard();
    }
    if (msg.type === "comments" && msg.repo === S.repo && msg.job === S.selected) {  // another job's list is ignored
      S.comments = { repo: msg.repo, job: msg.job, list: msg.comments };
      if (S.jobs[S.selected]) renderComments(S.jobs[S.selected]);
    }
    if (msg.type === "extension") {
      S.extension = { state: msg.state, detail: msg.state === "failed" ? cutDetail(msg.detail) : undefined };
      if (S.view === "settings") renderExtensionSection();
    }
    // the parent has spoken: the shown job's Changed files now open the editor's diff, and it has comments to ask for
    const job = first ? S.jobs[S.selected] : null;
    if (job && $("d-changes")) {
      askComments();
      delete $("d-changes").dataset.key;
      renderChanges(job);
    }
  });
  // the zoom keys go to the editor, which zooms the tab: its keybindings don't see keys pressed in this frame
  const mac = /Mac|iPhone|iPad/.test(navigator.platform);
  document.addEventListener("keydown", (e) => {
    const action = zoomKey(e, mac);
    if (!action) return;
    e.preventDefault();
    postToParent({ type: "zoomKey", action });
  });
  // outside links go to the editor; propagation goes on, so a card's own link handlers still keep it shut
  document.addEventListener("click", (e) => {
    const a = parentOrigin && e.target instanceof Element ? e.target.closest("a[href]") : null;
    const url = a ? externalUrl(a.href, location.origin) : null;
    if (!url) return;
    e.preventDefault();
    postToParent({ type: "open", url });
  }, true);
}

renderBell();
S.front = savedView();  // where the back link goes if the page opens straight on a job
route();
connect();  // the first list of repositories it delivers also loads the shown one's queue from GitHub
