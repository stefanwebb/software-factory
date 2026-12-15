"use strict";
// The factory's board in an editor tab. The only module that uses the vscode API: the logic is in lib/.
//
// It finds the machine's one server (server.lock, then /api/ping) every few seconds and frames its page with
// ?embed=vscode. It starts a server only when someone presses a button, with `factory serve --background` (or
// `factory serve` in a terminal), and never stops one: closing the tab or VS Code leaves the server running.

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
const POLL_INTERVAL = 3000;
const INSTALL_URL = "https://github.com/stefanwebb/software-factory#install-into-a-project";

let timer = null;

function activate(context) {
  let panel = null;
  let shown = null; // what the panel shows: its state and framed URL; its HTML is replaced only when this changes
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

  // What the tab shows now, and the factory command's lookup when that is what decided it.
  function currentState() {
    if (found && found.running) return { name: "board", src: repos.boardUrl(found.url, repoName(), true) };
    if (phase === "starting") return { name: "starting" };
    if (phase === "failed") return { name: "failed" };
    const factory = findFactory();
    if (!factory.path) return { name: "notFound", looked: factory.looked };
    return { name: "notRunning" };
  }

  function render(force) {
    if (!panel) return;
    const state = currentState();
    const key = state.name + "\n" + (state.src || "");
    if (!force && key === shown) return;
    shown = key;
    const nonce = crypto.randomBytes(18).toString("base64");
    let html;
    if (state.name === "board") html = view.boardHtml(state.src, found.origin, nonce);
    else if (state.name === "starting") html = view.startingHtml(nonce);
    else if (state.name === "failed") html = view.failedHtml(failure, nonce);
    else if (state.name === "notFound") html = view.notFoundHtml(state.looked, nonce);
    else html = view.notRunningHtml(repos.readRepos(home()), nonce);
    panel.webview.html = html;
  }

  async function check() {
    const answer = await server.findServer(home());
    if (!active) return;
    found = answer;
    if (found.running && phase === "failed") phase = "idle";
    showStatus(found.running);
    render(false);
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
      render(false);
      return;
    }
    phase = "starting";
    render(false);
    const result = await cli.startServer(factory.path, { env: cli.cleanEnv(process.env), cwd: "/" });
    if (!active) return;
    phase = result.ok ? "idle" : "failed";
    failure = result.ok ? "" : result.output;
    if (result.ok) await check();
    else render(false);
  }

  function startInTerminal() {
    const factory = findFactory();
    if (!factory.path) {
      render(false);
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
    render(false);
    await check();
  }

  function onMessage(message) {
    if (!message || typeof message !== "object") return;
    if (message.type === "open") {
      const url = view.safeExternal(message.url);
      if (url) vscode.env.openExternal(vscode.Uri.parse(url, true));
      return;
    }
    if (message.command === "start") start();
    else if (message.command === "terminal") startInTerminal();
    else if (message.command === "showLog") showLog();
    else if (message.command === "choosePath") choosePath();
    else if (message.command === "install") vscode.env.openExternal(vscode.Uri.parse(INSTALL_URL, true));
  }

  // Makes `p` the window's one panel and renders it (as soon as there is an answer from the server).
  function adopt(p) {
    panel = p;
    shown = null;
    p.webview.options = { enableScripts: true, localResourceRoots: [] };
    context.subscriptions.push(
      p.webview.onDidReceiveMessage(onMessage),
      p.onDidDispose(() => {
        if (panel === p) {
          panel = null;
          shown = null;
        }
      }),
    );
    if (found) render(true);
    else poll();
  }

  function openBoard() {
    if (panel) {
      panel.reveal(vscode.ViewColumn.Active);
      return;
    }
    adopt(vscode.window.createWebviewPanel(VIEW_TYPE, "Factory", vscode.ViewColumn.Active, {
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
        adopt(p);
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
