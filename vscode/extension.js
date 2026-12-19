"use strict";
// The factory's board in an editor tab. The only module that uses the vscode API: the logic is in lib/.
//
// It finds the machine's one server (server.lock, then /api/ping) every few seconds and frames its page with
// ?embed=vscode. It starts a server only when someone presses a button, with `factory serve --background` (or
// `factory serve --foreground` in a terminal), and never stops one: closing the tab or VS Code leaves the server
// running. When serve's output says no menu bar icon started on a Mac, it shows a warning with the reason.
// A job chosen on the board opens in one job tab in the board's editor group (?embed=vscode&tab=job), reused for the next job.
// The Software Factory icon in the activity bar shows a view of welcome buttons only; showing it opens the board.
//
// The page's Review changes asks for a job's changes by name only. The extension fetches the job's /changes itself,
// checks the commits are in the local repository and opens them in the diff editor; its content provider reads only
// the commits and paths of a review it opened. When that can't be done it says why and offers the PR on GitHub.
//
// Line comments written in that diff stay unsent, per job, in globalState. A page that shows a job asks for its
// comments (showComments) and gets them again whenever they change; it sends them with its feedback and says which
// went (commentsSent). Nothing goes to the server from here.
//
// When the server's copy of the extension is a different build from this one (fingerprint.json, written by
// `factory vscode`), it offers Update once per server build and window; Update runs `factory vscode`. The board's
// Settings view shows the same state ({ type: "extension", state, detail? }, sent to the board on each render and on
// each change) and has its own Update extension (updateExtension) and Reload Window (reloadWindow). Both Updates share
// one run per window; one started from Settings shows no notifications, and counts as that build's offer.

const crypto = require("crypto");
const fs = require("fs");
const os = require("os");
const path = require("path");
const vscode = require("vscode");

const cli = require("./lib/cli");
const comments = require("./lib/comments");
const repos = require("./lib/repos");
const review = require("./lib/review");
const server = require("./lib/server");
const update = require("./lib/update");
const view = require("./lib/view");
const zoom = require("./lib/zoom");

const VIEW_TYPE = "softwareFactory.board";
const JOB_VIEW_TYPE = "softwareFactory.job";
const TREE_VIEW = "softwareFactory.factory";
const RUNNING_KEY = "softwareFactory.serverRunning";
const POLL_INTERVAL = 3000;
const UPDATE_TIMEOUT = 120000;
const INSTALL_URL = "https://github.com/stefanwebb/software-factory#install-into-a-project";

let timer = null;

