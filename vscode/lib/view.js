"use strict";
// The webview's HTML: the framed board, and the extension's own screens for when the server isn't running.
// Pure functions of their arguments; every text from a file or a command is escaped.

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
// load and on every theme change, and relays the page's { type: "open", url } and { type: "review", repo, job,
// path? } to the extension, each as a new object with only those fields.
function boardScript(origin) {
  return `(function () {
  const vscode = acquireVsCodeApi();
  const ORIGIN = ${scriptLiteral(origin)};
  const IDS = ${scriptLiteral(THEME_COLOR_IDS)};
  const frame = document.getElementById("board");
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
  frame.addEventListener("load", sendTheme);
  new MutationObserver(sendTheme).observe(document.body, { attributes: true, attributeFilter: ["class"] });
  new MutationObserver(sendTheme).observe(document.documentElement, { attributes: true, attributeFilter: ["style"] });
  window.addEventListener("message", (event) => {
    if (event.source !== frame.contentWindow || event.origin !== ORIGIN) return;
    const data = event.data;
    if (!data || typeof data !== "object") return;
    if (data.type === "open" && typeof data.url === "string") {
      vscode.postMessage({ type: "open", url: data.url });
    } else if (data.type === "review" && typeof data.repo === "string" && typeof data.job === "string"
               && (data.path === undefined || typeof data.path === "string")) {
      const review = { type: "review", repo: data.repo, job: data.job };
      if (typeof data.path === "string") review.path = data.path;
      vscode.postMessage(review);
    }
  });
})();`;
}

// The board: one full-size frame pointed straight at the server.
function boardHtml(src, origin, nonce) {
  return `${head(csp(origin, nonce), nonce, BOARD_STYLE)}
<body>
<iframe id="board" title="Factory board" src="${escapeHtml(src)}"></iframe>
<script nonce="${escapeHtml(nonce)}">${boardScript(origin)}</script>
</body>
</html>
`;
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
  boardHtml, notRunningHtml, startingHtml, failedHtml, notFoundHtml,
};
