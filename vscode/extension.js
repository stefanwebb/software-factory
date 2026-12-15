"use strict";
// The factory's board in an editor tab. The only module that uses the vscode API: the logic is in lib/.
//
// It finds the machine's one server (server.lock, then /api/ping) every few seconds and frames its page with
// ?embed=vscode. It starts a server only when someone presses a button, with `factory serve --background` (or
// `factory serve` in a terminal), and never stops one: closing the tab or VS Code leaves the server running.
//
// The page's Review changes asks for a job's changes by name only. The extension fetches the job's /changes itself,
// checks the commits are in the local repository and opens them in the diff editor; its content provider reads only
// the commits and paths of a review it opened. When that can't be done it says why and offers the PR on GitHub.

const crypto = require("crypto");
const fs = require("fs");
const os = require("os");
const path = require("path");
const vscode = require("vscode");

const cli = require("./lib/cli");
const repos = require("./lib/repos");
const review = require("./lib/review");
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

  // ---- reviewing a job's changes ----

  const reviews = review.createRegistry();
  const listed = (repo) => repos.readRepos(home()).find((r) => r.name === repo) || null;
  const toUri = (parts) => vscode.Uri.from(parts);
  const jobUrl = (repo, job) => new URL(
    `api/repos/${encodeURIComponent(repo)}/jobs/${encodeURIComponent(job)}`, found.url).href;

  // Serves only the sides of a review the extension opened, read from the repository's folder in repos.json.
  const provider = {
    async provideTextDocumentContent(uri) {
      const side = review.parseUri({ scheme: uri.scheme, path: uri.path, query: uri.query });
      if (side && side.empty) return "";
      if (!side || !review.isSha(side.sha) || !reviews.allows(side.repo, side.sha, side.path)) {
        throw new Error("Not part of a review the extension opened");
      }
      const entry = listed(side.repo);
      if (!entry) throw new Error(`${side.repo} isn't on this machine's list of repositories`);
      return review.gitShow(entry.path, side.sha, side.path, cli.cleanEnv(process.env));
    },
  };
  context.subscriptions.push(vscode.workspace.registerTextDocumentContentProvider(review.SCHEME, provider));

  // Says why the changes can't be shown here, offering the job's PR on GitHub when it has one.
  async function fallback(repo, job, reason) {
    let url = null;
    if (found && found.running) {
      const answer = await server.getJson(jobUrl(repo, job));
      const pr = answer.ok ? answer.data.pr_url : null;
      if (typeof pr === "string") url = view.safeExternal(pr.replace(/\/+$/, "") + "/files");
    }
    if (!url) {
      vscode.window.showWarningMessage(reason);
      return;
    }
    const choice = await vscode.window.showWarningMessage(reason, "Open on GitHub");
    if (choice === "Open on GitHub") await vscode.env.openExternal(vscode.Uri.parse(url, true));
  }

  async function startReview({ repo, job, path: file }) {
    if (!found || !found.running) return fallback(repo, job, "The factory server isn't running");
    const entry = listed(repo);
    if (!entry) return fallback(repo, job, `${repo} isn't on this machine's list of repositories`);
    let isDir = false;
    try {
      isDir = fs.statSync(entry.path).isDirectory();
    } catch {
      isDir = false;
    }
    if (!isDir) return fallback(repo, job, `${repo}'s folder ${entry.path} is missing`);
    const answer = await server.getJson(`${jobUrl(repo, job)}/changes`);
    if (!answer.ok) return fallback(repo, job, `Couldn't load the job's changes: ${answer.error}`);
    const data = answer.data;
    if (data.available !== true) {
      const message = typeof data.message === "string" && data.message ? data.message : "";
      return fallback(repo, job, message || "The job's changes aren't available");
    }
    const base = data.base && data.base.sha;
    const head = data.head && data.head.sha;
    const files = review.textFiles(data);
    if (!review.isSha(base) || !review.isSha(head) || !files) {
      return fallback(repo, job, "The server's answer wasn't understood");
    }
    const index = file === null ? -1 : files.findIndex((f) => f.path === file);
    if (file !== null && index < 0) {
      vscode.window.showWarningMessage(`${file} isn't one of the job's changed files`);
      return undefined;
    }
    const env = cli.cleanEnv(process.env);
    for (const sha of [base, head]) {
      if (!(await review.hasCommit(entry.path, sha, env))) {
        return fallback(repo, job, `The commit ${sha.slice(0, 7)} isn't in ${entry.path}`);
      }
    }
    reviews.register(repo, base, head, files);
    const entries = review.diffEntries(repo, base, head, files);
    if (file !== null) {
      const { left, right } = entries[index];
      return vscode.commands.executeCommand("vscode.diff", toUri(left), toUri(right), `${job}: ${file}`);
    }
    if (!entries.length) {
      vscode.window.showInformationMessage("The job changes no text files");
      return undefined;
    }
    if (!(await vscode.commands.getCommands(true)).includes("vscode.changes")) {
      return fallback(repo, job, "This version of VS Code can't show a multi-file diff");
    }
    return vscode.commands.executeCommand("vscode.changes", `Changes in ${job}`,
      entries.map((e) => [toUri(e.resource), toUri(e.left), toUri(e.right)]));
  }

  function onMessage(message) {
    if (!message || typeof message !== "object") return;
    if (message.type === "open") {
      const url = view.safeExternal(message.url);
      if (url) vscode.env.openExternal(vscode.Uri.parse(url, true));
      return;
    }
    if (message.type === "review") {
      const asked = review.parseMessage(message);
      if (asked) {
        startReview(asked).catch((err) => {
          vscode.window.showWarningMessage(`Couldn't open the job's changes: ${err && err.message}`);
        });
      }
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