function activate(context) {
  // The window's two tabs, each { panel, shown, target, watching } or null. `shown` is what the panel shows, its
  // state and framed URL: its HTML is replaced only when that changes. `target` is the job tab's checked job
  // (jobTarget). `watching` is the { repo, job } of the page's last showComments.
  let board = null;
  let jobTab = null;
  let found = null; // the last findServer answer; null before the first one
  let phase = "idle"; // "idle", "starting" or "failed": what the last press of Start server led to
  let failure = "";
  let polling = false;
  let active = true;
  const own = update.readFingerprint(__dirname); // this build's fingerprint; null for a hand-built extension
  let offered = null; // the server's build already offered in this window
  // the window's last `factory vscode` run: its phase, the server build it ran against and a failure's last line
  let run = { phase: "idle", served: null, detail: "" };
  let lastSent = null; // the JSON of the last extension message sent to the board
  // The tabs' icon: the activity bar's mark (a factory between braces), in the logo's dark blue on light themes, light
  // blue on dark.
  const tabIcon = {
    light: vscode.Uri.joinPath(context.extensionUri, "media", "factory-light.svg"),
    dark: vscode.Uri.joinPath(context.extensionUri, "media", "factory-dark.svg"),
  };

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
    vscode.commands.executeCommand("setContext", RUNNING_KEY, running);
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
    tab.watching = null;  // a new page asks again
    const nonce = crypto.randomBytes(18).toString("base64");
    let html;
    if (state.name === "board") html = view.boardHtml(state.src, found.origin, nonce, zoomFactor(), windowLevel());
    else if (state.name === "job") {
      html = view.jobHtml(state.src, found.origin, nonce, tab.target, zoomFactor(), windowLevel());
    }
    else if (state.name === "starting") html = view.startingHtml(nonce);
    else if (state.name === "failed") html = view.failedHtml(failure, nonce);
    else if (state.name === "notFound") html = view.notFoundHtml(state.looked, nonce);
    else html = view.notRunningHtml(repos.readRepos(home()), nonce);
    tab.panel.webview.html = html;
    if (tab === board && jobTab) tellBoard();  // a new page: it needs to hear which job is open in the job tab again
    if (tab === board) tellExtensionState(true);  // and the extension's state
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

  // What the board's Settings view says about this extension (update.pageState), or null.
  const extensionState = () => update.pageState(own, found && found.running ? found.extension : null, run);

  // Tells the board's page the extension's state, unless there is none or it was the last one sent (`force`: a new
  // page, which hasn't heard it, or one that may show another state). With none, the next one is always sent.
  function tellExtensionState(force) {
    const state = extensionState();
    if (!state) lastSent = null;
    if (!board || !state) return;
    const message = { type: "extension", ...state };
    const json = JSON.stringify(message);
    if (!force && json === lastSent) return;
    lastSent = json;
    board.panel.webview.postMessage(message);
  }

  // ---- the Factory tabs' own zoom ----

  const zoomSetting = () => vscode.workspace.getConfiguration("softwareFactory").get("zoom");
  const zoomFactor = () => zoom.factor(zoomSetting());
  // where the webview's measurement of the window's zoom starts (see frameScript in lib/view.js)
  const windowLevel = () => zoom.windowLevel(vscode.workspace.getConfiguration("window").get("zoomLevel"));

  async function setZoom(value) {
    await vscode.workspace.getConfiguration("softwareFactory").update("zoom", value, vscode.ConfigurationTarget.Global);
    vscode.window.setStatusBarMessage(zoom.statusMessage(value), 3000);
  }

  const zoomIn = () => setZoom(zoom.stepped(zoomSetting(), zoom.STEP));
  const zoomOut = () => setZoom(zoom.stepped(zoomSetting(), -zoom.STEP));
  const zoomReset = () => setZoom(zoom.DEFAULT);

  // A new zoom reaches the open tabs as a message: their HTML isn't replaced, so the page doesn't reload.
  context.subscriptions.push(vscode.workspace.onDidChangeConfiguration((e) => {
    if (!e.affectsConfiguration("softwareFactory.zoom")) return;
    const message = { type: "zoom", factor: zoomFactor() };
    for (const tab of [board, jobTab]) {
      if (tab) tab.panel.webview.postMessage(message);
    }
  }));

  async function check() {
    const answer = await server.findServer(home());
    if (!active) return;
    found = answer;
    if (found.running && phase === "failed") phase = "idle";
    showStatus(found.running);
    renderAll(false);
    if (found.running && update.shouldOffer(own, found.extension, offered)) {
      offered = found.extension;
      offerUpdate();
    }
    tellExtensionState(false);
  }

  // ---- updating the extension ----

  // Runs `factory vscode` against the server's current build, telling the board each step, unless a run is already
  // going (then { started: false }). `source` is who asked: "settings" or "notification". Resolves
  // { started: true, result } with runUpdate's { ok, output }.
  async function runExtensionUpdate(source) {
    if (run.phase === "updating") return { started: false, result: null };
    const served = found && found.running ? found.extension : null;
    run = { phase: "updating", served, detail: "" };
    tellExtensionState(false);
    let result;
    try {
      const factory = findFactory();
      result = factory.path
        ? await update.runUpdate(factory.path, { env: cli.cleanEnv(process.env), cwd: "/", timeoutMs: UPDATE_TIMEOUT })
        : { ok: false, output: "the factory command wasn't found" };
    } catch (err) {
      result = { ok: false, output: String(err && err.message) };
    }
    run = result.ok ? { phase: "updated", served, detail: "" }
      : { phase: "failed", served, detail: update.cutDetail(update.lastLine(result.output)) };
    tellExtensionState(false);
    return { started: true, result };
  }

  // Offers the server's build of the extension once per window (`offered`); Update runs `factory vscode`, unless a
  // run (from Settings) is already going, whose progress Settings shows.
  async function offerUpdate() {
    try {
      const choice = await vscode.window.showInformationMessage(
        "A newer Software Factory extension is available", "Update");
      if (choice !== "Update" || !active) return;
      const { started, result } = await runExtensionUpdate("notification");
      if (!started) return;
      if (!result.ok) {
        vscode.window.showWarningMessage(`Couldn't update the extension: ${update.lastLine(result.output)}`);
        return;
      }
      const reload = await vscode.window.showInformationMessage(
        "The Software Factory extension was updated. Reload the window to use it.", "Reload Window");
      if (reload === "Reload Window") await vscode.commands.executeCommand("workbench.action.reloadWindow");
    } catch (err) {
      vscode.window.showWarningMessage(`Couldn't update the extension: ${err && err.message}`);
    }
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
    if (result.ok) {
      const warning = cli.iconWarning(result.output, process.platform);
      if (warning !== null) vscode.window.showWarningMessage(warning);
      await check();
    } else renderAll(false);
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
      shellArgs: ["serve", "--foreground"],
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

  // ---- line comments in the diff ----

  const store = comments.createStore(context.globalState);
  const stages = new Map();  // "<repo>\n<job>" → the job's stage when its diff was last opened; null when unknown
  const drawn = new Map();  // comment id → { repo, job, thread, view }: the comments shown in the editor
  const jobKey = (repo, job) => `${repo}\n${job}`;
  const commentable = (repo, job) => comments.COMMENTABLE.includes(stages.get(jobKey(repo, job)));

  // A side of a diff the extension opened, as review.parseUri gives it, when it names its job and side; else null.
  function reviewSide(uri) {
    const side = uri ? review.parseUri({ scheme: uri.scheme, path: uri.path, query: uri.query }) : null;
    if (!side || side.empty || side.job === null || (side.side !== "new" && side.side !== "old")) return null;
    return reviews.allows(side.repo, side.sha, side.path) ? side : null;
  }

  const controller = vscode.comments.createCommentController("softwareFactory.comments", "Factory");
  controller.commentingRangeProvider = {
    provideCommentingRanges(document) {
      const side = reviewSide(document.uri);
      if (!side || !commentable(side.repo, side.job)) return [];
      return [new vscode.Range(0, 0, Math.max(document.lineCount - 1, 0), 0)];
    },
  };
  context.subscriptions.push(controller);

  // Sends a job's unsent comments to every tab whose page shows that job.
  function tellComments(repo, job) {
    const message = comments.pageMessage(repo, job, store.list(repo, job));
    for (const tab of [board, jobTab]) {
      if (tab && tab.watching && tab.watching.repo === repo && tab.watching.job === job) {
        tab.panel.webview.postMessage(message);
      }
    }
  }

  // Shows comment `c` in `thread`, as not sent yet.
  function draw(c, thread) {
    const view = { id: c.id, body: c.text, savedBody: c.text, mode: vscode.CommentMode.Preview,
                   author: { name: "You" }, label: "Not sent", contextValue: "unsent" };
    drawn.set(c.id, { repo: c.repo, job: c.job, thread, view });
    thread.comments = [...thread.comments, view];
  }

  // Takes comment `id` of the job off its thread, and disposes of the thread when it was the last one.
  function undraw(repo, job, id) {
    const at = drawn.get(id);
    if (!at || at.repo !== repo || at.job !== job) return;
    drawn.delete(id);
    at.thread.comments = at.thread.comments.filter((v) => v !== at.view);
    if (!at.thread.comments.length) at.thread.dispose();
  }

  async function removeComments(repo, job, ids) {
    await store.remove(repo, job, ids);
    for (const id of ids) undraw(repo, job, id);
    tellComments(repo, job);
  }

  // Threads for the job's stored comments on the diff's sides that aren't shown yet (grouped by side and lines), and
  // replies only while the job takes feedback.
  function showThreads(repo, job, entries) {
    const list = store.list(repo, job).filter((c) => !drawn.has(c.id));
    const threads = new Map();
    for (const entry of entries) {
      for (const sideParts of [entry.left, entry.right]) {
        const side = review.parseUri(sideParts);
        if (side.empty) continue;
        for (const c of comments.forSide(list, side.sha, side.path, side.side)) {
          const key = JSON.stringify([sideParts.path, sideParts.query, c.line, c.end_line]);
          let thread = threads.get(key);
          if (!thread) {
            const last = (c.end_line ?? c.line) - 1;
            thread = controller.createCommentThread(toUri(sideParts), new vscode.Range(c.line - 1, 0, last, 0), []);
            threads.set(key, thread);
          }
          draw(c, thread);
        }
      }
    }
    const canReply = commentable(repo, job);
    for (const at of drawn.values()) {
      if (at.repo === repo && at.job === job) at.thread.canReply = canReply;
    }
  }

  // Comment (a new thread) and Reply: a new comment on the thread's lines.
  async function addComment(reply) {
    const thread = reply && reply.thread;
    if (!thread) return;
    const side = reviewSide(thread.uri);
    const range = thread.range;
    const c = side && range && commentable(side.repo, side.job)
      ? comments.makeComment(side, { start: range.start.line, end: range.end.line }, reply.text, crypto.randomUUID())
      : null;
    if (!c) {
      if (!thread.comments.length) thread.dispose();
      return;
    }
    await store.add(c);
    draw(c, thread);
    thread.canReply = true;
    tellComments(c.repo, c.job);
  }

  const redraw = (at) => { at.thread.comments = [...at.thread.comments]; };
  const bodyText = (body) => (typeof body === "string" ? body : body && typeof body.value === "string" ? body.value : "");

  function editComment(view) {
    const at = view && drawn.get(view.id);
    if (!at) return;
    at.view.mode = vscode.CommentMode.Editing;
    redraw(at);
  }

  // Save: keeps the edited text, unless it is only whitespace.
  async function saveComment(view) {
    const at = view && drawn.get(view.id);
    if (!at) return;
    const text = bodyText(at.view.body);
    if (text.trim()) {
      await store.edit(at.repo, at.job, view.id, text);
      at.view.savedBody = text;
    }
    at.view.body = at.view.savedBody;
    at.view.mode = vscode.CommentMode.Preview;
    redraw(at);
    tellComments(at.repo, at.job);
  }

  function cancelEdit(view) {
    const at = view && drawn.get(view.id);
    if (!at) return;
    at.view.body = at.view.savedBody;
    at.view.mode = vscode.CommentMode.Preview;
    redraw(at);
  }

  async function deleteComment(view) {
    const at = view && drawn.get(view.id);
    if (at) await removeComments(at.repo, at.job, [view.id]);
  }

  // The page's showComments, deleteComment and commentsSent, checked again here.
  async function pageComments(message, tab) {
    const asked = comments.parsePageMessage(message);
    if (!asked) return;
    const { repo, job } = asked;
    if (asked.type === "showComments") {
      tab.watching = { repo, job };
      tab.panel.webview.postMessage(comments.pageMessage(repo, job, store.list(repo, job)));
      return;
    }
    await removeComments(repo, job, asked.type === "deleteComment" ? [asked.id] : asked.ids);
  }

  context.subscriptions.push(
    vscode.commands.registerCommand("softwareFactory.comments.create", addComment),
    vscode.commands.registerCommand("softwareFactory.comments.reply", addComment),
    vscode.commands.registerCommand("softwareFactory.comments.edit", editComment),
    vscode.commands.registerCommand("softwareFactory.comments.save", saveComment),
    vscode.commands.registerCommand("softwareFactory.comments.cancel", cancelEdit),
    vscode.commands.registerCommand("softwareFactory.comments.delete", deleteComment),
  );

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
    // new comments only while the job takes feedback; when its stage can't be read, none
    const about = await server.getJson(jobUrl(repo, job));
    const stage = about.ok && about.data && typeof about.data.stage === "string" ? about.data.stage : null;
    stages.set(jobKey(repo, job), stage);
    reviews.register(repo, base, head, files);
    const entries = review.diffEntries(repo, base, head, files, job);
    showThreads(repo, job, entries);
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

  function onMessage(message, tab) {
    if (!message || typeof message !== "object") return;
    if (["showComments", "deleteComment", "commentsSent"].includes(message.type)) {
      pageComments(message, tab).catch((err) => {
        vscode.window.showWarningMessage(`Couldn't update the job's comments: ${err && err.message}`);
      });
      return;
    }
    if (message.type === "open") {
      const url = view.safeExternal(message.url);
      if (url) vscode.env.openExternal(vscode.Uri.parse(url, true));
      return;
    }
    if (message.type === "openJob") {
      openJob(message);
      return;
    }
    if (message.type === "zoomKey") {  // a zoom key pressed inside the framed page, which VS Code doesn't see
      if (message.action === "in") zoomIn();
      else if (message.action === "out") zoomOut();
      else if (message.action === "reset") zoomReset();
      return;
    }
    // Settings' Update extension: only while there is a build to install; that build isn't offered again
    if (message.type === "updateExtension") {
      const state = extensionState();
      if (!state || !["available", "failed"].includes(state.state)) {
        // the page shows "updating" since the click: it hears the real state again, unless that is "updating" too
        // (with none, the next one is sent whatever it is)
        if (state && state.state !== "updating") tellExtensionState(true);
        return;
      }
      offered = found.extension;
      runExtensionUpdate("settings");
      return;
    }
    if (message.type === "reloadWindow") {
      vscode.commands.executeCommand("workbench.action.reloadWindow");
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

  // Makes `p` one of the window's tabs and renders it (as soon as there is an answer from the server); `onClose`
  // runs when it is closed while still that tab.
  function adopt(p, tab, onClose) {
    p.webview.options = { enableScripts: true, localResourceRoots: [] };
    p.iconPath = tabIcon;
    context.subscriptions.push(
      p.webview.onDidReceiveMessage((message) => onMessage(message, tab)),
      p.onDidDispose(onClose),
    );
    if (found) render(tab, true);
    else poll();
  }

  // Makes `p` the window's one board.
  function adoptBoard(p) {
    const tab = { panel: p, shown: null, target: null, watching: null };
    board = tab;
    adopt(p, tab, () => {
      if (board === tab) board = null;
    });
  }

  // Makes `p` the window's one job tab, showing `target`, and tells the board.
  function adoptJob(p, target) {
    const tab = { panel: p, shown: null, target, watching: null };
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

  // The page's openJob: shows that job in the job tab, opening it as a new tab in the board's editor group (the active
  // group without a board) or reusing it wherever it is.
  function openJob(message) {
    const target = repos.jobTarget(message, listedNames());
    if (!target) return;
    if (!jobTab) {
      adoptJob(vscode.window.createWebviewPanel(JOB_VIEW_TYPE, target.label, (board && board.panel.viewColumn) || vscode.ViewColumn.Active, {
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

  // The activity bar's view has no items, so it shows its welcome buttons; showing it opens the board.
  const treeView = vscode.window.createTreeView(TREE_VIEW, {
    treeDataProvider: { getChildren: () => [], getTreeItem: (item) => item },
  });

  context.subscriptions.push(
    vscode.commands.registerCommand("softwareFactory.openBoard", openBoard),
    vscode.commands.registerCommand("softwareFactory.openInBrowser", openInBrowser),
    vscode.commands.registerCommand("softwareFactory.zoomIn", zoomIn),
    vscode.commands.registerCommand("softwareFactory.zoomOut", zoomOut),
    vscode.commands.registerCommand("softwareFactory.zoomReset", zoomReset),
    vscode.commands.registerCommand("softwareFactory.startServer", () => {
      openBoard();
      start();
    }),
    treeView,
    treeView.onDidChangeVisibility((e) => {
      if (e.visible) openBoard();
    }),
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
