"use strict";
// The factory's board in an editor tab. The only module that uses the vscode API: the logic is in lib/.
//
// It finds the machine's one server (server.lock, then /api/ping) every few seconds and frames its page with
// ?embed=vscode. It starts a server only when someone presses a button, with `factory serve --background` (or
// `factory serve` in a terminal), and never stops one: closing the tab or VS Code leaves the server running.
// A job chosen on the board opens in one job tab beside it (?embed=vscode&tab=job), reused for the next job.

const crypto = require("crypto");
const fs = require("fs");
const os = require("os");
const path = require("path");
const vscode = require("vscode");

const cli = require("./lib/cli");
const repos = require("./lib/repos");
const server = require("./lib/server");
const view = require("./lib/view");

const VIEW_TYPE = "softwareFactory.board";
const JOB_VIEW_TYPE = "softwareFactory.job";
const POLL_INTERVAL = 3000;
const INSTALL_URL = "https://github.com/stefanwebb/software-factory#install-into-a-project";

let timer = null;

function activate(context) {
  // The window's two tabs, each { panel, shown, target } or null. `shown` is what the panel shows, its state and
  // framed URL: its HTML is replaced only when that changes. `target` is the job tab's checked job (jobTarget).
  let board = null;
  let jobTab = null;
  let found = null; // the last findServer answer; null before the first one
  let phase = "idle"; // "idle", "starting" or "failed": what the last press of Start server led to
  let failure = "";
  let polling = false;
  let active = true;

  const home = () => server.factoryHome(process.env, os.homedir());
  const setting = () => vscode.workspace.getConfiguration("softwareFactory").get("path") || "";
  const findFactory = () => cli.findFactory(setting(), process.env, os.homedir());
  const folders = () => (vscode.workspace.workspaceFolders || [])
    .filter((f) => f.uri.scheme === "file")
    .map((f) => f.uri.fsPath);
  const repoName = () => repos.chooseRepo(repos.readRepos(home()), folders());

  const status = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left);
  status.command = "softwareFactory.openBoard";
  context.subscriptions.push(status);
  showStatus(false);
  status.show();

  function showStatus(running) {
    status.text = view.statusText(running);
    status.tooltip = running ? "Open the factory board" : "The factory server isn't running";
  }

  // What a tab shows now (the board, or the job tab's `target`), and the factory command's lookup when that is
  // what decided it.
  function currentState(target) {
    if (found && found.running) {
      if (target) return { name: "job", src: repos.jobUrl(found.url, target.repo, target.job) };
      return { name: "board", src: repos.boardUrl(found.url, repoName(), true) };
    }
    if (phase === "starting") return { name: "starting" };
    if (phase === "failed") return { name: "failed" };
    const factory = findFactory();
    if (!factory.path) return { name: "notFound", looked: factory.looked };
    return { name: "notRunning" };
  }

  function render(tab, force) {
    if (!tab) return;
    const state = currentState(tab.target);
    const key = state.name + "\n" + (state.src || "");
    if (!force && key === tab.shown) return;
    tab.shown = key;
    const nonce = crypto.randomBytes(18).toString("base64");
    let html;
    if (state.name === "board") html = view.boardHtml(state.src, found.origin, nonce);
    else if (state.name === "job") html = view.jobHtml(state.src, found.origin, nonce, tab.target);
    else if (state.name === "starting") html = view.startingHtml(nonce);
    else if (state.name === "failed") html = view.failedHtml(failure, nonce);
    else if (state.name === "notFound") html = view.notFoundHtml(state.looked, nonce);
    else html = view.notRunningHtml(repos.readRepos(home()), nonce);
    tab.panel.webview.html = html;
    if (tab === board && jobTab) tellBoard();  // a new page: it needs to hear which job is beside it again
  }

  function renderAll(force) {
    render(board, force);
    render(jobTab, force);
  }

  // Tells the board which job the job tab shows, or that there is none.
  function tellBoard() {
    if (!board) return;
    const target = jobTab && jobTab.target;
    board.panel.webview.postMessage({ type: "jobTab", repo: target ? target.repo : null, job: target ? target.job : null });
  }

  async function check() {
    const answer = await server.findServer(home());
    if (!active) return;
    found = answer;
    if (found.running && phase === "failed") phase = "idle";
    showStatus(found.running);
    renderAll(false);
  }

  async function poll() {
    if (polling) return;
    polling = true;
    try {
      await check();
    } finally {
      polling = false;
    }
  }

  async function start() {
    if (phase === "starting") return;
    const factory = findFactory();
    if (!factory.path) {
      phase = "idle";
      renderAll(false);
      return;
    }
    phase = "starting";
    renderAll(false);
    const result = await cli.startServer(factory.path, { env: cli.cleanEnv(process.env), cwd: "/" });
    if (!active) return;
    phase = result.ok ? "idle" : "failed";
    failure = result.ok ? "" : result.output;
    if (result.ok) await check();
    else renderAll(false);
  }

  function startInTerminal() {
    const factory = findFactory();
    if (!factory.path) {
      renderAll(false);
      return;
    }
    const terminal = vscode.window.createTerminal({
      name: "Factory server",
      shellPath: factory.path,
      shellArgs: ["serve"],
      cwd: "/",
      env: cli.cleanEnv(process.env),
      strictEnv: true,
    });
    terminal.show();
  }

  async function showLog() {
    const log = path.join(home(), "server.log");
    if (!fs.existsSync(log)) {
      vscode.window.showInformationMessage(`There's no server log yet at ${log}`);
      return;
    }
    const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(log));
    await vscode.window.showTextDocument(doc, { preview: false });
  }

  async function choosePath() {
    const picked = await vscode.window.showOpenDialog({
      canSelectFiles: true, canSelectFolders: false, canSelectMany: false, openLabel: "Use as the factory command",
    });
    if (!picked || !picked.length) return;
    await vscode.workspace.getConfiguration("softwareFactory")
      .update("path", picked[0].fsPath, vscode.ConfigurationTarget.Global);
    renderAll(false);
    await check();
  }

  function onMessage(message) {
    if (!message || typeof message !== "object") return;
    if (message.type === "open") {
      const url = view.safeExternal(message.url);
      if (url) vscode.env.openExternal(vscode.Uri.parse(url, true));
      return;
    }
    if (message.type === "openJob") {
      openJob(message);
      return;
    }
    if (message.command === "start") start();
    else if (message.command === "terminal") startInTerminal();
    else if (message.command === "showLog") showLog();
    else if (message.command === "choosePath") choosePath();
    else if (message.command === "install") vscode.env.openExternal(vscode.Uri.parse(INSTALL_URL, true));
  }

  // Makes `p` one of the window's tabs and renders it (as soon as there is an answer from the server); `onClose`
  // runs when it is closed while still that tab.
  function adopt(p, tab, onClose) {
    p.webview.options = { enableScripts: true, localResourceRoots: [] };
    context.subscriptions.push(
      p.webview.onDidReceiveMessage(onMessage),
      p.onDidDispose(onClose),
    );
    if (found) render(tab, true);
    else poll();
  }

  // Makes `p` the window's one board.
  function adoptBoard(p) {
    const tab = { panel: p, shown: null, target: null };
    board = tab;
    adopt(p, tab, () => {
      if (board === tab) board = null;
    });
  }

  // Makes `p` the window's one job tab, showing `target`, and tells the board.
  function adoptJob(p, target) {
    const tab = { panel: p, shown: null, target };
    jobTab = tab;
    p.title = target.label;
    adopt(p, tab, () => {
      if (jobTab !== tab) return;
      jobTab = null;
      tellBoard();
    });
    tellBoard();
  }

  const listedNames = () => repos.readRepos(home()).map((r) => r.name);

  // The page's openJob: shows that job in the job tab beside the board, opening the tab or reusing it wherever it is.
  function openJob(message) {
    const target = repos.jobTarget(message, listedNames());
    if (!target) return;
    if (!jobTab) {
      adoptJob(vscode.window.createWebviewPanel(JOB_VIEW_TYPE, target.label, vscode.ViewColumn.Beside, {
        enableScripts: true, retainContextWhenHidden: true, localResourceRoots: [],
      }), target);
      return;
    }
    if (jobTab.target.repo === target.repo && jobTab.target.job === target.job) {
      jobTab.panel.reveal();
      return;
    }
    jobTab.target = target;
    jobTab.panel.title = target.label;
    render(jobTab, false);
    jobTab.panel.reveal();
    tellBoard();
  }

  function openBoard() {
    if (board) {
      board.panel.reveal(vscode.ViewColumn.Active);
      return;
    }
    adoptBoard(vscode.window.createWebviewPanel(VIEW_TYPE, "Factory", vscode.ViewColumn.Active, {
      enableScripts: true, retainContextWhenHidden: true, localResourceRoots: [],
    }));
  }

  function openInBrowser() {
    if (!found || !found.running) {
      vscode.window.showInformationMessage("The factory server isn't running");
      return;
    }
    vscode.env.openExternal(vscode.Uri.parse(repos.boardUrl(found.url, repoName(), false), true));
  }

  context.subscriptions.push(
    vscode.commands.registerCommand("softwareFactory.openBoard", openBoard),
    vscode.commands.registerCommand("softwareFactory.openInBrowser", openInBrowser),
    vscode.window.registerWebviewPanelSerializer(VIEW_TYPE, {
      async deserializeWebviewPanel(p) {
        adoptBoard(p);
      },
    }),
    // a job tab comes back on the job its state names, checked again; anything else closes it
    vscode.window.registerWebviewPanelSerializer(JOB_VIEW_TYPE, {
      async deserializeWebviewPanel(p, state) {
        const target = repos.jobTarget(state, listedNames());
        if (!target || jobTab) {
          p.dispose();
          return;
        }
        adoptJob(p, target);
      },
    }),
    { dispose: () => { active = false; } },
  );

  timer = setInterval(poll, POLL_INTERVAL);
  poll();
}

// Only stops polling: the server, and anything else the extension started, keeps running.
function deactivate() {
  if (timer) clearInterval(timer);
  timer = null;
}

module.exports = { activate, deactivate };
