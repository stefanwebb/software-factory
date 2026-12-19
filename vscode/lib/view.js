"use strict";
// The webviews' HTML: the framed board and job tab, and the extension's own screens for when the server isn't running.
// Pure functions of their arguments; every text from a file or a command is escaped.

const { JOB_ID, MAX_REPO, MAX_TITLE } = require("./repos");
const { EXTENSION_STATES, MAX_DETAIL } = require("./update");

// The VS Code colour ids the page's THEME_MAP (static/app.js) reads; a test keeps the two in step.
const THEME_COLOR_IDS = [
  "editor.background",
  "sideBar.background",
  "editorWidget.background",
  "sideBarSectionHeader.background",
  "contrastBorder",
  "panel.border",
  "widget.border",
  "foreground",
  "editor.foreground",
  "descriptionForeground",
  "textLink.foreground",
  "focusBorder",
  "list.inactiveSelectionBackground",
];

function escapeHtml(text) {
  return String(text)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

// A value as a JavaScript literal that is safe inside a <script> element.
function scriptLiteral(value) {
  return JSON.stringify(value).replace(/</g, "\\u003c");
}

// The content security policy: nothing but the nonce's script and style, and frames from the server's origin only.
function csp(origin, nonce) {
  const frame = origin ? `; frame-src ${origin}` : "";
  return `default-src 'none'${frame}; script-src 'nonce-${nonce}'; style-src 'nonce-${nonce}'`;
}

// The URL string when it is an https: address to open outside the editor, else null.
function safeExternal(url) {
  if (typeof url !== "string") return null;
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  return parsed.protocol === "https:" ? url : null;
}

function statusText(running) {
  return running ? "Factory" : "Factory off";
}

function head(policy, nonce, style) {
  return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="${escapeHtml(policy)}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style nonce="${escapeHtml(nonce)}">${style}</style>
</head>`;
}

const BOARD_STYLE = "html, body { margin: 0; padding: 0; width: 100%; height: 100%; overflow: hidden; }"
  + " iframe { display: block; border: 0; width: 100%; height: 100%; }";

// Sends the frame the editor's theme ({ type: "theme", kind, colors }, as the page's acceptMessage takes it) on
// load and on every theme change, and relays the page's { type: "open", url }, { type: "openJob", … },
// { type: "review", repo, job, path? } and its well-formed { type: "showComments", repo, job },
// { type: "deleteComment", repo, job, id } and { type: "commentsSent", repo, job, ids } to the extension, each as a new
// object with only those fields, openJob's title cut to MAX_TITLE characters. The last well-formed
// { type: "jobTab", repo, job } from the extension goes to the frame on receipt and on every load; a well-formed
// { type: "comments", repo, job, comments } goes to it on receipt, rebuilt the same way. Those two are taken only
// from the extension: a sender at the webview's own origin (window.origin, unique to each webview) that isn't the
// frame. VS Code's webview host forwards the extension's messages from its own window at that origin, and sets
// window.parent, window.top and window.frameElement in the webview's document to the document's own window (or
// null), so they can't name the sender. A message from any sender but the extension and the frame is dropped.
// The extension's well-formed { type: "extension", state, detail? } (its update state, for the board's Settings) is
// taken only from the extension too, rebuilt with only those fields and detail cut to MAX_DETAIL characters, and goes
// to the frame on receipt and on every load, as jobTab does. The page's { type: "updateExtension" } and
// { type: "reloadWindow" } go to the extension as { type } only, from the frame alone.
// A job tab passes `state` ({ repo, job, issue, title }), kept for VS Code to restore it with.
//
// Zoom: the Factory factor is the one given here and then each { type: "zoom", factor } from the extension (a finite
// number in 0.05–20; never sent on to the frame). It is independent of the window's zoom, which the script measures:
// window.devicePixelRatio is the display's scale × the workbench's page zoom (1.2 ** level), which reaches the
// webview's iframe. At load the reading is split into a display scale (a multiple of 0.25 in 1–4, within 0.5%) and
// the window's zoom level nearest `windowLevel` (the window.zoomLevel setting) that leaves one; if none does, the
// level is `windowLevel`. Then a matchMedia resolution query, registered again after each change, follows the
// reading: a change by a factor of 1.2 ** n (n a whole number ≠ 0, within 0.5%) is a window zoom by n levels, unless
// the new reading at the same level is a display scale too, and any other change is a display change, which leaves
// the size alone. The frame is laid out at 1/F of the tab's size and scaled by F = factor / 1.2 ** level. What can't
// be told apart is taken as a display change: moving between displays whose scales differ by 1.2 ** n (125%↔150%,
// 250%↔300%), which also means zooming the window to a reading that looks like a display's (one step in on a 125%
// display) isn't offset; editing window.zoomLevel by a fraction of a step while a tab is open; and, at load, a
// per-window zoom that also reads as a plausible display scale.
// The page's { type: "zoomKey", action } (a zoom key pressed inside it) goes to the extension as a new object, for
// action "in", "out" or "reset" only.
function frameScript(origin, state, factor, windowLevel) {
  return `(function () {
  const vscode = acquireVsCodeApi();
  const ORIGIN = ${scriptLiteral(origin)};
  const SELF = window.origin;
  const IDS = ${scriptLiteral(THEME_COLOR_IDS)};
  const JOB_ID = ${JOB_ID};
  const EXTENSION_STATES = ${scriptLiteral(EXTENSION_STATES)};
  const HINT = ${scriptLiteral(windowLevel)};
  const frame = document.getElementById("board");
  let level = 1;  // the Factory factor
  let z = HINT;  // the window's zoom level
  const near = (a, b) => Math.abs(a / b - 1) <= 0.005;
  const inLevels = (v) => v >= -8 && v <= 8;
  function reading() {
    const d = window.devicePixelRatio;
    return typeof d === "number" && Number.isFinite(d) && d > 0 ? d : null;
  }
  function plausibleScale(s) {
    const q = Math.round(s * 4) / 4;
    return q >= 1 && q <= 4 && near(s, q);
  }
  function measure(d) {
    const candidates = [];
    for (let n = -16; n <= 16; n++) if (inLevels(HINT + n)) candidates.push(HINT + n);
    candidates.sort((a, b) => Math.abs(a - HINT) - Math.abs(b - HINT) || Math.abs(a) - Math.abs(b));
    return candidates.find((c) => plausibleScale(d / 1.2 ** c)) ?? HINT;
  }
  function watch(d) {
    if (typeof window.matchMedia !== "function") return;
    const query = window.matchMedia("(resolution: " + d + "dppx)");
    if (!query || typeof query.addEventListener !== "function") return;
    query.addEventListener("change", function changed() {
      query.removeEventListener("change", changed);
      const next = reading();
      if (next === null) return watch(d);
      // a window zoom, unless the new reading at the same level is a display scale too; anything else is a display's
      const n = Math.round(Math.log(next / d) / Math.log(1.2));
      if (n !== 0 && near(next / d, 1.2 ** n) && inLevels(z + n) && !plausibleScale(next / 1.2 ** z)) {
        z += n;
        render();
      }
      watch(next);
    });
  }
  function render() {
    const f = level / 1.2 ** z;
    if (!Number.isFinite(f) || f < 0.05 || f > 20) return;
    frame.style.width = frame.style.height = (100 / f) + "%";
    frame.style.transform = "scale(" + f + ")";
    frame.style.transformOrigin = "0 0";
  }
  function applyZoom(f) {
    level = f;
    render();
  }
  const first = reading();
  if (first !== null) z = measure(first);
  applyZoom(${scriptLiteral(factor)});
  if (first !== null) watch(first);${state ? `
  vscode.setState(${scriptLiteral(state)});` : ""}
  let jobTab = null;
  let extState = null;
  function kind() {
    const c = document.body.classList;
    if (c.contains("vscode-high-contrast-light")) return "high-contrast-light";
    if (c.contains("vscode-high-contrast")) return "high-contrast";
    if (c.contains("vscode-light")) return "light";
    return "dark";
  }
  function colors() {
    const style = getComputedStyle(document.documentElement);
    const out = {};
    for (const id of IDS) {
      const value = style.getPropertyValue("--vscode-" + id.replace(/\\./g, "-")).trim();
      if (value) out[id] = value;
    }
    return out;
  }
  function sendTheme() {
    if (frame.contentWindow) frame.contentWindow.postMessage({ type: "theme", kind: kind(), colors: colors() }, ORIGIN);
  }
  function sendJobTab() {
    if (jobTab && frame.contentWindow) frame.contentWindow.postMessage(jobTab, ORIGIN);
  }
  function sendExtState() {
    if (extState && frame.contentWindow) frame.contentWindow.postMessage(extState, ORIGIN);
  }
  // { state } of the known states, and a string detail when, and only when, the state is failed
  function validExtension(data) {
    return EXTENSION_STATES.includes(data.state)
      && (data.state === "failed" ? typeof data.detail === "string" : data.detail === undefined);
  }
  function validJobTab(data) {
    if (data.repo === null && data.job === null) return true;
    return typeof data.repo === "string" && data.repo.length >= 1 && data.repo.length <= ${MAX_REPO}
      && !/\\p{Cc}/u.test(data.repo) && typeof data.job === "string" && JOB_ID.test(data.job);
  }
  // the comment messages: a repository and a job always, and ids, paths, lines, sides and commits of their shape
  const validRepo = (v) => typeof v === "string" && v.length >= 1 && v.length <= ${MAX_REPO} && !/\\p{Cc}/u.test(v);
  const validJob = (v) => typeof v === "string" && JOB_ID.test(v);
  const validId = (v) => typeof v === "string" && /^[A-Za-z0-9-]{1,64}$/.test(v);
  function cleanComment(c) {
    if (!c || typeof c !== "object" || !validId(c.id) || typeof c.path !== "string" || !c.path
        || /\\p{Cc}/u.test(c.path) || !Number.isInteger(c.line) || c.line < 1
        || !(c.end_line === null || (Number.isInteger(c.end_line) && c.end_line >= c.line))
        || (c.side !== "new" && c.side !== "old") || typeof c.commit !== "string" || !/^[0-9a-f]{40}$/.test(c.commit)
        || typeof c.text !== "string") return null;
    return { id: c.id, path: c.path, line: c.line, end_line: c.end_line, side: c.side, commit: c.commit, text: c.text };
  }
  function cleanComments(data) {
    if (!validRepo(data.repo) || !validJob(data.job) || !Array.isArray(data.comments)) return null;
    const list = data.comments.map(cleanComment);
    return list.every(Boolean) ? { type: "comments", repo: data.repo, job: data.job, comments: list } : null;
  }
  function cleanPageComments(data) {
    if (!validRepo(data.repo) || !validJob(data.job)) return null;
    const out = { type: data.type, repo: data.repo, job: data.job };
    if (data.type === "showComments") return out;
    if (data.type === "deleteComment" && validId(data.id)) return Object.assign(out, { id: data.id });
    if (data.type === "commentsSent" && Array.isArray(data.ids) && data.ids.every(validId)) {
      return Object.assign(out, { ids: data.ids.slice() });
    }
    return null;
  }
  frame.addEventListener("load", () => {
    sendTheme();
    sendJobTab();
    sendExtState();
  });
  new MutationObserver(sendTheme).observe(document.body, { attributes: true, attributeFilter: ["class"] });
  new MutationObserver(sendTheme).observe(document.documentElement, { attributes: true, attributeFilter: ["style"] });
  window.addEventListener("message", (event) => {
    const data = event.data;
    if (!data || typeof data !== "object") return;
    if (event.origin === SELF && event.source && event.source !== frame.contentWindow) {  // from the extension
      if (data.type === "zoom") {
        const f = data.factor;
        if (typeof f === "number" && Number.isFinite(f) && f >= 0.05 && f <= 20) applyZoom(f);
        return;
      }
      if (data.type === "comments") {
        const list = cleanComments(data);
        if (list && frame.contentWindow) frame.contentWindow.postMessage(list, ORIGIN);
        return;
      }
      if (data.type === "extension") {
        if (!validExtension(data)) return;
        extState = { type: "extension", state: data.state };
        if (data.state === "failed") extState.detail = Array.from(data.detail).slice(0, ${MAX_DETAIL}).join("");
        sendExtState();
        return;
      }
      if (data.type !== "jobTab" || !validJobTab(data)) return;
      jobTab = { type: "jobTab", repo: data.repo, job: data.job };
      sendJobTab();
      return;
    }
    if (event.source !== frame.contentWindow) return;  // neither the extension nor the board
    if (event.origin !== ORIGIN) return;
    if (data.type === "open" && typeof data.url === "string") vscode.postMessage({ type: "open", url: data.url });
    if (data.type === "openJob") {
      const out = { type: "openJob" };
      for (const [key, type] of [["repo", "string"], ["job", "string"], ["issue", "number"], ["title", "string"]]) {
        if (typeof data[key] === type) out[key] = data[key];
      }
      if (typeof out.title === "string") out.title = Array.from(out.title).slice(0, ${MAX_TITLE}).join("");
      vscode.postMessage(out);
    }
    if (data.type === "review" && typeof data.repo === "string" && typeof data.job === "string"
        && (data.path === undefined || typeof data.path === "string")) {
      const review = { type: "review", repo: data.repo, job: data.job };
      if (typeof data.path === "string") review.path = data.path;
      vscode.postMessage(review);
    }
    if (data.type === "showComments" || data.type === "deleteComment" || data.type === "commentsSent") {
      const out = cleanPageComments(data);
      if (out) vscode.postMessage(out);
    }
    if (data.type === "zoomKey" && ["in", "out", "reset"].includes(data.action)) {
      vscode.postMessage({ type: "zoomKey", action: data.action });
    }
    if (data.type === "updateExtension" || data.type === "reloadWindow") vscode.postMessage({ type: data.type });
  });
})();`;
}

function frameHtml(src, origin, nonce, title, state, factor, windowLevel) {
  return `${head(csp(origin, nonce), nonce, BOARD_STYLE)}
<body>
<iframe id="board" title="${escapeHtml(title)}" src="${escapeHtml(src)}"></iframe>
<script nonce="${escapeHtml(nonce)}">${frameScript(origin, state, factor, windowLevel)}</script>
</body>
</html>
`;
}

// The board: one full-size frame pointed straight at the server, zoomed by `factor` whatever the window's zoom
// (see frameScript; `windowLevel` is the window.zoomLevel setting, where its measurement starts).
function boardHtml(src, origin, nonce, factor = 1, windowLevel = 0) {
  return frameHtml(src, origin, nonce, "Factory board", null, factor, windowLevel);
}

// The job tab, in the board's editor group: the same frame on one job's address. `target` is the checked
// { repo, job, issue, title }, kept as the webview's state so that VS Code can restore the tab after a reload.
function jobHtml(src, origin, nonce, target, factor = 1, windowLevel = 0) {
  const { repo, job, issue, title } = target;
  return frameHtml(src, origin, nonce, "Factory job", { repo, job, issue, title }, factor, windowLevel);
}

const SCREEN_STYLE = `
body { font-family: var(--vscode-font-family); font-size: var(--vscode-font-size); color: var(--vscode-foreground);
  background: var(--vscode-editor-background); padding: 24px 32px; max-width: 48em; line-height: 1.5; }
h1 { font-size: 1.4em; font-weight: 600; margin: 0 0 12px; }
p { margin: 0 0 12px; }
.muted { color: var(--vscode-descriptionForeground); }
ul { margin: 0 0 16px; padding-left: 20px; }
code, pre { font-family: var(--vscode-editor-font-family); }
pre { background: var(--vscode-textCodeBlock-background); padding: 8px 12px; white-space: pre-wrap;
  overflow-wrap: anywhere; max-height: 50vh; overflow: auto; }
.buttons { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 16px; }
button { font: inherit; padding: 4px 14px; border: 1px solid var(--vscode-button-border, transparent);
  border-radius: 2px; color: var(--vscode-button-foreground); background: var(--vscode-button-background);
  cursor: pointer; }
button:hover { background: var(--vscode-button-hoverBackground); }
button.secondary { color: var(--vscode-button-secondaryForeground);
  background: var(--vscode-button-secondaryBackground); }
button.secondary:hover { background: var(--vscode-button-secondaryHoverBackground); }
button:focus-visible { outline: 1px solid var(--vscode-focusBorder); outline-offset: 2px; }
`;

// Each button posts { command } to the extension.
const SCREEN_SCRIPT = `(function () {
  const vscode = acquireVsCodeApi();
  for (const button of document.querySelectorAll("button[data-command]")) {
    button.addEventListener("click", () => vscode.postMessage({ command: button.dataset.command }));
  }
})();`;

function button(command, label, secondary) {
  return `<button type="button" data-command="${command}"${secondary ? ' class="secondary"' : ""}>${label}</button>`;
}

function screen(body, nonce) {
  return `${head(csp(null, nonce), nonce, SCREEN_STYLE)}
<body>
${body}
<script nonce="${escapeHtml(nonce)}">${SCREEN_SCRIPT}</script>
</body>
</html>
`;
}

function notRunningHtml(repos, nonce) {
  const list = repos.length
    ? `<ul>${repos.map((r) => `<li><strong>${escapeHtml(r.name)}</strong> <span class="muted">${escapeHtml(r.path)}</span></li>`).join("")}</ul>`
    : "<p class=\"muted\">No repositories are on this machine's list yet.</p>";
  return screen(`<h1>The factory server isn't running</h1>
<p>One server serves every repository on this machine, and it keeps running after VS Code closes.</p>
<p>Repositories on this machine's list:</p>
${list}
<div class="buttons">${button("start", "Start server")}${button("terminal", "Start in a terminal", true)}</div>`, nonce);
}

function startingHtml(nonce) {
  return screen(`<h1>Starting the factory server…</h1>
<div class="buttons">${button("showLog", "Show log", true)}</div>`, nonce);
}

function failedHtml(output, nonce) {
  const printed = output ? `<pre>${escapeHtml(output)}</pre>` : "<p class=\"muted\">It printed nothing.</p>";
  return screen(`<h1>The factory server didn't start</h1>
${printed}
<div class="buttons">${button("start", "Try again")}${button("showLog", "Show log", true)}</div>`, nonce);
}

function notFoundHtml(looked, nonce) {
  return screen(`<h1>Couldn't find the <code>factory</code> command</h1>
<p>Looked in:</p>
<ul>${looked.map((place) => `<li><code>${escapeHtml(place)}</code></li>`).join("")}</ul>
<div class="buttons">${button("choosePath", "Choose the factory command…")}${button("install", "Install instructions", true)}</div>`,
  nonce);
}

module.exports = {
  THEME_COLOR_IDS, escapeHtml, csp, safeExternal, statusText,
  boardHtml, jobHtml, notRunningHtml, startingHtml, failedHtml, notFoundHtml,
};
