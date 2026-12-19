"""The VS Code extension in vscode/: its modules run under node, with a stand-in `vscode` module for extension.js."""

from __future__ import annotations

import contextlib
import html
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXT = ROOT / "vscode"
APP_JS = ROOT / "src" / "software_factory" / "static" / "app.js"
FACTORY = Path(sys.executable).parent / "factory"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node isn't installed")


def run_node(script: str, env: dict | None = None, cwd: Path | None = None, timeout: float = 90):
    """Run a node script and return the JSON it prints last."""
    proc = subprocess.run([shutil.which("node"), "-e", script], capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **(env or {})}, cwd=cwd or EXT)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def lib(name: str) -> str:
    return f"require({json.dumps(str(EXT / 'lib' / name))})"


def node_value(expr: str, env: dict | None = None, setup: str = ""):
    """The JSON of an (awaited) expression over the lib modules: server, cli, repos, view, review, update and zoom."""
    script = (f"const server = {lib('server.js')}, cli = {lib('cli.js')}, repos = {lib('repos.js')}, "
              f"view = {lib('view.js')}, review = {lib('review.js')}, update = {lib('update.js')}, "
              f"zoom = {lib('zoom.js')};\n{setup}\n"
              f"(async () => console.log(JSON.stringify(await ({expr}))))()"
              ".catch((e) => { console.error(e && e.stack || e); process.exit(1); });")
    return run_node(script, env)


# The vscode API, as far as extension.js uses it, recording what was asked of it in `rec`. CONFIG gives the
# settings, workspace folders and the file showOpenDialog picks.
STAND_IN = r"""
const Module = require("module");
const rec = { commands: {}, serializers: {}, panels: [], statusItems: [], opened: [], terminals: [], info: [],
              dialogs: 0, updates: [], documents: [], executed: [], providers: [], warnings: [], controllers: [],
              threads: [], infoItems: [], treeViews: [], contexts: [], statusMessages: [] };
const settings = Object.assign({}, CONFIG.settings || {});
function event() {
  const listeners = [];
  const on = (listener) => { listeners.push(listener); return { dispose() {} }; };
  on.fire = (value) => listeners.forEach((l) => l(value));
  return on;
}
const configChanged = event();
const Uri = {
  file: (p) => ({ scheme: "file", fsPath: p, toString: () => "file://" + p }),
  joinPath: (base, ...parts) => Uri.file(require("path").join(base.fsPath, ...parts)),
  parse: (s) => ({ value: s, toString: () => s }),
  from: ({ scheme, path, query }) => ({ scheme, path, query, toString: () => scheme + ":" + path + "?" + query }),
};
function createWebviewPanel(viewType, title, column, options) {
  const onMessage = event(), onDispose = event();
  let current = column;
  const panel = {
    viewType, title, column, options, iconPath: undefined, reveals: 0, revealedTo: [], htmls: [], posted: [], disposed: false,
    get viewColumn() { return current; },
    moveTo(to) { current = to; },  // the user dragging the tab elsewhere, or VS Code not knowing its column (undefined)
    webview: {
      options: {}, current: "",
      get html() { return this.current; },
      set html(value) { this.current = value; panel.htmls.push(value); },
      onDidReceiveMessage: onMessage,
      postMessage: async (message) => { panel.posted.push(message); return true; },
    },
    reveal(to) { panel.reveals++; panel.revealedTo.push(to === undefined ? null : to); },
    onDidDispose: onDispose,
    dispose() { panel.disposed = true; onDispose.fire(); },
    send: (message) => onMessage.fire(message),
  };
  rec.panels.push(panel);
  return panel;
}
class Range {
  constructor(startLine, startCharacter, endLine, endCharacter) {
    this.start = { line: startLine, character: startCharacter };
    this.end = { line: endLine, character: endCharacter };
  }
}
// A comment controller that records its threads; a thread's comments are whatever was last assigned to it.
function createCommentController(id, label) {
  const controller = {
    id, label, commentingRangeProvider: null, disposed: false,
    createCommentThread(uri, range, comments) {
      const thread = { uri, range, comments, canReply: true, collapsibleState: 0, disposed: false,
                       dispose() { thread.disposed = true; } };
      rec.threads.push(thread);
      return thread;
    },
    dispose() { controller.disposed = true; },
  };
  rec.controllers.push(controller);
  return controller;
}
// context.globalState, starting from CONFIG.memento: hand its data to a second activation to play a reload.
const globalState = {
  data: JSON.parse(JSON.stringify(CONFIG.memento || {})),
  get(key, fallback) { return Object.hasOwn(this.data, key) ? JSON.parse(JSON.stringify(this.data[key])) : fallback; },
  async update(key, value) { this.data[key] = JSON.parse(JSON.stringify(value)); },
  keys() { return Object.keys(this.data); },
};
const vscode = {
  StatusBarAlignment: { Left: 1, Right: 2 },
  Range,
  CommentMode: { Editing: 0, Preview: 1 },
  CommentThreadCollapsibleState: { Collapsed: 0, Expanded: 1 },
  comments: { createCommentController },
  ViewColumn: { Active: -1, Beside: -2, One: 1 },
  ConfigurationTarget: { Global: 1, Workspace: 2, WorkspaceFolder: 3 },
  Uri,
  commands: {
    registerCommand(id, fn) { rec.commands[id] = fn; return { dispose() {} }; },
    executeCommand(id, ...args) {
      if (id === "setContext") { rec.contexts.push([id, ...args]); return Promise.resolve(); }
      if (!rec.commands[id]) { rec.executed.push([id, ...args]); return Promise.resolve(); }
      return rec.commands[id](...args);
    },
    async getCommands() {
      return [...Object.keys(rec.commands), "vscode.diff", ...(CONFIG.noChanges ? [] : ["vscode.changes"])];
    },
  },
  window: {
    createStatusBarItem(alignment) {
      const item = { alignment, text: "", tooltip: "", command: null, shown: false,
                     show() { item.shown = true; }, hide() { item.shown = false; }, dispose() {} };
      rec.statusItems.push(item);
      return item;
    },
    createWebviewPanel,
    createTreeView(id, options) {
      const view = { id, options, visible: false, onDidChangeVisibility: event(), dispose() {} };
      rec.treeViews.push(view);
      return view;
    },
    registerWebviewPanelSerializer(viewType, serializer) { rec.serializers[viewType] = serializer; return { dispose() {} }; },
    createTerminal(options) { const t = { options, shown: false, show() { t.shown = true; } }; rec.terminals.push(t); return t; },
    async showOpenDialog() { rec.dialogs++; return CONFIG.pick ? [Uri.file(CONFIG.pick)] : undefined; },
    // resolves to the first of its buttons that CONFIG.chooseInfo (a list of labels) presses, else undefined; after
    // CONFIG.infoDelay ms when that is given
    showInformationMessage(message, ...items) {
      rec.info.push(message);
      rec.infoItems.push({ message, items });
      const choice = items.find((item) => (CONFIG.chooseInfo || []).includes(item));
      return CONFIG.infoDelay ? new Promise((resolve) => setTimeout(() => resolve(choice), CONFIG.infoDelay))
        : Promise.resolve(choice);
    },
    showWarningMessage(message, ...items) { rec.warnings.push({ message, items }); return Promise.resolve(CONFIG.choose); },
    setStatusBarMessage(text, ms) { rec.statusMessages.push([text, ms]); return { dispose() {} }; },
    async showTextDocument(doc) { rec.documents.push(doc.uri.fsPath); },
  },
  workspace: {
    workspaceFolders: (CONFIG.folders || []).map((p) => ({ uri: Uri.file(p) })),
    getConfiguration(section) {
      return {
        get: (key) => settings[section + "." + key],
        update: async (key, value, target) => {
          settings[section + "." + key] = value;
          rec.updates.push([section + "." + key, value, target]);
          configChanged.fire({ affectsConfiguration: (k) => k === section + "." + key });
        },
      };
    },
    onDidChangeConfiguration: configChanged,
    async openTextDocument(uri) { return { uri }; },
    registerTextDocumentContentProvider(scheme, provider) { rec.providers.push({ scheme, provider }); return { dispose() {} }; },
  },
  env: { openExternal: async (uri) => { rec.opened.push(uri.toString()); return true; } },
};
const resolveFilename = Module._resolveFilename;
Module._resolveFilename = function (request, ...rest) {
  return request === "vscode" ? "vscode" : resolveFilename.call(this, request, ...rest);
};
require.cache["vscode"] = { id: "vscode", filename: "vscode", loaded: true, exports: vscode };
const ext = require(EXTENSION);
const reviewLib = require(require("path").join(require("path").dirname(EXTENSION), "lib", "review.js"));
const context = { subscriptions: [], globalState, extensionUri: Uri.file(require("path").dirname(EXTENSION)) };
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
// Waits for check() by steps of 20 ms, up to `ms` of them in all: counted rather than read from the clock, so a pause of
// the whole machine (which moves the clock on but runs no timers) doesn't use up the wait.
async function until(check, ms = 15000) {
  for (let waited = 0; !check(); waited += 20) {
    if (waited > ms) throw new Error("timed out waiting for " + check);
    await sleep(20);
  }
}
const panel = () => rec.panels[rec.panels.length - 1];
// What a panel was sent of one type, and of the jobTab type.
const postedOf = (p, type) => p.posted.filter((m) => m.type === type);
const jobTabs = (p) => postedOf(p, "jobTab");
// A panel's tab icon, as the fsPaths of its light and dark files.
const icon = (p) => p.iconPath ? { light: p.iconPath.light.fsPath, dark: p.iconPath.dark.fsPath } : null;
const status = () => rec.statusItems[0];
const treeView = () => rec.treeViews[0];
const provider = () => rec.providers[0].provider;
// The provider's text for a URI, or { refused: <its error's message> }.
const content = (uri) => provider().provideTextDocumentContent(uri).then((text) => text, (e) => ({ refused: e.message }));
function done(value) {
  ext.deactivate();
  for (const d of context.subscriptions) d.dispose();
  console.log(JSON.stringify(value));
  process.exit(0);
}
"""


def in_vscode(body: str, config: dict | None = None, env: dict | None = None, ext: Path = EXT):
    """Activate the extension (in `ext`, vscode/ by default) with the stand-in, run `body` (which ends with
    done(value)) and return the value."""
    script = (f"const CONFIG = {json.dumps(config or {})};\nconst EXTENSION = {json.dumps(str(ext / 'extension.js'))};\n"
              f"{STAND_IN}\n(async () => {{\next.activate(context);\n{body}\n}})()"
              ".catch((e) => { console.error(e && e.stack || e); process.exit(1); });")
    return run_node(script, env)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def http_server(status: int, body: str, content_type: str = "application/json"):
    """A small HTTP server that answers every GET with `status` and `body`; yields its base URL."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/"
    finally:
        srv.shutdown()
        srv.server_close()


@contextlib.contextmanager
def routed_server(routes: dict):
    """A small HTTP server that answers GET <path> with routes[path]'s (status, JSON body), or with what calling it
    returns, and 404 for any other path; yields its base URL and the list of paths it was asked for."""
    requested: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requested.append(self.path)
            route = routes.get(self.path, (404, '{"detail": "Not Found"}'))
            status, body = route() if callable(route) else route
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/", requested
    finally:
        srv.shutdown()
        srv.server_close()


FACTORY_PING = json.dumps({"app": "software-factory", "version": "0"})


def write_lock(home: Path, url: str) -> None:
    (home / "server.lock").write_text(json.dumps({"pid": 1, "host": "127.0.0.1", "port": 1, "url": url}))


def executable(path: Path, text: str, mode: int = 0o755) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


# ---- package.json and activation ------------------------------------------------------------------------------


def test_package_json_and_activation():
    pkg = json.loads((EXT / "package.json").read_text())
    assert "dependencies" not in pkg and "devDependencies" not in pkg
    assert pkg["license"] == "MIT" and pkg["main"] == "./extension.js" and pkg["engines"] == {"vscode": "^1.74.0"}
    assert pkg["activationEvents"] == ["onStartupFinished", "onWebviewPanel:softwareFactory.board",
                                       "onWebviewPanel:softwareFactory.job"]
    contributes = pkg["contributes"]
    setting = contributes["configuration"]["properties"]["softwareFactory.path"]
    assert setting["type"] == "string" and setting["default"] == "" and setting["scope"] == "machine"
    zoom = contributes["configuration"]["properties"]["softwareFactory.zoom"]
    assert (zoom["type"], zoom["default"], zoom["minimum"], zoom["maximum"]) == ("number", 100, 50, 200)
    assert "independent of the window's zoom" in zoom["description"] and "on top of" not in zoom["description"]
    assert ("A few window zooms can't be told from a display change" in zoom["description"]
            and "display changes can't be told from a zoom" not in zoom["description"])
    assert (EXT / "LICENSE").read_text() == (ROOT / "LICENSE").read_text()

    # the zoom commands, in the palette, and their keys only while a Factory tab is the focused editor
    zoom_titles = {"softwareFactory.zoomIn": "Zoom In", "softwareFactory.zoomOut": "Zoom Out",
                   "softwareFactory.zoomReset": "Reset Zoom"}
    assert {c["command"]: c["title"] for c in contributes["commands"] if c["command"] in zoom_titles} == zoom_titles
    assert all(c["category"] == "Factory" for c in contributes["commands"])
    assert not zoom_titles.keys() & {m["command"] for m in contributes["menus"]["commandPalette"]}
    when = ("activeWebviewPanelId =~ /^softwareFactory\\.(board|job)$/ && !terminalFocus && !sideBarFocus"
            " && !panelFocus && !auxiliaryBarFocus")
    keys = [("zoomIn", "="), ("zoomIn", "shift+="), ("zoomIn", "numpad_add"), ("zoomOut", "-"),
            ("zoomOut", "numpad_subtract"), ("zoomReset", "0"), ("zoomReset", "numpad0")]
    assert contributes["keybindings"] == [
        {"command": f"softwareFactory.{c}", "key": f"ctrl+{k}", "mac": f"cmd+{k}", "when": when} for c, k in keys]
    assert {b["command"] for b in contributes["keybindings"]} == set(zoom_titles)

    commands = {c["command"] for c in contributes["commands"]}
    commands |= {m["command"] for menu in contributes["menus"].values() for m in menu}
    comment_commands = {f"softwareFactory.comments.{c}" for c in ("create", "reply", "edit", "save", "cancel", "delete")}
    assert commands == {"softwareFactory.openBoard", "softwareFactory.openInBrowser",
                        "softwareFactory.startServer"} | comment_commands | set(zoom_titles)
    menus = contributes["menus"]
    assert {m["command"] for m in menus["comments/commentThread/context"]} == {
        "softwareFactory.comments.create", "softwareFactory.comments.reply"}
    assert {m["command"] for m in menus["comments/comment/title"]} == {
        "softwareFactory.comments.edit", "softwareFactory.comments.delete"}
    assert {m["command"] for m in menus["comments/comment/context"]} == {
        "softwareFactory.comments.save", "softwareFactory.comments.cancel"}
    for key in ("comments/commentThread/context", "comments/comment/title", "comments/comment/context"):
        assert all("commentController == softwareFactory.comments" in m["when"] for m in menus[key])
    assert all("comment == unsent" in m["when"] for m in menus["comments/comment/title"] + menus["comments/comment/context"])
    assert {m["command"] for m in menus["commandPalette"] if m["when"] == "false"} == comment_commands

    assert contributes["viewsContainers"] == {"activitybar": [
        {"id": "softwareFactory", "title": "Software Factory", "icon": "media/factory.svg"}]}
    assert (EXT / "media" / "factory.svg").is_file()
    assert contributes["views"] == {"softwareFactory": [{"id": "softwareFactory.factory", "name": "Factory"}]}
    welcome = {w["when"]: w["contents"] for w in contributes["viewsWelcome"]}
    assert len(contributes["viewsWelcome"]) == 2
    assert all(w["view"] == "softwareFactory.factory" for w in contributes["viewsWelcome"])
    assert set(welcome) == {"softwareFactory.serverRunning", "!softwareFactory.serverRunning"}
    for text in welcome.values():
        assert "(command:softwareFactory.openBoard)" in text and "(command:softwareFactory.openInBrowser)" in text
    assert "command:softwareFactory.startServer" in welcome["!softwareFactory.serverRunning"]
    assert "command:softwareFactory.startServer" not in welcome["softwareFactory.serverRunning"]

    out = in_vscode("done({ commands: Object.keys(rec.commands), serializers: Object.keys(rec.serializers),"
                    " controllers: rec.controllers.map((c) => [c.id, c.label]),"
                    " trees: rec.treeViews.map((t) => [t.id, t.options.treeDataProvider.getChildren()]) });")
    assert set(out["commands"]) >= commands
    assert out["trees"] == [["softwareFactory.factory", []]]
    assert out["serializers"] == ["softwareFactory.board", "softwareFactory.job"]
    assert out["controllers"] == [["softwareFactory.comments", "Factory"]]


def test_theme_ids_cover_the_pages_theme_map():
    block = re.search(r"const THEME_MAP = (\{.*?\n\});", APP_JS.read_text(), re.S).group(1)
    ids = run_node(f"console.log(JSON.stringify(Object.values({block}).flat()))")
    assert ids and set(ids) <= set(node_value("view.THEME_COLOR_IDS"))


# ---- finding the server ---------------------------------------------------------------------------------------


def test_find_server(machine_home):
    find = "server.findServer(process.env.FACTORY_HOME)"
    assert node_value(find) == {"running": False}  # no server.lock
    for garbage in ("", "not json", "[]", '{"url": 3}', '{"url": "ftp://localhost/"}', '{"url": "nonsense"}'):
        (machine_home / "server.lock").write_text(garbage)
        assert node_value(find) == {"running": False}, garbage
    write_lock(machine_home, f"http://127.0.0.1:{free_port()}/")  # nothing listens there
    assert node_value(find) == {"running": False}
    for status, body, kind in ((200, json.dumps({"app": "something-else"}), "application/json"),
                               (200, "<html>hello</html>", "text/html"), (200, "[]", "application/json"),
                               (404, FACTORY_PING, "application/json")):
        with http_server(status, body, kind) as url:
            write_lock(machine_home, url)
            assert node_value(find) == {"running": False}, body
    with http_server(200, FACTORY_PING) as url:
        write_lock(machine_home, url)
        assert node_value(find) == {"running": True, "url": url, "origin": url.rstrip("/"), "extension": None}
    for given, extension in (("0123456789abcdef", "0123456789abcdef"), ("0123456789ABCDEF", None), ("abc", None),
                             (12, None), (None, None)):
        ping = json.dumps({"app": "software-factory", "version": "0", "vscode_extension": given})
        with http_server(200, ping) as url:
            write_lock(machine_home, url)
            assert node_value(find)["extension"] == extension, given
            assert node_value(f"server.ping({json.dumps(url)}, 2000)") is True


def test_ping_times_out():
    with socket.socket() as s:  # accepts connections but never answers
        s.bind(("127.0.0.1", 0))
        s.listen()
        started = time.monotonic()
        assert node_value(f"server.ping('http://127.0.0.1:{s.getsockname()[1]}/', 300)") is False
        assert time.monotonic() - started < 10


def test_factory_home():
    assert node_value("server.factoryHome({FACTORY_HOME: '/x'}, '/home/a')") == "/x"
    assert node_value("[server.factoryHome({FACTORY_HOME: ''}, '/home/a'), server.factoryHome({}, '/home/a')]") == [
        "/home/a/.software-factory"] * 2


# ---- the factory command --------------------------------------------------------------------------------------


def test_find_factory(tmp_path):
    home = tmp_path / "home"
    chosen = executable(tmp_path / "chosen" / "factory", "#!/bin/sh\n")
    on_path = executable(tmp_path / "bin2" / "factory", "#!/bin/sh\n")
    local = executable(home / ".local" / "bin" / "factory", "#!/bin/sh\n")
    executable(tmp_path / "bin1" / "factory", "#!/bin/sh\n", mode=0o644)  # not executable: skipped
    (tmp_path / "bin0" / "factory").mkdir(parents=True)  # a directory: skipped
    path = os.pathsep.join(str(tmp_path / d) for d in ("bin0", "bin1", "bin2"))

    def find(setting: str, path_var: str):
        return node_value(f"cli.findFactory({json.dumps(setting)}, {{PATH: {json.dumps(path_var)}}}, "
                          f"{json.dumps(str(home))})")

    assert find(str(chosen), path) == {"path": str(chosen)}
    assert find("", path) == {"path": str(on_path)}
    assert find(str(tmp_path / "missing"), path) == {"path": str(on_path)}
    assert find("", str(tmp_path / "bin1")) == {"path": str(local)}
    assert node_value(f"cli.findFactory('~/.local/bin/factory', {{PATH: ''}}, {json.dumps(str(home))})") == {
        "path": str(local)}
    local.unlink()
    on_path.unlink()
    assert find(str(tmp_path / "missing"), path) == {"looked": [
        str(tmp_path / "missing"), *path.split(os.pathsep), str(home / ".local" / "bin")]}


# ---- starting the server --------------------------------------------------------------------------------------


def start(factory: Path | str):
    return node_value(f"cli.startServer({json.dumps(str(factory))}, {{env: cli.cleanEnv(process.env), cwd: '/'}})")


def test_start_server_results(tmp_path):
    ok = executable(tmp_path / "ok", "#!/bin/sh\necho started\nexit 0\n")
    assert start(ok) == {"ok": True, "output": "started\n"}
    fail = executable(tmp_path / "fail", "#!/bin/sh\necho out\necho boom >&2\nexit 1\n")
    result = start(fail)
    assert result["ok"] is False and result["output"] == "out\nboom\n"
    for missing in (tmp_path / "missing", executable(tmp_path / "plain", "", mode=0o644)):
        result = start(missing)
        assert result["ok"] is False and result["output"], missing  # the spawn error's message


RECORDER = """#!/bin/sh
env > {record}.env
pwd > {record}.cwd
echo "$@" > {record}.args
echo '<b>{say}</b>'
exit {code}
"""


@pytest.mark.parametrize("code", [0, 1])
def test_start_button_spawns_with_a_clean_environment_from_the_root(tmp_path, code):
    record = tmp_path / "record"
    factory = executable(tmp_path / "factory", RECORDER.format(record=record, say="boom", code=code))
    out = in_vscode("""
        rec.commands["softwareFactory.openBoard"]();
        await until(() => panel().webview.html.includes("isn't running"));
        panel().send({ command: "start" });
        panel().send({ command: "start" });  // a second press while it runs does nothing
        await until(() => !panel().webview.html.includes("Starting") && panel().htmls.some((h) => h.includes("Starting")));
        done({ htmls: panel().htmls });
    """, config={"settings": {"softwareFactory.path": str(factory)}},
        env={"ELECTRON_RUN_AS_NODE": "1", "VSCODE_PID": "123", "VSCODE_IPC_HOOK": "x", "KEEP_ME": "yes"})
    env = dict(line.split("=", 1) for line in Path(f"{record}.env").read_text().splitlines() if "=" in line)
    assert not [k for k in env if k.startswith(("ELECTRON_", "VSCODE_"))]
    assert env["KEEP_ME"] == "yes"
    assert Path(f"{record}.cwd").read_text().strip() == "/"
    assert Path(f"{record}.args").read_text().strip() == "serve --background"
    starting = [h for h in out["htmls"] if "Starting the factory server…" in h]
    assert len(starting) == 1 and "Show log" in starting[0]
    last = out["htmls"][-1]
    if code == 0:
        assert "The factory server isn't running" in last  # no server answers here: back to the start screen
    else:
        assert "The factory server didn't start" in last and "Try again" in last and "Show log" in last
        assert "&lt;b&gt;boom&lt;/b&gt;" in last and "<b>boom" not in last


# What `factory serve` prints when no menu bar icon started (menubar.unavailable, menubar._await, cli._start_menubar).
NO_PYOBJC = ("No menu bar icon: PyObjC is missing, so this install is broken; reinstall the factory with: "
             "uv tool install --reinstall git+https://github.com/stefanwebb/software-factory (in a checkout: uv sync)")
MACOS_ONLY = "No menu bar icon: it's for macOS only."
AWAIT_LINE = "factory: the menu bar icon didn't start (it exited with status 3); the end of /h/menubar.log:"
START_WARNING = ("factory: warning: the server is running, but the menu bar icon didn't start; "
                 "run `factory serve` again to retry")
AWAIT_BLOCK = (f"{AWAIT_LINE}\n  Traceback: the menu bar icon didn't start here\n  boom\n{START_WARNING}\n")
STARTED = ("The factory server is running in the background:\n  http://127.0.0.1:8765\n  log: /h/server.log\n"
           "Stop it with `factory stop`.\n")


@pytest.mark.parametrize("output, platform, expected", [
    (f"{STARTED}{NO_PYOBJC}\n", "darwin", NO_PYOBJC),
    (f"{STARTED}{NO_PYOBJC}\r\n", "darwin", NO_PYOBJC),
    (STARTED + AWAIT_BLOCK, "darwin", "The menu bar icon didn't start (it exited with status 3)"),
    (f"{STARTED}{AWAIT_LINE}\n", "darwin", "The menu bar icon didn't start (it exited with status 3)"),
    (f"{STARTED}{START_WARNING}\n", "darwin",
     "The server is running, but the menu bar icon didn't start; run `factory serve` again to retry"),
    (f"{STARTED}{MACOS_ONLY}\n", "darwin", None),
    (f"{STARTED}{NO_PYOBJC}\n", "linux", None),
    (STARTED + AWAIT_BLOCK, "linux", None),
    (f"{STARTED}{START_WARNING}\n", "linux", None),
    (f"{STARTED}{MACOS_ONLY}\n", "linux", None),
    (STARTED, "darwin", None),
    ("", "darwin", None),
    (f"{STARTED}  factory: the menu bar icon didn't start (from the log)\n", "darwin", None),
])
def test_icon_warning(output, platform, expected):
    assert node_value(f"cli.iconWarning({json.dumps(output)}, {json.dumps(platform)})") == expected


@pytest.mark.parametrize("say, platform, code, expected", [
    (f"echo '{NO_PYOBJC}'", "darwin", 0, [{"message": NO_PYOBJC, "items": []}]),
    (f"echo '{NO_PYOBJC}'", "linux", 0, []),
    (f"echo \"{MACOS_ONLY}\"", "darwin", 0, []),
    (f"echo '{NO_PYOBJC}' >&2", "darwin", 1, []),
])
def test_start_warns_when_no_menu_bar_icon_started(tmp_path, say, platform, code, expected):
    factory = executable(tmp_path / "factory", f"#!/bin/sh\n{say}\nexit {code}\n")
    out = in_vscode(f"""
        Object.defineProperty(process, "platform", {{ value: {json.dumps(platform)} }});
        rec.commands["softwareFactory.openBoard"]();
        await until(() => panel().webview.html.includes("isn't running"));
        panel().send({{ command: "start" }});
        await until(() => !panel().webview.html.includes("Starting") && panel().htmls.some((h) => h.includes("Starting")));
        done({{ warnings: rec.warnings, html: panel().webview.html }});
    """, config={"settings": {"softwareFactory.path": str(factory)}})
    assert out["warnings"] == expected
    if code:
        assert "The factory server didn't start" in out["html"]


def test_missing_factory_shows_where_it_looked_and_a_chosen_one_is_saved(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    picked = executable(tmp_path / "picked" / "factory", "#!/bin/sh\n")
    out = in_vscode("""
        rec.commands["softwareFactory.openBoard"]();
        await until(() => panel().webview.html.includes("Couldn't find"));
        const notFound = panel().webview.html;
        panel().send({ command: "start" });
        panel().send({ command: "terminal" });
        panel().send({ command: "install" });
        panel().send({ command: "choosePath" });
        await until(() => panel().webview.html.includes("isn't running"));
        done({ notFound, terminals: rec.terminals.length, opened: rec.opened, updates: rec.updates });
    """, config={"settings": {"softwareFactory.path": "/nowhere/<factory>"}, "pick": str(picked)},
        env={"PATH": str(tmp_path / "empty"), "HOME": str(home)})
    assert "<code>factory</code> command" in out["notFound"]
    assert "/nowhere/&lt;factory&gt;" in out["notFound"] and str(tmp_path / "empty") in out["notFound"]
    assert str(home / ".local" / "bin") in out["notFound"]
    assert "Choose the factory command…" in out["notFound"] and "Install instructions" in out["notFound"]
    assert out["terminals"] == 0
    assert out["opened"] == ["https://github.com/stefanwebb/software-factory#install-into-a-project"]
    assert out["updates"] == [["softwareFactory.path", str(picked), 1]]  # ConfigurationTarget.Global


def test_start_in_a_terminal(tmp_path):
    factory = executable(tmp_path / "factory", "#!/bin/sh\n")
    out = in_vscode("""
        rec.commands["softwareFactory.openBoard"]();
        await until(() => panel().webview.html.includes("isn't running"));
        panel().send({ command: "terminal" });
        done(rec.terminals);
    """, config={"settings": {"softwareFactory.path": str(factory)}}, env={"VSCODE_PID": "1", "KEEP_ME": "yes"})
    [terminal] = out
    options = terminal["options"]
    assert terminal["shown"] and options["name"] == "Factory server" and options["shellPath"] == str(factory)
    assert options["shellArgs"] == ["serve", "--foreground"] and options["cwd"] == "/" and options["strictEnv"] is True
    assert options["env"]["KEEP_ME"] == "yes" and not [k for k in options["env"] if k.startswith(("VSCODE_", "ELECTRON_"))]


def test_show_log(machine_home):
    body = """
        rec.commands["softwareFactory.openBoard"]();
        await until(() => panel().webview.html.includes("isn't running"));
        panel().send({ command: "showLog" });
        await sleep(100);
        done({ info: rec.info, documents: rec.documents });
    """
    log = machine_home / "server.log"
    assert in_vscode(body) == {"info": [f"There's no server log yet at {log}"], "documents": []}
    log.write_text("hello\n")
    assert in_vscode(body) == {"info": [], "documents": [str(log)]}


# ---- the real CLI ---------------------------------------------------------------------------------------------


@pytest.fixture
def real_server(machine_home, tmp_path):
    """A free port in the machine's config.toml; afterwards the server server.lock names is stopped."""
    if not FACTORY.exists():
        pytest.skip(f"{FACTORY} isn't installed")
    port = free_port()
    (machine_home / "config.toml").write_text(f"[server]\nport = {port}\n")
    try:
        yield port
    finally:
        with contextlib.suppress(Exception):
            subprocess.run([str(FACTORY), "stop"], capture_output=True, timeout=30, cwd=tmp_path)
        with contextlib.suppress(Exception):
            pid = json.loads((machine_home / "server.lock").read_text())["pid"]
            if isinstance(pid, int) and pid > 1:
                os.killpg(pid, signal.SIGKILL)


def answers(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=5) as r:
            return json.load(r).get("app") == "software-factory"
    except OSError:
        return False


def test_two_starts_at_once_give_one_server(real_server, machine_home, tmp_path):
    out = node_value(f"Promise.all([1, 2].map(() => cli.startServer({json.dumps(str(FACTORY))}, "
                     "{env: cli.cleanEnv(process.env), cwd: '/'})))")
    assert [r["ok"] for r in out] == [True, True], out
    assert answers(real_server)
    assert (machine_home / "server.log").read_text().count("Started server process") == 1
    assert node_value("server.findServer(process.env.FACTORY_HOME)")["running"] is True


def test_server_outlives_the_process_that_started_it(real_server, tmp_path):
    out = node_value(f"cli.startServer({json.dumps(str(FACTORY))}, {{env: cli.cleanEnv(process.env), cwd: '/'}})")
    assert out["ok"] is True, out
    # node_value's node process has exited by now
    time.sleep(1)
    assert answers(real_server)


def test_start_server_starts_the_menu_bar_icon(real_server, machine_home, tmp_path):
    out = start(FACTORY)  # spawned as the extension spawns it; run_node's timeout fails the test if it hangs
    assert out["ok"] is True, out
    lines = (tmp_path / "menubar.jsonl").read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0]), lines
    assert node_value(f"cli.iconWarning({json.dumps(out['output'])}, 'darwin')") is None


# ---- choosing the repository ----------------------------------------------------------------------------------


def test_choose_repo(tmp_path, machine_home):
    outer, inner, other = tmp_path / "outer", tmp_path / "outer" / "inner", tmp_path / "other"
    for d in (inner / "src", other, tmp_path / "outerx"):
        d.mkdir(parents=True)
    (tmp_path / "link").symlink_to(inner)
    listed = [{"name": "outer", "path": str(outer)}, {"name": "inner one", "path": str(inner)},
              {"name": "gone", "path": str(tmp_path / "gone")}, {"name": 3, "path": str(other)}, {"name": "x"}]
    (machine_home / "repos.json").write_text(json.dumps({"repos": listed}))

    def choose(*folders):
        return node_value(f"repos.chooseRepo(repos.readRepos(process.env.FACTORY_HOME), {json.dumps(list(map(str, folders)))})")

    assert node_value("repos.readRepos(process.env.FACTORY_HOME)") == listed[:3]
    assert choose(outer) == "outer"  # exact
    assert choose(outer / "inner" / "src") == "inner one"  # subfolder, nested: the longest wins
    assert choose(tmp_path / "link") == "inner one"  # symlink resolves to a listed repo
    assert choose(tmp_path / "outerx") is None  # a sibling sharing the prefix isn't inside
    assert choose(other) is None and choose() is None
    assert choose(tmp_path / "missing", other, outer) == "outer"  # the first folder that matches decides
    assert node_value("repos.boardUrl('http://localhost:8765/', 'inner one', true)") == (
        "http://localhost:8765/?embed=vscode#/r/inner%20one")
    assert node_value("repos.boardUrl('http://localhost:8765/', null, false)") == "http://localhost:8765/"
    for broken in (None, "not json", "[]", '{"repos": 3}'):
        path = machine_home / "repos.json"
        path.unlink(missing_ok=True)
        if broken is not None:
            path.write_text(broken)
        assert choose(outer) is None


# ---- the webview's HTML ---------------------------------------------------------------------------------------


def tab_icon(ext: Path = EXT) -> dict:
    """The light and dark files a tab's iconPath should name, for the extension in `ext`."""
    return {"light": str(ext / "media" / "factory-light.svg"), "dark": str(ext / "media" / "factory-dark.svg")}


def policy(page: str) -> str:
    return html.unescape(re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]*)">', page).group(1))


def test_board_html():
    nonces = []
    for _ in range(2):
        page = node_value("view.boardHtml('http://localhost:8765/?embed=vscode#/r/a%20b', 'http://localhost:8765', "
                          "require('crypto').randomBytes(18).toString('base64'))")
        csp = policy(page)
        nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
        nonces.append(nonce)
        assert csp == (f"default-src 'none'; frame-src http://localhost:8765; script-src 'nonce-{nonce}'; "
                       f"style-src 'nonce-{nonce}'")
        assert "*" not in csp and not re.search(r"(^|\s)https?:(\s|;|$)", csp)
        assert page.count("<iframe") == 1
        assert 'src="http://localhost:8765/?embed=vscode#/r/a%20b"' in page
        assert '"*"' not in page and 'postMessage({ type: "theme"' in page
        # the page's review is relayed as a new object with only its repo, job and path
        assert 'data.type === "review"' in page
        assert 'const review = { type: "review", repo: data.repo, job: data.job };' in page
        assert 'if (typeof data.path === "string") review.path = data.path;' in page
        assert "vscode.postMessage(review)" in page and "vscode.postMessage(data)" not in page
        assert "<script src" not in page and "<link" not in page and "<img" not in page
    assert nonces[0] != nonces[1]


def test_screens_escape_text_and_use_no_frames():
    evil = "<img src=x onerror=alert(1)>"
    pages = node_value(f"[view.notRunningHtml([{{name: {json.dumps(evil)}, path: '/a/\"&'}}], 'n'), "
                       f"view.notRunningHtml([], 'n'), view.failedHtml({json.dumps(evil)}, 'n'), "
                       f"view.notFoundHtml([{json.dumps(evil)}], 'n'), view.startingHtml('n')]")
    for page in pages:
        assert policy(page) == "default-src 'none'; script-src 'nonce-n'; style-src 'nonce-n'"
        assert "<img" not in page and "<iframe" not in page
    listed, empty, failed, not_found, starting = pages
    assert "&lt;img src=x onerror=alert(1)&gt;" in listed and "/a/&quot;&amp;" in listed
    assert "The factory server isn't running" in listed and "Start server" in listed and "Start in a terminal" in listed
    assert "No repositories are on this machine's list yet." in empty
    assert "&lt;img" in failed and "&lt;img" in not_found
    assert "Starting the factory server…" in starting


def test_safe_external():
    urls = ["https://example.com/x", "http://example.com/", "javascript:alert(1)", "file:///etc/passwd",
            "vscode://foo", "", "not a url", 3, None, {"href": "https://example.com"}]
    assert node_value(f"{json.dumps(urls)}.map(view.safeExternal)") == ["https://example.com/x"] + [None] * 9


def test_status_text():
    assert node_value("[view.statusText(true), view.statusText(false)]") == ["Factory", "Factory off"]


# ---- the tab, through the stand-in ----------------------------------------------------------------------------


def test_open_board_follows_the_server(machine_home, tmp_path):
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    (machine_home / "repos.json").write_text(json.dumps({"repos": [{"name": "my repo", "path": str(repo)}]}))
    with http_server(200, FACTORY_PING) as url:
        out = in_vscode(f"""
            const before = {{ text: status().text, tooltip: status().tooltip, command: status().command,
                             shown: status().shown }};
            rec.commands["softwareFactory.openBoard"]();
            rec.commands["softwareFactory.openBoard"]();
            await until(() => panel().webview.html.includes("isn't running"));
            rec.commands["softwareFactory.openInBrowser"]();
            const off = {{ html: panel().webview.html, count: panel().htmls.length }};
            require("fs").writeFileSync(process.env.FACTORY_HOME + "/server.lock", JSON.stringify({{ url: {json.dumps(url)} }}));
            await until(() => panel().webview.html.includes("<iframe"));
            const on = {{ text: status().text, tooltip: status().tooltip }};
            await sleep(3500);  // a poll that finds nothing new leaves the HTML alone
            const unchanged = panel().htmls.length;
            rec.commands["softwareFactory.openInBrowser"]();
            panel().send({{ type: "open", url: "http://example.com/" }});
            panel().send({{ type: "open", url: "javascript:alert(1)" }});
            panel().send({{ type: "open", url: 3 }});
            panel().send({{ type: "open", url: "https://example.com/page" }});
            panel().send({{ command: "nonsense" }});
            panel().send("start");
            const board = panel().webview.html;
            require("fs").writeFileSync(process.env.FACTORY_HOME + "/server.lock", "garbage");
            await until(() => panel().webview.html.includes("isn't running"));
            done({{ before, on, off, board, unchanged, panels: rec.panels.length, title: panel().title,
                    viewType: panel().viewType, options: panel().options, reveals: panel().reveals,
                    webviewOptions: panel().webview.options, icon: icon(panel()), after: status().text, info: rec.info,
                    opened: rec.opened, starts: panel().htmls.filter((h) => h.includes("Starting")).length }});
        """, config={"folders": [str(repo / "sub")]})
    origin = url.rstrip("/")
    assert out["before"] == {"text": "Factory off", "tooltip": "The factory server isn't running",
                             "command": "softwareFactory.openBoard", "shown": True}
    assert out["panels"] == 1 and out["reveals"] == 1
    assert out["title"] == "Factory" and out["viewType"] == "softwareFactory.board"
    assert out["options"] == {"enableScripts": True, "retainContextWhenHidden": True, "localResourceRoots": []}
    assert out["webviewOptions"] == {"enableScripts": True, "localResourceRoots": []}
    assert out["icon"] == tab_icon()
    assert "my repo" in out["off"]["html"]
    assert out["on"] == {"text": "Factory", "tooltip": "Open the factory board"}
    assert f'src="{url}?embed=vscode#/r/my%20repo"' in out["board"] and f"frame-src {origin};" in policy(out["board"])
    assert out["unchanged"] == out["off"]["count"] + 1
    assert out["after"] == "Factory off"
    assert out["info"] == ["The factory server isn't running"]
    assert out["opened"] == [f"{url}#/r/my%20repo", "https://example.com/page"]
    assert out["starts"] == 0


def test_restored_panel_is_adopted(machine_home):
    out = in_vscode("""
        const restored = createWebviewPanel("softwareFactory.board", "Factory", 1, {});
        await rec.serializers["softwareFactory.board"].deserializeWebviewPanel(restored, undefined);
        await until(() => restored.webview.html.includes("isn't running"));
        rec.commands["softwareFactory.openBoard"]();
        done({ panels: rec.panels.length, reveals: restored.reveals, options: restored.webview.options,
               icon: icon(restored) });
    """)
    assert out == {"panels": 1, "reveals": 1, "options": {"enableScripts": True, "localResourceRoots": []},
                   "icon": tab_icon()}


# ---- the activity bar view ------------------------------------------------------------------------------------


def test_activity_bar_view_opens_the_board_once(machine_home):
    out = in_vscode("""
        await sleep(100);
        const atActivation = rec.panels.length;
        treeView().onDidChangeVisibility.fire({ visible: true });
        const first = { panels: rec.panels.length, viewType: panel().viewType, reveals: panel().reveals };
        treeView().onDidChangeVisibility.fire({ visible: false });
        const hidden = { panels: rec.panels.length, reveals: panel().reveals, disposed: panel().disposed };
        treeView().onDidChangeVisibility.fire({ visible: true });
        done({ atActivation, first, hidden, panels: rec.panels.length, reveals: panel().reveals });
    """)
    assert out["atActivation"] == 0
    assert out["first"]["panels"] == 1 and out["first"]["viewType"] == "softwareFactory.board"
    assert out["hidden"] == {"panels": 1, "reveals": out["first"]["reveals"], "disposed": False}
    assert out["panels"] == 1 and out["reveals"] == out["first"]["reveals"] + 1


def test_server_running_context_key(machine_home):
    with http_server(200, FACTORY_PING) as url:
        out = in_vscode(f"""
            const first = rec.contexts[0];
            require("fs").writeFileSync(process.env.FACTORY_HOME + "/server.lock", JSON.stringify({{ url: {json.dumps(url)} }}));
            await until(() => status().text === "Factory");
            const on = rec.contexts[rec.contexts.length - 1];
            require("fs").writeFileSync(process.env.FACTORY_HOME + "/server.lock", "garbage");
            await until(() => status().text === "Factory off");
            done({{ first, on, off: rec.contexts[rec.contexts.length - 1] }});
        """)
    assert out["first"] == ["setContext", "softwareFactory.serverRunning", False]
    assert out["on"] == ["setContext", "softwareFactory.serverRunning", True]
    assert out["off"] == ["setContext", "softwareFactory.serverRunning", False]


def test_start_server_command(tmp_path):
    record = tmp_path / "record"
    factory = executable(tmp_path / "factory", f'#!/bin/sh\necho "$@" >> {record}\nexit 0\n')
    out = in_vscode("""
        rec.commands["softwareFactory.startServer"]();
        rec.commands["softwareFactory.startServer"]();  // a second press while it starts only reveals the board
        await until(() => !panel().webview.html.includes("Starting") && panel().htmls.some((h) => h.includes("Starting")));
        done({ panels: rec.panels.length, viewType: panel().viewType, reveals: panel().reveals,
               starting: panel().htmls.filter((h) => h.includes("Starting the factory server…")).length });
    """, config={"settings": {"softwareFactory.path": str(factory)}})
    assert out == {"panels": 1, "viewType": "softwareFactory.board", "reveals": 1, "starting": 1}
    assert record.read_text() == "serve --background\n"


def vector_svg_paints(path: Path) -> set[str]:
    """The fill and stroke paints (lowercased) of the SVG at `path`, after checking it is plain vector artwork: no
    opacity, images, gradients, data: URIs or links."""
    text = path.read_text()
    root = ET.fromstring(text)
    assert root.tag.rsplit("}", 1)[-1] == "svg"
    paints = set()
    elements = list(root.iter())
    for el in elements:
        for key in ("fill", "stroke"):
            if el.get(key) is not None:
                paints.add(el.get(key).strip().lower())
        for decl in (el.get("style") or "").split(";"):
            name, _, value = decl.partition(":")
            if name.strip() in ("fill", "stroke"):
                paints.add(value.strip().lower())
        assert not [k for k in el.attrib if k.endswith("opacity")]
        assert not [k for k in el.attrib if k.rsplit("}", 1)[-1] == "href"]
    tags = {el.tag.rsplit("}", 1)[-1] for el in elements}
    assert not tags & {"image", "linearGradient", "radialGradient"}
    assert "data:" not in text and "href" not in text
    return paints


def svg_painted_extent(path: Path) -> tuple[float, float, float, float]:
    """(xmin, ymin, xmax, ymax) of what the SVG at `path` paints: each path's points, widened by half its stroke
    width if stroked. Exact because only lines and axis-aligned quarter-circle arcs are allowed; anything else fails."""
    root = ET.fromstring(path.read_text())
    xs: list[float] = []
    ys: list[float] = []
    for el in root.iter():
        assert el.tag.rsplit("}", 1)[-1] in ("svg", "path") and "transform" not in el.attrib
        if el.tag.rsplit("}", 1)[-1] != "path":
            continue
        tokens = re.findall(r"[A-Za-z]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?", el.get("d", ""))
        x = y = sx = sy = 0.0
        points: list[tuple[float, float]] = []
        i = 0
        while i < len(tokens):
            cmd = tokens[i]
            assert cmd in "MLHVZAmlhvza", f"unsupported path command {cmd!r}"
            i += 1
            args = []
            while i < len(tokens) and not tokens[i].isalpha():
                args.append(float(tokens[i]))
                i += 1
            rel = cmd.islower()
            op = cmd.upper()
            size = {"M": 2, "L": 2, "H": 1, "V": 1, "Z": 0, "A": 7}[op]
            if size == 0:
                assert not args
                x, y = sx, sy
                points.append((x, y))
                continue
            assert args and len(args) % size == 0, f"{cmd} with {len(args)} numbers"
            for n in range(0, len(args), size):
                a = args[n:n + size]
                if op in ("M", "L"):
                    x, y = (x + a[0], y + a[1]) if rel else (a[0], a[1])
                    if op == "M" and n == 0:
                        sx, sy = x, y
                elif op == "H":
                    x = x + a[0] if rel else a[0]
                elif op == "V":
                    y = y + a[0] if rel else a[0]
                else:
                    r, ry, rot, large, _sweep, ex, ey = a
                    nx, ny = (x + ex, y + ey) if rel else (ex, ey)
                    assert abs(r - ry) < 1e-9 and abs(rot) < 1e-9 and abs(large) < 1e-9
                    assert abs(abs(nx - x) - r) < 1e-9 and abs(abs(ny - y) - r) < 1e-9, "arc is not a quarter circle"
                    x, y = nx, ny
                points.append((x, y))
        half = 0.0
        if el.get("stroke") not in (None, "none"):
            assert el.get("stroke-width") is not None
            half = float(el.get("stroke-width")) / 2
        xs += [min(p[0] for p in points) - half, max(p[0] for p in points) + half]
        ys += [min(p[1] for p in points) - half, max(p[1] for p in points) + half]
    return min(xs), min(ys), max(xs), max(ys)


def test_activity_bar_icon_svg():
    path = EXT / "media" / "factory.svg"
    assert ET.fromstring(path.read_text()).get("viewBox") == "0 0 24 24"
    assert len(vector_svg_paints(path) - {"none"}) == 1


@pytest.mark.parametrize("name, blue", [("factory-light.svg", "#1e40af"), ("factory-dark.svg", "#93c5fd")])
def test_tab_icon_svgs(name, blue):
    path = EXT / "media" / name
    assert path.is_file()
    assert vector_svg_paints(path) - {"none"} == {blue}

    def same(mark: ET.Element, coloured: ET.Element):  # factory.svg's tree, with its #000 paints in `blue`
        assert coloured.tag == mark.tag and len(coloured) == len(mark)
        expected = {k: blue if k in ("fill", "stroke") and v.strip().lower() == "#000" else v
                    for k, v in mark.attrib.items()}
        assert {k: v.lower() if k in ("fill", "stroke") else v for k, v in coloured.attrib.items()} == expected
        for a, b in zip(mark, coloured):
            same(a, b)

    same(ET.fromstring((EXT / "media" / "factory.svg").read_text()), ET.fromstring(path.read_text()))


def test_activity_bar_icon_fills_the_box():
    # Drawn straight in the 24-unit grid, the mark is as big as VS Code's own icons (the tab icons are the same tree)
    xmin, ymin, xmax, ymax = svg_painted_extent(EXT / "media" / "factory.svg")
    assert xmax - xmin >= 20 and ymax - ymin >= 20
    assert 0 <= xmin and 0 <= ymin and xmax <= 24 and ymax <= 24


# ---- updating the extension -----------------------------------------------------------------------------------


OWN = "0123456789abcdef"
SERVED = "fedcba9876543210"
OFFER = "A newer Software Factory extension is available"
UPDATED = "The Software Factory extension was updated. Reload the window to use it."


def extension_copy(tmp_path: Path, fingerprint: str | None = OWN) -> Path:
    """A copy of vscode/ as `factory vscode` installs it: with a fingerprint.json, unless `fingerprint` is None."""
    ext = tmp_path / "ext"
    shutil.copytree(EXT, ext, ignore=shutil.ignore_patterns("node_modules", ".*", "*.vsix", "fingerprint.json"))
    if fingerprint:
        (ext / "fingerprint.json").write_text(json.dumps({"fingerprint": fingerprint}))
    return ext


def ping_with(extension: str | None) -> str:
    """A factory's ping, carrying `extension` as its vscode_extension unless that is None."""
    return json.dumps({"app": "software-factory", "version": "0",
                       **({"vscode_extension": extension} if extension else {})})


def test_update_helpers(tmp_path):
    assert node_value("[OWN, 'abc', OWN.toUpperCase(), 3, null, OWN + '0'].map(update.validFingerprint)",
                      setup=f"const OWN = {json.dumps(OWN)};") == [True, False, False, False, False, False]
    (tmp_path / "good").mkdir()
    (tmp_path / "good" / "fingerprint.json").write_text(json.dumps({"fingerprint": OWN}))
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "fingerprint.json").write_text(json.dumps({"fingerprint": "nope"}))
    (tmp_path / "junk").mkdir()
    (tmp_path / "junk" / "fingerprint.json").write_text("not json")
    dirs = [str(tmp_path / d) for d in ("good", "bad", "junk", "missing")]
    assert node_value(f"{json.dumps(dirs)}.map(update.readFingerprint)") == [OWN, None, None, None]
    cases = [(OWN, SERVED, None, True), (OWN, SERVED, SERVED, False), (OWN, SERVED, OWN, True), (OWN, OWN, None, False),
             (None, SERVED, None, False), (OWN, None, None, False), (OWN, "abc", None, False)]
    got = node_value(f"{json.dumps([c[:3] for c in cases])}.map(([o, s, d]) => update.shouldOffer(o, s, d))")
    assert got == [c[3] for c in cases]
    assert node_value("['a\\nlast \\n\\n', '', null, 'one'].map(update.lastLine)") == ["last", "", "", "one"]
    other = "1111111111111111"
    idle = {"phase": "idle", "served": None, "detail": ""}
    page_cases = [
        (None, SERVED, idle, {"state": "hand-built"}),
        ("abc", None, {"phase": "updating", "served": SERVED, "detail": ""}, {"state": "hand-built"}),
        (OWN, None, idle, None),
        (OWN, "abc", {"phase": "updating", "served": SERVED, "detail": ""}, None),
        (OWN, SERVED, {"phase": "updating", "served": SERVED, "detail": ""}, {"state": "updating"}),
        (OWN, other, {"phase": "updating", "served": SERVED, "detail": ""}, {"state": "updating"}),
        (OWN, SERVED, {"phase": "updated", "served": SERVED, "detail": ""}, {"state": "updated"}),
        (OWN, SERVED, {"phase": "failed", "served": SERVED, "detail": "boom"}, {"state": "failed", "detail": "boom"}),
        (OWN, SERVED, {"phase": "failed", "served": SERVED, "detail": "😀" * 600},
         {"state": "failed", "detail": "😀" * 500}),
        (OWN, other, {"phase": "updated", "served": SERVED, "detail": ""}, {"state": "available"}),  # a newer build
        (OWN, other, {"phase": "failed", "served": SERVED, "detail": "boom"}, {"state": "available"}),
        (OWN, OWN, {"phase": "updated", "served": SERVED, "detail": ""}, {"state": "current"}),
        (OWN, OWN, idle, {"state": "current"}),
        (OWN, SERVED, idle, {"state": "available"}),
    ]
    got = node_value(f"{json.dumps([c[:3] for c in page_cases])}.map(([o, s, r]) => update.pageState(o, s, r))")
    assert got == [c[3] for c in page_cases]
    assert node_value("[update.EXTENSION_STATES, update.MAX_DETAIL]") == [
        ["current", "available", "updating", "updated", "failed", "hand-built"], 500]


def run_update(factory: Path | str, timeout_ms: int = 10000):
    return node_value(f"update.runUpdate({json.dumps(str(factory))}, "
                      f"{{env: cli.cleanEnv(process.env), cwd: '/', timeoutMs: {timeout_ms}}})")


def test_run_update_results(tmp_path):
    ok = executable(tmp_path / "ok", '#!/bin/sh\necho "$@"\n')
    assert run_update(ok) == {"ok": True, "output": "vscode\n"}
    assert run_update(executable(tmp_path / "fail", "#!/bin/sh\necho out\necho boom >&2\nexit 1\n")) == {
        "ok": False, "output": "out\nboom\n"}
    assert run_update(executable(tmp_path / "quiet", "#!/bin/sh\nexit 3\n")) == {"ok": False, "output": "exit 3"}
    started = time.monotonic()
    slow = run_update(executable(tmp_path / "slow", "#!/bin/sh\nexec sleep 30\n"), timeout_ms=300)
    assert slow == {"ok": False, "output": "timed out after 0.3 s"} and time.monotonic() - started < 20
    missing = run_update(tmp_path / "missing")
    assert missing["ok"] is False and missing["output"]


def test_update_notification_when_fingerprints_differ(machine_home, tmp_path):
    with routed_server({"/api/ping": (200, ping_with(SERVED))}) as (url, requested):
        write_lock(machine_home, url)
        out = in_vscode("""
            await until(() => rec.infoItems.length);
            await sleep(3500);  // another poll finds the same build: not offered again
            done({ infoItems: rec.infoItems, warnings: rec.warnings });
        """, ext=extension_copy(tmp_path))
    assert out == {"infoItems": [{"message": OFFER, "items": ["Update"]}], "warnings": []}
    assert requested.count("/api/ping") >= 2


@pytest.mark.parametrize("own,served", [(OWN, OWN), (OWN, None), (None, SERVED)])
def test_no_update_notification_when_unknown_or_equal(machine_home, tmp_path, own, served):
    with routed_server({"/api/ping": (200, ping_with(served))}) as (url, requested):
        write_lock(machine_home, url)
        out = in_vscode("""
            await until(() => status().text === "Factory");
            await sleep(300);
            done(rec.infoItems);
        """, ext=extension_copy(tmp_path, own))
    assert out == [] and requested


def test_dismissed_update_not_offered_again(machine_home, tmp_path):
    other = "1111111111111111"
    with routed_server({"/api/ping": (200, ping_with(SERVED))}) as (first, _), \
         routed_server({"/api/ping": (200, ping_with(other))}) as (second, _):
        write_lock(machine_home, first)
        out = in_vscode(f"""
            await until(() => rec.infoItems.length);
            await sleep(3500);
            const afterDismissal = rec.infoItems.length;
            require("fs").writeFileSync(process.env.FACTORY_HOME + "/server.lock", JSON.stringify({{ url: {json.dumps(second)} }}));
            await until(() => rec.infoItems.length > 1);
            await sleep(3500);
            done({{ afterDismissal, infoItems: rec.infoItems, warnings: rec.warnings }});
        """, ext=extension_copy(tmp_path))
    assert out == {"afterDismissal": 1, "infoItems": [{"message": OFFER, "items": ["Update"]}] * 2, "warnings": []}


def test_update_runs_factory_vscode_then_offers_reload(machine_home, tmp_path):
    record = tmp_path / "record"
    factory = executable(tmp_path / "factory", RECORDER.format(record=record, say="installed", code=0))
    with routed_server({"/api/ping": (200, ping_with(SERVED))}) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode("""
            await until(() => rec.executed.length);
            done({ infoItems: rec.infoItems, executed: rec.executed, warnings: rec.warnings });
        """, config={"settings": {"softwareFactory.path": str(factory)}, "chooseInfo": ["Update", "Reload Window"]},
            env={"VSCODE_PID": "1", "KEEP_ME": "yes"}, ext=extension_copy(tmp_path))
    assert Path(f"{record}.args").read_text().strip() == "vscode"
    assert Path(f"{record}.cwd").read_text().strip() == "/"
    env = dict(line.split("=", 1) for line in Path(f"{record}.env").read_text().splitlines() if "=" in line)
    assert env["KEEP_ME"] == "yes" and not [k for k in env if k.startswith(("ELECTRON_", "VSCODE_"))]
    assert out == {"infoItems": [{"message": OFFER, "items": ["Update"]}, {"message": UPDATED, "items": ["Reload Window"]}],
                   "executed": [["workbench.action.reloadWindow"]], "warnings": []}


@pytest.mark.parametrize("script,expected", [
    ("#!/bin/sh\necho working\necho 'factory: code failed: boom' >&2\nexit 1\n", "factory: code failed: boom"),
    ("#!/bin/sh\nexit 3\n", "exit 3"),
    (None, "the factory command wasn't found"),
])
def test_update_failure_shows_last_line(machine_home, tmp_path, script, expected):
    factory = executable(tmp_path / "factory", script) if script else tmp_path / "missing"
    with routed_server({"/api/ping": (200, ping_with(SERVED))}) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode("""
            await until(() => rec.warnings.length);
            require("fs").writeFileSync(process.env.FACTORY_HOME + "/server.lock", "garbage");
            await until(() => status().text === "Factory off");  // polling carries on
            done({ infoItems: rec.infoItems, warnings: rec.warnings, executed: rec.executed });
        """, config={"settings": {"softwareFactory.path": str(factory)}, "chooseInfo": ["Update"]},
            env={"PATH": str(tmp_path / "empty"), "HOME": str(tmp_path)}, ext=extension_copy(tmp_path))
    assert out == {"infoItems": [{"message": OFFER, "items": ["Update"]}],
                   "warnings": [{"message": f"Couldn't update the extension: {expected}", "items": []}], "executed": []}


# ---- the board's Settings: the extension's state and its own Update -------------------------------------------

# Opens the board and waits for its first extension message.
OPEN_SETTINGS_BOARD = """
    rec.commands["softwareFactory.openBoard"]();
    const board = rec.panels[0];
    await until(() => board.webview.html.includes("<iframe"));
    const states = () => postedOf(board, "extension");
"""
AVAILABLE = {"type": "extension", "state": "available"}
UPDATING = {"type": "extension", "state": "updating"}
UPDATED_STATE = {"type": "extension", "state": "updated"}


def counting_factory(tmp_path: Path, body: str) -> tuple[Path, Path]:
    """A fake factory that notes each run in a file, then runs `body`; returns it and the file."""
    runs = tmp_path / "runs"
    return executable(tmp_path / "factory", f"#!/bin/sh\necho \"$@\" >> {runs}\n{body}"), runs


def run_count(runs: Path) -> list[str]:
    return runs.read_text().splitlines() if runs.exists() else []


@pytest.mark.parametrize("own,served,expected", [
    (OWN, SERVED, [AVAILABLE]),
    (OWN, OWN, [{"type": "extension", "state": "current"}]),
    (None, SERVED, [{"type": "extension", "state": "hand-built"}]),
    (OWN, None, []),
])
def test_extension_state_sent_to_board(machine_home, tmp_path, own, served, expected):
    with routed_server({"/api/ping": (200, ping_with(served))}) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(OPEN_SETTINGS_BOARD + """
            await sleep(3500);  // another poll finds the same: not sent again
            done(states());
        """, ext=extension_copy(tmp_path, own))
    assert out == expected


def test_settings_update_runs_factory_vscode_once(machine_home, tmp_path):
    factory, runs = counting_factory(tmp_path, "echo installed\n")
    with routed_server({"/api/ping": (200, ping_with(SERVED))}) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(OPEN_SETTINGS_BOARD + """
            await until(() => states().length);
            board.send({ type: "updateExtension" });
            board.send({ type: "updateExtension" });
            await until(() => states().some((m) => m.state === "updated"));
            await sleep(3500);  // a later poll: the same build, neither sent nor offered again
            const executedBefore = rec.executed.slice();
            board.send({ type: "reloadWindow", extra: 1 });
            done({ states: states(), infoItems: rec.infoItems, warnings: rec.warnings, executedBefore,
                   executed: rec.executed });
        """, config={"settings": {"softwareFactory.path": str(factory)}}, ext=extension_copy(tmp_path))
    assert run_count(runs) == ["vscode"]
    assert out["states"] == [AVAILABLE, UPDATING, UPDATED_STATE]
    # only the window's first offer (not taken): the Settings run shows no notification of its own
    assert out["infoItems"] == [{"message": OFFER, "items": ["Update"]}] and out["warnings"] == []
    assert out["executedBefore"] == [] and out["executed"] == [["workbench.action.reloadWindow"]]


@pytest.mark.parametrize("script,expected", [
    ("echo working\necho 'factory: code failed: boom' >&2\nexit 1\n", "factory: code failed: boom"),
    ("exit 3\n", "exit 3"),
    (None, "the factory command wasn't found"),
])
def test_settings_update_failure_shows_last_line(machine_home, tmp_path, script, expected):
    factory, runs = counting_factory(tmp_path, script) if script else (tmp_path / "missing", tmp_path / "runs")
    with routed_server({"/api/ping": (200, ping_with(SERVED))}) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(OPEN_SETTINGS_BOARD + """
            await until(() => states().length);
            board.send({ type: "updateExtension" });
            await until(() => states().some((m) => m.state === "failed"));
            board.send({ type: "updateExtension" });  // a retry runs again
            await until(() => states().filter((m) => m.state === "failed").length === 2);
            done({ states: states(), warnings: rec.warnings, infoItems: rec.infoItems.length });
        """, config={"settings": {"softwareFactory.path": str(factory)}},
            env={"PATH": str(tmp_path / "empty"), "HOME": str(tmp_path)}, ext=extension_copy(tmp_path))
    failed = {"type": "extension", "state": "failed", "detail": expected}
    assert out == {"states": [AVAILABLE, UPDATING, failed, UPDATING, failed], "warnings": [], "infoItems": 1}
    assert run_count(runs) == (["vscode", "vscode"] if script else [])


def test_notification_and_settings_share_one_run(machine_home, tmp_path):
    gate = tmp_path / "gate"  # the Settings run finishes once this exists
    factory, runs = counting_factory(tmp_path, f"while [ ! -e {gate} ]; do sleep 0.1; done\necho installed\n")
    with routed_server({"/api/ping": (200, ping_with(SERVED))}) as (url, _):
        write_lock(machine_home, url)
        # the notification's Update comes two seconds after it shows, while the Settings run is going
        out = in_vscode(OPEN_SETTINGS_BOARD + f"""
            await until(() => states().length);
            board.send({{ type: "updateExtension" }});
            await until(() => require("fs").existsSync({json.dumps(str(runs))}));
            await sleep(2500);  // the notification has answered Update
            require("fs").writeFileSync({json.dumps(str(gate))}, "");
            await until(() => states().some((m) => m.state === "updated"));
            await sleep(300);
            done({{ states: states(), infoItems: rec.infoItems, warnings: rec.warnings, executed: rec.executed }});
        """, config={"settings": {"softwareFactory.path": str(factory)}, "chooseInfo": ["Update", "Reload Window"],
                     "infoDelay": 2000}, ext=extension_copy(tmp_path))
    assert run_count(runs) == ["vscode"]
    assert out == {"states": [AVAILABLE, UPDATING, UPDATED_STATE], "infoItems": [{"message": OFFER, "items": ["Update"]}],
                   "warnings": [], "executed": []}

    # an update started from the notification shows in Settings too
    (tmp_path / "ext").rename(tmp_path / "first")
    factory, runs = counting_factory(tmp_path / "second", "echo installed\n")
    with routed_server({"/api/ping": (200, ping_with(SERVED))}) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(OPEN_SETTINGS_BOARD + """
            await until(() => rec.infoItems.length === 2);
            done({ states: states(), infoItems: rec.infoItems.map((i) => i.message) });
        """, config={"settings": {"softwareFactory.path": str(factory)}, "chooseInfo": ["Update"]},
            ext=extension_copy(tmp_path))
    assert run_count(runs) == ["vscode"]
    assert out == {"states": [AVAILABLE, UPDATING, UPDATED_STATE], "infoItems": [OFFER, UPDATED]}


def test_update_extension_ignored_when_current(machine_home, tmp_path):
    factory, runs = counting_factory(tmp_path, "echo installed\n")
    with routed_server({"/api/ping": (200, ping_with(OWN))}) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(OPEN_SETTINGS_BOARD + """
            await until(() => states().length);
            board.send({ type: "updateExtension" });
            await sleep(500);
            done(states());
        """, config={"settings": {"softwareFactory.path": str(factory)}}, ext=extension_copy(tmp_path))
    # sent again: the page, which shows "updating" since the click, hears the real state
    assert out == [{"type": "extension", "state": "current"}] * 2 and run_count(runs) == []


def test_page_hears_the_state_again_after_an_ignored_update(machine_home, tmp_path):
    factory, runs = counting_factory(tmp_path, "echo installed\n")
    served, blank = tmp_path / "served", tmp_path / "blank"  # the build the ping names; made once it named none
    served.write_text(SERVED)

    # the server's /api/ping: names the build in `served` (none when it is empty), and creates `blank` once it has
    # answered with none, for the extension's script below to wait for
    def ping():
        build = served.read_text() or None
        if build is None:
            blank.touch()
        return 200, ping_with(build)

    with routed_server({"/api/ping": ping}) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(OPEN_SETTINGS_BOARD + f"""
            await until(() => states().length);
            const html = board.htmls.length;
            const served = {json.dumps(str(served))};
            require("fs").writeFileSync(served, "");  // the server no longer says which build it has
            await until(() => require("fs").existsSync({json.dumps(str(blank))}));
            await sleep(500);  // the poll that got that answer has finished
            board.send({{ type: "updateExtension" }});  // ignored, while the page shows "updating"
            await sleep(300);
            const ignored = states().length;
            require("fs").writeFileSync(served, {json.dumps(SERVED)});  // the same build as before
            await until(() => states().length === 2);
            done({{ states: states(), ignored, newHtml: board.htmls.length !== html }});
        """, config={"settings": {"softwareFactory.path": str(factory)}}, ext=extension_copy(tmp_path))
    assert out == {"states": [AVAILABLE, AVAILABLE], "ignored": 1, "newHtml": False} and run_count(runs) == []


# ---- reviewing a job's changes --------------------------------------------------------------------------------


REPO = "my.repo_1"
JOB = "7-add-things"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c",
                           "commit.gpgsign=false", *args], cwd=repo, capture_output=True, text=True,
                          check=True).stdout.strip()


def scratch_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """A repository whose head commit adds, modifies, deletes and renames a file and changes a binary one."""
    repo = tmp_path / "scratch"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "mod.txt").write_text("before\n")
    (repo / "del.txt").write_text("deleted soon\n")
    (repo / "old.txt").write_text("".join(f"line {i}\n" for i in range(10)))
    (repo / "img.bin").write_bytes(b"\x00\x01\x02")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "new.txt").write_text("brand new\n")
    (repo / "mod.txt").write_text("after\n")
    (repo / "del.txt").unlink()
    (repo / "old.txt").rename(repo / "renamed.txt")
    (repo / "img.bin").write_bytes(b"\x00\x03")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "head")
    return repo, base, git(repo, "rev-parse", "HEAD")


def changes_answer(base: str, head: str) -> dict:
    """/changes' answer for scratch_repo's commits."""
    def f(path, status, old_path=None, binary=False):
        return {"path": path, "old_path": old_path, "status": status, "binary": binary, "additions": 1, "deletions": 1}
    files = [f("new.txt", "added"), f("mod.txt", "modified"), f("del.txt", "deleted"),
             f("renamed.txt", "renamed", "old.txt"), f("img.bin", "modified", binary=True)]
    return {"available": True, "reason": None, "message": None, "base": {"ref": "origin/main", "sha": base},
            "head": {"ref": "factory/x", "sha": head}, "files": files,
            "totals": {"files": 5, "additions": 4, "deletions": 4}}


def job_path(repo: str, job: str) -> str:
    return f"/api/repos/{urllib.parse.quote(repo, safe='')}/jobs/{urllib.parse.quote(job, safe='')}"


def list_repos(home: Path, *entries: tuple[str, Path]) -> None:
    (home / "repos.json").write_text(json.dumps({"repos": [{"name": n, "path": str(p)} for n, p in entries]}))


def git_logger(tmp_path: Path) -> tuple[dict, Path]:
    """A `git` on PATH that logs each call's arguments, then runs the real git; the env for it, and the log."""
    log = tmp_path / "git.log"
    log.write_text("")
    executable(tmp_path / "logbin" / "git", f'#!/bin/sh\necho "$@" >> "{log}"\nexec {shutil.which("git")} "$@"\n')
    return {"PATH": f"{tmp_path / 'logbin'}{os.pathsep}{os.environ['PATH']}"}, log


OPEN_REVIEW_BOARD = """
    rec.commands["softwareFactory.openBoard"]();
    await until(() => panel().webview.html.includes("<iframe"));
"""


def side(uri: dict) -> tuple | None:
    """A diff URI as (sha, path, repo), or None for the empty side."""
    query = urllib.parse.parse_qs(uri["query"])
    if query.get("empty") == ["1"]:
        return None
    return query["sha"][0], uri["path"][1:], query["repo"][0]


def test_review_message_parsing():
    good = [{"type": "review", "repo": "r", "job": "1-x"},
            {"type": "review", "repo": "my.repo", "job": "a.B_c-1", "path": "src/a b.py"},
            {"type": "review", "repo": "r", "job": "1", "path": "x", "sha": "f" * 40, "url": "https://x"},
            {"type": "review", "repo": "R-2", "job": "110-a.b"}, {"type": "review", "repo": "...", "job": "..."}]
    assert node_value(f"{json.dumps(good)}.map(review.parseMessage)") == [
        {"repo": "r", "job": "1-x", "path": None}, {"repo": "my.repo", "job": "a.B_c-1", "path": "src/a b.py"},
        {"repo": "r", "job": "1", "path": "x"},  # extra fields aren't passed on
        {"repo": "R-2", "job": "110-a.b", "path": None}, {"repo": "...", "job": "...", "path": None}]
    ok = {"type": "review", "repo": "r", "job": "1"}
    bad = [None, "review", 3, [ok], {**ok, "type": "open"}, {**ok, "repo": 3}, {**ok, "repo": ""},
           {**ok, "repo": "x" * 201}, {**ok, "repo": "a\nb"}, {**ok, "repo": "a\u0085b"}, {**ok, "job": 1},
           {**ok, "job": "a/b"}, {**ok, "job": "a b"}, {**ok, "job": ""}, {**ok, "job": "x" * 201},
           {**ok, "job": "../x/y"}, {**ok, "job": "."}, {**ok, "job": ".."}, {**ok, "repo": "."},
           {**ok, "repo": ".."}, {**ok, "repo": "a/b"}, {**ok, "repo": "a%2e"}, {**ok, "repo": "a b"},
           {**ok, "repo": "a?b"}, {**ok, "path": ""}, {**ok, "path": "a\u0000b"}, {**ok, "path": "a\tb"},
           {**ok, "path": 3}, {**ok, "path": None}, {**ok, "path": "x" * 4097}]
    assert node_value(f"{json.dumps(bad)}.map(review.parseMessage)") == [None] * len(bad)
    assert node_value("review.parseMessage({ type: 'review', repo: 'x'.repeat(200), job: 'j', path: 'p'.repeat(4096) })")
    assert node_value("[review.isSha('a'.repeat(40)), review.isSha('A'.repeat(40)), review.isSha('a'.repeat(39)),"
                      " review.isSha('g'.repeat(40)), review.isSha(null)]") == [True, False, False, False, False]


def test_review_opens_multi_file_diff(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo))
    routes = {"/api/ping": (200, FACTORY_PING), f"{job_path(REPO, JOB)}/changes": (200, json.dumps(changes_answer(base, head)))}
    with routed_server(routes) as (url, requested):
        write_lock(machine_home, url)
        out = in_vscode(OPEN_REVIEW_BOARD + f"""
            panel().send({{ type: "review", repo: {json.dumps(REPO)}, job: {json.dumps(JOB)} }});
            await until(() => rec.executed.length);
            await sleep(200);
            const [[, title, entries]] = rec.executed;
            const texts = [];
            for (const [, left, right] of entries) texts.push([await content(left), await content(right)]);
            done({{ executed: rec.executed, texts, scheme: rec.providers.map((p) => p.scheme), warnings: rec.warnings }});
        """)
    assert f"{job_path(REPO, JOB)}/changes" in requested
    assert out["scheme"] == ["software-factory-git"] and out["warnings"] == []
    [(command, title, entries)] = out["executed"]
    assert command == "vscode.changes" and title == f"Changes in {JOB}"
    expected = [(None, (head, "new.txt")), ((base, "mod.txt"), (head, "mod.txt")), ((base, "del.txt"), None),
                ((base, "old.txt"), (head, "renamed.txt"))]
    assert len(entries) == 4  # the binary file is left out
    for (resource, left, right), (want_left, want_right) in zip(entries, expected):
        assert [s and s[:2] for s in (side(left), side(right))] == [want_left, want_right]
        assert {s[2] for s in (side(left), side(right)) if s} == {REPO}
        assert resource == (left if want_right is None else right)
        for uri, name in ((left, "old"), (right, "new")):  # each side names its job and side, for line comments
            query = urllib.parse.parse_qs(uri["query"])
            if query.get("empty") != ["1"]:
                assert query["job"] == [JOB] and query["side"] == [name]
    assert out["texts"] == [["", "brand new\n"], ["before\n", "after\n"], ["deleted soon\n", ""],
                            ["".join(f"line {i}\n" for i in range(10))] * 2]


def test_review_one_file_and_refused_path(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo))
    env, log = git_logger(tmp_path)
    routes = {"/api/ping": (200, FACTORY_PING), f"{job_path(REPO, JOB)}/changes": (200, json.dumps(changes_answer(base, head)))}
    with routed_server(routes) as (url, requested):
        write_lock(machine_home, url)
        out = in_vscode(OPEN_REVIEW_BOARD + f"""
            const send = (path) => panel().send({{ type: "review", repo: {json.dumps(REPO)}, job: {json.dumps(JOB)}, path }});
            send("renamed.txt");
            await until(() => rec.executed.length);
            const [[, left, right]] = rec.executed;
            const texts = [await content(left), await content(right)];
            require("fs").writeFileSync({json.dumps(str(log))}, "");
            for (const path of ["../secret", "README.md", "img.bin", "old.txt"]) {{
              const seen = rec.warnings.length;
              send(path);
              await until(() => rec.warnings.length > seen);
            }}
            await sleep(200);
            done({{ executed: rec.executed, texts, warnings: rec.warnings, opened: rec.opened }});
        """, config={"choose": "Open on GitHub"}, env=env)
    [(command, left, right, title)] = out["executed"]
    assert command == "vscode.diff" and title == f"{JOB}: renamed.txt"
    assert side(left)[:2] == (base, "old.txt") and side(right)[:2] == (head, "renamed.txt")
    assert out["texts"] == ["".join(f"line {i}\n" for i in range(10))] * 2
    assert out["warnings"] == [{"message": f"{p} isn't one of the job's changed files", "items": []}
                               for p in ("../secret", "README.md", "img.bin", "old.txt")]
    assert out["opened"] == [] and log.read_text() == ""  # refused before any git call
    assert requested.count(job_path(REPO, JOB)) == 1  # the opened diff read the stage; no look for the PR after


def test_content_provider_refuses_unregistered(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo), ("other", repo))
    env, log = git_logger(tmp_path)
    routes = {"/api/ping": (200, FACTORY_PING), f"{job_path(REPO, JOB)}/changes": (200, json.dumps(changes_answer(base, head)))}
    with routed_server(routes) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(OPEN_REVIEW_BOARD + f"""
            panel().send({{ type: "review", repo: {json.dumps(REPO)}, job: {json.dumps(JOB)} }});
            await until(() => rec.executed.length);
            require("fs").writeFileSync({json.dumps(str(log))}, "");
            const R = {json.dumps(REPO)}, base = {json.dumps(base)}, head = {json.dumps(head)};
            const uri = (repo, sha, path) => vscode.Uri.from(reviewLib.sideUri(repo, sha, path));
            const refused = [];
            for (const u of [uri(R, "0".repeat(40), "mod.txt"), uri(R, head, "README.md"), uri(R, head, "new.txt/../mod.txt"),
                             uri(R, base, "new.txt"), uri(R, head, "del.txt"), uri(R, head.slice(0, 39), "mod.txt"),
                             uri(R, "z".repeat(40), "mod.txt"), uri("other", head, "mod.txt"),
                             vscode.Uri.from({{ scheme: "software-factory-git", path: "/mod.txt", query: "sha=" + head }}),
                             vscode.Uri.from({{ scheme: "file", path: "/mod.txt", query: "" }})]) {{
              refused.push(await content(u));
            }}
            const logAfterRefused = require("fs").readFileSync({json.dumps(str(log))}, "utf8");
            const allowed = await content(uri(R, head, "mod.txt"));
            done({{ refused, logAfterRefused, allowed }});
        """, env=env)
    assert out["refused"] == [{"refused": "Not part of a review the extension opened"}] * 10
    assert out["logAfterRefused"] == ""
    assert out["allowed"] == "after\n" and log.read_text().startswith(f"show {head}:mod.txt")


def test_review_falls_back_to_github(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo), ("gone", tmp_path / "gone"))
    pr = "https://github.com/o/r/pull/7/"
    unknown = "0123456789abcdef0123456789abcdef01234567"
    routes = {"/api/ping": (200, FACTORY_PING),
              f"{job_path(REPO, 'unavailable')}/changes": (200, json.dumps(
                  {"available": False, "message": "The job's branch is gone", "files": []})),
              f"{job_path(REPO, 'broken')}/changes": (500, '{"detail": "boom"}'),
              f"{job_path(REPO, 'missing')}/changes": (200, json.dumps(changes_answer(base, unknown))),
              f"{job_path(REPO, JOB)}/changes": (200, json.dumps(changes_answer(base, head)))}
    for name, job in (("ghost", "j"), ("gone", "j"), (REPO, "unavailable"), (REPO, "broken"), (REPO, "missing"),
                      (REPO, JOB), ("ghost", "nopr"), ("ghost", "http"), ("ghost", "js")):
        pr_url = {"nopr": None, "http": "http://github.com/o/r/pull/7", "js": "javascript:alert(1)//"}.get(job, pr)
        routes[job_path(name, job)] = (200, json.dumps({"id": job, "pr_url": pr_url}))
    cases = [("ghost", "j"), ("gone", "j"), (REPO, "unavailable"), (REPO, "broken"), (REPO, "missing"), (REPO, JOB),
             ("ghost", "nopr"), ("ghost", "http"), ("ghost", "js")]
    with routed_server(routes) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(OPEN_REVIEW_BOARD + f"""
            const results = [];
            for (const [repo, job] of {json.dumps(cases)}) {{
              CONFIG.noChanges = job === {json.dumps(JOB)};
              const seen = rec.warnings.length;
              rec.opened.length = 0;
              panel().send({{ type: "review", repo, job }});
              await until(() => rec.warnings.length > seen);
              await sleep(100);
              results.push({{ warning: rec.warnings[seen], opened: rec.opened.slice() }});
            }}
            done({{ results, executed: rec.executed }});
        """, config={"choose": "Open on GitHub"})
    files = "https://github.com/o/r/pull/7/files"
    reasons = ["ghost isn't on this machine's list of repositories",
               f"gone's folder {tmp_path / 'gone'} is missing",
               "The job's branch is gone",
               "Couldn't load the job's changes: the server answered 500",
               f"The commit {unknown[:7]} isn't in {repo}",
               "This version of VS Code can't show a multi-file diff"]
    assert out["results"][:6] == [{"warning": {"message": r, "items": ["Open on GitHub"]}, "opened": [files]}
                                  for r in reasons]
    assert out["results"][6:] == [{"warning": {"message": "ghost isn't on this machine's list of repositories",
                                               "items": []}, "opened": []}] * 3
    assert out["executed"] == []


def test_review_without_a_server_falls_back(machine_home, tmp_path):
    out = in_vscode("""
        rec.commands["softwareFactory.openBoard"]();
        await until(() => panel().webview.html.includes("isn't running"));
        panel().send({ type: "review", repo: "r", job: "j" });
        await until(() => rec.warnings.length);
        done(rec.warnings);
    """, config={"choose": "Open on GitHub"})
    assert out == [{"message": "The factory server isn't running", "items": []}]


def test_malformed_review_messages_are_ignored(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo))
    env, log = git_logger(tmp_path)
    routes = {"/api/ping": (200, FACTORY_PING), f"{job_path(REPO, JOB)}/changes": (200, json.dumps(changes_answer(base, head)))}
    ok = {"type": "review", "repo": REPO, "job": JOB}
    bad = [{"type": "review"}, {**ok, "repo": 3}, {**ok, "job": "a/b"}, {**ok, "job": "a b"}, {**ok, "path": ""},
           {**ok, "path": "a\u0000b"}, {**ok, "path": 3}, {**ok, "repo": "x" * 201}, {**ok, "repo": "a\nb"},
           [ok], "review"]
    with routed_server(routes) as (url, requested):
        write_lock(machine_home, url)
        out = in_vscode(OPEN_REVIEW_BOARD + f"""
            const before = {{ requests: 0 }};
            for (const message of {json.dumps(bad)}) panel().send(message);
            await sleep(500);
            done({{ executed: rec.executed, warnings: rec.warnings, info: rec.info, opened: rec.opened }});
        """, env=env)
    assert out == {"executed": [], "warnings": [], "info": [], "opened": []}
    assert set(requested) == {"/api/ping"} and log.read_text() == ""


def test_get_json():
    with routed_server({"/ok": (200, '{"a": 1}'), "/list": (200, "[1]"), "/text": (200, "nope"),
                        "/big": (200, json.dumps({"x": "y" * (4 * 1024 * 1024)}))}) as (url, _):
        out = node_value(f"Promise.all(['ok', 'list', 'text', 'big', 'gone'].map((p) => server.getJson({json.dumps(url)} + p)))")
    assert out[0] == {"ok": True, "data": {"a": 1}}
    assert [r["ok"] for r in out[1:]] == [False] * 4 and all(r["error"] for r in out[1:])
    assert out[4]["error"] == "the server answered 404"
    with socket.socket() as s:  # accepts connections but never answers
        s.bind(("127.0.0.1", 0))
        s.listen()
        assert node_value(f"server.getJson('http://127.0.0.1:{s.getsockname()[1]}/', 300)") == {
            "ok": False, "error": "no answer in time"}


# ---- line comments in the diff --------------------------------------------------------------------------------


COMMENT_KEY = "softwareFactory.comments"
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def comment_routes(base: str, head: str, stages: dict[str, str | None]) -> dict:
    """The routes for each job in `stages`: its /changes (scratch_repo's commits) and, unless None, its stage."""
    routes = {"/api/ping": (200, FACTORY_PING)}
    for job, stage in stages.items():
        routes[f"{job_path(REPO, job)}/changes"] = (200, json.dumps(changes_answer(base, head)))
        if stage is not None:
            routes[job_path(REPO, job)] = (200, json.dumps({"id": job, "stage": stage, "pr_url": None}))
    return routes


def comments_body(base: str, head: str, body: str) -> str:
    """Opens the board, then runs `body` with helpers for the diff's comments (openDiff, ranges, write, stored…)."""
    return OPEN_REVIEW_BOARD + f"""
    const R = {json.dumps(REPO)}, J = {json.dumps(JOB)}, BASE = {json.dumps(base)}, HEAD = {json.dumps(head)};
    const KEY = {json.dumps(COMMENT_KEY)};
    const controller = rec.controllers[0];
    const cmd = (name, arg) => rec.commands["softwareFactory.comments." + name](arg);
    // Opens the job's whole diff from `tab`'s page; its sides by "old:<path>" and "new:<path>".
    async function openDiff(job = J, tab = panel()) {{
      const seen = rec.executed.length;
      tab.send({{ type: "review", repo: R, job }});
      await until(() => rec.executed.length > seen);
      const sides = {{}};
      for (const [, left, right] of rec.executed[rec.executed.length - 1][2]) {{
        for (const [name, uri] of [["old", left], ["new", right]]) {{
          if (!uri.query.includes("empty=1")) sides[name + ":" + uri.path.slice(1)] = uri;
        }}
      }}
      return sides;
    }}
    const ranges = (uri, lineCount = 10) => controller.commentingRangeProvider.provideCommentingRanges({{ uri, lineCount }});
    // What VS Code does when someone writes a new comment on lines start–end (0-based).
    async function write(uri, start, end, text) {{
      const thread = controller.createCommentThread(uri, new vscode.Range(start, 0, end, 0), []);
      await cmd("create", {{ thread, text }});
      return thread;
    }}
    const stored = () => globalState.data[KEY] || {{}};
    const list = (job = J) => stored()[R + "\\n" + job] || [];
    const shown = (thread) => thread.comments.map((c) => ({{ body: c.body, label: c.label, contextValue: c.contextValue,
                                                             mode: c.mode }}));
    const posted = (tab) => tab.posted.filter((m) => m.type === "comments");
    const threadOf = (t) => ({{ path: t.uri.path, query: t.uri.query, range: [t.range.start.line, t.range.end.line],
                                comments: t.comments.map((c) => c.body), canReply: t.canReply, disposed: t.disposed }});
{body}
"""


def stored_comment(head: str, **fields) -> dict:
    return {"repo": REPO, "job": JOB, "path": "mod.txt", "line": 1, "end_line": None, "side": "new", "commit": head,
            "text": "x", **fields}


def test_comment_write_edit_delete(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo))
    with routed_server(comment_routes(base, head, {JOB: "needs-human"})) as (url, requested):
        write_lock(machine_home, url)
        out = in_vscode(comments_body(base, head, """
            const sides = await openDiff();
            const t = await write(sides["new:mod.txt"], 0, 0, "Rename this");
            const added = { list: list(), shown: shown(t), canReply: t.canReply };
            await cmd("reply", { thread: t, text: "And this" });
            const [first, second] = t.comments;
            cmd("edit", first);
            const editing = shown(t);
            first.body = "Rename it";  // VS Code puts the edited text in the comment's body
            await cmd("save", first);
            cmd("edit", second);
            second.body = "   ";
            await cmd("save", second);  // only whitespace: not saved
            cmd("edit", second);
            second.body = "changed";
            cmd("cancel", second);
            const edited = { list: list(), shown: shown(t) };
            const blank = await write(sides["new:mod.txt"], 3, 3, "  \\n ");
            const blankState = { disposed: blank.disposed, list: list().length };
            await cmd("delete", first);
            const afterOne = { list: list().map((c) => c.text), disposed: t.disposed, shown: shown(t) };
            await cmd("delete", second);
            done({ added, editing, edited, blankState, afterOne, end: { stored: stored(), disposed: t.disposed } });
        """))
    [c] = out["added"]["list"]
    assert UUID.match(c.pop("id"))
    assert c == stored_comment(head, text="Rename this")
    assert out["added"]["shown"] == [{"body": "Rename this", "label": "Not sent", "contextValue": "unsent", "mode": 1}]
    assert out["added"]["canReply"] is True
    assert [s["mode"] for s in out["editing"]] == [0, 1]  # Editing, then Preview
    assert [c["text"] for c in out["edited"]["list"]] == ["Rename it", "And this"]
    assert [(c["line"], c["end_line"]) for c in out["edited"]["list"]] == [(1, None)] * 2  # the reply: the same line
    assert [s["body"] for s in out["edited"]["shown"]] == ["Rename it", "And this"]
    assert {s["mode"] for s in out["edited"]["shown"]} == {1}
    assert out["blankState"] == {"disposed": True, "list": 2}
    assert out["afterOne"] == {"list": ["And this"], "disposed": False,
                               "shown": [{"body": "And this", "label": "Not sent", "contextValue": "unsent", "mode": 1}]}
    assert out["end"] == {"stored": {}, "disposed": True}
    # nothing went to the server: only the ping, the diff's /changes and the job's stage when the diff opened
    assert set(requested) == {"/api/ping", f"{job_path(REPO, JOB)}/changes", job_path(REPO, JOB)}
    assert requested.count(job_path(REPO, JOB)) == 1


def test_comments_kept_through_a_reload(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo))
    with routed_server(comment_routes(base, head, {JOB: "approved"})) as (url, _):
        write_lock(machine_home, url)
        first = in_vscode(comments_body(base, head, """
            const sides = await openDiff();
            await write(sides["new:mod.txt"], 0, 0, "One");
            await write(sides["old:old.txt"], 1, 3, "Two");
            done(globalState.data);
        """))
        second = in_vscode(comments_body(base, head, """
            const before = rec.threads.length;
            await openDiff();
            await openDiff();  // opened again: no second thread for the same comment
            panel().send({ type: "showComments", repo: R, job: J });
            await until(() => posted(panel()).length);
            done({ before, threads: rec.threads.map(threadOf), posted: posted(panel()) });
        """), config={"memento": first})
    assert second["before"] == 0
    threads = sorted(second["threads"], key=lambda t: t["path"])
    assert [(t["path"], urllib.parse.parse_qs(t["query"]), t["range"], t["comments"], t["canReply"]) for t in threads] == [
        ("/mod.txt", {"repo": [REPO], "sha": [head], "job": [JOB], "side": ["new"]}, [0, 0], ["One"], True),
        ("/old.txt", {"repo": [REPO], "sha": [base], "job": [JOB], "side": ["old"]}, [1, 3], ["Two"], True)]
    [message] = second["posted"]
    assert [c["text"] for c in message["comments"]] == ["One", "Two"]


def test_comments_on_both_sides_and_renamed_old_path(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo))
    with routed_server(comment_routes(base, head, {JOB: "needs-human"})) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(comments_body(base, head, """
            const sides = await openDiff();
            await write(sides["old:old.txt"], 1, 3, "old side of a rename");
            await write(sides["new:renamed.txt"], 4, 4, "new side of a rename");
            await write(sides["old:del.txt"], 0, 0, "deleted file");
            await write(sides["new:new.txt"], 0, 0, "added file");
            await write(sides["old:mod.txt"], 0, 0, "base of a change");
            done({ sides: Object.keys(sides).sort(), list: list() });
        """))
    assert out["sides"] == ["new:mod.txt", "new:new.txt", "new:renamed.txt", "old:del.txt", "old:mod.txt",
                            "old:old.txt"]
    got = [{k: v for k, v in c.items() if k != "id"} for c in out["list"]]
    assert got == [
        stored_comment(head, path="old.txt", line=2, end_line=4, side="old", commit=base, text="old side of a rename"),
        stored_comment(head, path="renamed.txt", line=5, text="new side of a rename"),
        stored_comment(head, path="del.txt", side="old", commit=base, text="deleted file"),
        stored_comment(head, path="new.txt", text="added file"),
        stored_comment(head, side="old", commit=base, text="base of a change")]
    assert len({c["id"] for c in out["list"]}) == 5


def test_no_commenting_on_empty_side_or_other_documents(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo))
    with routed_server(comment_routes(base, head, {JOB: "needs-human"})) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(comments_body(base, head, """
            const side = (sha, path, job, name) => vscode.Uri.from(reviewLib.sideUri(R, sha, path, job, name));
            const good = side(HEAD, "mod.txt", J, "new");
            const beforeDiff = ranges(good);
            await openDiff();
            const others = [vscode.Uri.from(reviewLib.emptyUri()), vscode.Uri.file("/x/mod.txt"),
                            vscode.Uri.from({ scheme: "untitled", path: "/mod.txt", query: "" }),
                            side(HEAD, "mod.txt"), side(HEAD, "mod.txt", J, "sideways"), side(HEAD, "mod.txt", null, "new"),
                            side("0".repeat(40), "mod.txt", J, "new"), side(HEAD, "README.md", J, "new"),
                            side(BASE, "new.txt", J, "old")];
            const refused = others.map((u) => ranges(u));
            const empty = await write(vscode.Uri.from(reviewLib.emptyUri()), 0, 0, "on nothing");
            const none = await write(side(HEAD, "mod.txt"), 0, 0, "no job");
            const r = ranges(good, 7)[0];
            done({ beforeDiff, refused, disposed: [empty.disposed, none.disposed], stored: stored(),
                   range: [r.start.line, r.end.line], tiny: ranges(good, 0).map((x) => [x.start.line, x.end.line]) });
        """))
    assert out["beforeDiff"] == [] and out["refused"] == [[]] * 9
    assert out["disposed"] == [True, True] and out["stored"] == {}
    assert out["range"] == [0, 6] and out["tiny"] == [[0, 0]]


def test_commenting_only_in_needs_human_or_approved(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo))
    stages = {"7-a": "needs-human", "7-b": "approved", "7-c": "build", "7-d": "merged", "7-e": None}
    old = {"id": "c-merged", **stored_comment(head, job="7-d", text="from before")}
    with routed_server(comment_routes(base, head, stages)) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(comments_body(base, head, f"""
            const offered = {{}};
            for (const job of {json.dumps(list(stages))}) {{
              const sides = await openDiff(job);
              offered[job] = ranges(sides["new:mod.txt"]).length;
            }}
            const [old] = rec.threads;
            const oldThread = threadOf(old);
            const sides = await openDiff("7-d");
            const refused = await write(sides["new:mod.txt"], 2, 2, "too late");
            await cmd("reply", {{ thread: old, text: "reply too late" }});
            const afterReply = old.comments.length;
            await cmd("delete", old.comments[0]);
            done({{ offered, oldThread, refused: refused.disposed, afterReply, stored: stored(), oldDisposed: old.disposed }});
        """), config={"memento": {COMMENT_KEY: {f"{REPO}\n7-d": [old]}}})
    assert out["offered"] == {"7-a": 1, "7-b": 1, "7-c": 0, "7-d": 0, "7-e": 0}  # 7-e: the stage couldn't be read
    assert out["oldThread"]["comments"] == ["from before"] and out["oldThread"]["canReply"] is False
    assert out["refused"] is True and out["afterReply"] == 1
    assert out["stored"] == {} and out["oldDisposed"] is True  # still deletable


def test_page_gets_comments_and_changes(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo))
    other = {"type": "openJob", "repo": REPO, "job": "9-other", "issue": 9, "title": "Other"}
    with routed_server(comment_routes(base, head, {JOB: "needs-human"})) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(comments_body(base, head, f"""
            const board = panel();
            board.send({json.dumps(other)});
            const tab = rec.panels.find((p) => p.viewType === "softwareFactory.job");
            await until(() => tab.webview.html.includes("<iframe"));
            board.send({{ type: "showComments", repo: R, job: J }});
            tab.send({{ type: "showComments", repo: R, job: "9-other" }});
            const first = {{ board: posted(board), tab: posted(tab) }};
            const sides = await openDiff();
            const t = await write(sides["new:mod.txt"], 0, 1, "Range");
            await cmd("reply", {{ thread: t, text: "Reply" }});
            const view = t.comments[0];
            cmd("edit", view);
            view.body = "Edited";
            await cmd("save", view);
            const id = list()[1].id;
            board.send({{ type: "deleteComment", repo: R, job: J, id }});
            await until(() => posted(board).length === 5);
            tab.send({{ type: "showComments", repo: R, job: J }});  // the job tab now shows this job
            await until(() => posted(tab).length === 2);
            await cmd("delete", view);
            await until(() => posted(tab).length === 3);
            done({{ first, board: posted(board), tab: posted(tab), threads: rec.threads.map(threadOf) }});
        """))
    assert out["first"] == {"board": [{"type": "comments", "repo": REPO, "job": JOB, "comments": []}],
                            "tab": [{"type": "comments", "repo": REPO, "job": "9-other", "comments": []}]}
    texts = [[c["text"] for c in m["comments"]] for m in out["board"]]
    # asked, added, replied, edited, deleted from the page, deleted in the editor
    assert texts == [[], ["Range"], ["Range", "Reply"], ["Edited", "Reply"], ["Edited"], []]
    assert out["board"][1]["comments"][0] == {"id": out["board"][1]["comments"][0]["id"], "path": "mod.txt", "line": 1,
                                              "end_line": 2, "side": "new", "commit": head, "text": "Range"}
    assert [[c["text"] for c in m["comments"]] for m in out["tab"]] == [[], ["Edited"], []]
    assert out["tab"][0]["job"] == "9-other" and out["tab"][1]["job"] == JOB
    assert out["threads"][0]["disposed"] is True


def test_comments_sent_removes_only_those_ids(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo))
    with routed_server(comment_routes(base, head, {JOB: "needs-human", "8-b": "approved"})) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(comments_body(base, head, """
            const sides = await openDiff();
            const threads = [];
            for (const text of ["a", "b", "c"]) threads.push(await write(sides["new:mod.txt"], 0, 0, text));
            const otherSides = await openDiff("8-b");
            const otherThread = await write(otherSides["new:mod.txt"], 0, 0, "other job");
            const [a, b] = list();
            panel().send({ type: "showComments", repo: R, job: J });
            panel().send({ type: "commentsSent", repo: R, job: J, ids: [a.id, b.id, list("8-b")[0].id, "not-a-known-id"] });
            await until(() => posted(panel()).length === 2);
            done({ left: list().map((c) => c.text), other: list("8-b").map((c) => c.text),
                   disposed: threads.map((t) => t.disposed), otherDisposed: otherThread.disposed,
                   posted: posted(panel()).map((m) => m.comments.map((c) => c.text)) });
        """))
    assert out["left"] == ["c"] and out["other"] == ["other job"]
    assert out["disposed"] == [True, True, False] and out["otherDisposed"] is False
    assert out["posted"] == [["a", "b", "c"], ["c"]]


def test_refused_send_keeps_comments(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo))
    with routed_server(comment_routes(base, head, {JOB: "needs-human"})) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(comments_body(base, head, """
            const sides = await openDiff();
            const threads = [await write(sides["new:mod.txt"], 0, 0, "a"), await write(sides["old:mod.txt"], 0, 0, "b")];
            panel().send({ type: "showComments", repo: R, job: J });
            // the server refused the feedback: the page sends no commentsSent, and asks again when it shows the job
            panel().send({ type: "showComments", repo: R, job: J });
            await sleep(100);
            done({ list: list().map((c) => c.text), disposed: threads.map((t) => t.disposed),
                   posted: posted(panel()).map((m) => m.comments.map((c) => c.text)) });
        """))
    assert out == {"list": ["a", "b"], "disposed": [False, False], "posted": [["a", "b"], ["a", "b"]]}


def test_old_commit_comments_not_threaded_in_new_round(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo))
    earlier = "1" * 40  # the branch's head in the round the comment was written on
    memento = {COMMENT_KEY: {f"{REPO}\n{JOB}": [
        {"id": "c-old", **stored_comment(earlier, text="on the old head")},
        {"id": "c-old-base", **stored_comment(earlier, side="old", text="on an old base")},
        {"id": "c-now", **stored_comment(head, text="on this head")},
        {"id": "c-elsewhere", **stored_comment(head, path="nowhere.txt", text="on a file no longer changed")}]}}
    with routed_server(comment_routes(base, head, {JOB: "needs-human"})) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(comments_body(base, head, """
            await openDiff();
            panel().send({ type: "showComments", repo: R, job: J });
            done({ threads: rec.threads.map(threadOf), posted: posted(panel()).map((m) => m.comments.map((c) => c.id)) });
        """), config={"memento": memento})
    assert [t["comments"] for t in out["threads"]] == [["on this head"]]
    assert out["posted"] == [["c-old", "c-old-base", "c-now", "c-elsewhere"]]  # still listed, and still sent


def test_malformed_comment_messages_are_ignored(machine_home, tmp_path):
    repo, base, head = scratch_repo(tmp_path)
    list_repos(machine_home, (REPO, repo))
    kept = {"id": "c-1", **stored_comment(head)}
    ok = {"repo": REPO, "job": JOB}
    bad = [{"type": "showComments", "repo": REPO}, {"type": "showComments", "repo": 3, "job": JOB},
           {"type": "showComments", "repo": "x" * 101, "job": JOB}, {"type": "showComments", "repo": "a\nb", "job": JOB},
           {"type": "showComments", **ok, "job": "../x"}, {"type": "deleteComment", **ok},
           {"type": "deleteComment", **ok, "id": "a b"}, {"type": "deleteComment", **ok, "id": "x" * 65},
           {"type": "deleteComment", **ok, "id": 3}, {"type": "deleteComment", **ok, "id": ["c-1"]},
           {"type": "commentsSent", **ok}, {"type": "commentsSent", **ok, "ids": "c-1"},
           {"type": "commentsSent", **ok, "ids": ["c-1", "a/b"]}, {"type": "commentsSent", **ok, "ids": [3]},
           {"type": "commentsSent", "repo": REPO, "job": "a b", "ids": ["c-1"]}, [{"type": "showComments", **ok}]]
    with routed_server(comment_routes(base, head, {JOB: "needs-human"})) as (url, _):
        write_lock(machine_home, url)
        out = in_vscode(comments_body(base, head, f"""
            await openDiff();
            for (const message of {json.dumps(bad)}) panel().send(message);
            await sleep(200);
            done({{ stored: stored(), posted: posted(panel()), threads: rec.threads.map(threadOf), warnings: rec.warnings }});
        """), config={"memento": {COMMENT_KEY: {f"{REPO}\n{JOB}": [kept]}}})
    assert out["stored"] == {f"{REPO}\n{JOB}": [kept]} and out["posted"] == [] and out["warnings"] == []
    assert [t["disposed"] for t in out["threads"]] == [False]

    # lib/comments.js keeps only the listed fields of a good message
    setup = f"const comments = require({json.dumps(str(EXT / 'lib' / 'comments.js'))});"
    good = [{"type": "showComments", **ok, "extra": 1}, {"type": "deleteComment", **ok, "id": "c-1", "ids": ["x"]},
            {"type": "commentsSent", **ok, "ids": [], "id": "x"}]
    assert node_value(f"{json.dumps(good + bad)}.map(comments.parsePageMessage)", setup=setup) == [
        {"type": "showComments", **ok}, {"type": "deleteComment", **ok, "id": "c-1"},
        {"type": "commentsSent", **ok, "ids": []}] + [None] * len(bad)

    # the frame relay drops them too, from either side
    board = node_value("view.boardHtml('http://localhost:8765/?embed=vscode', 'http://localhost:8765', 'n')")
    good_comment = {"id": "c-1", "path": "a.py", "line": 2, "end_line": None, "side": "new", "commit": "a" * 40, "text": ""}
    bad_lists = [{**ok, "comments": "x"}, {"repo": REPO, "job": "../x", "comments": []},
                 *({**ok, "comments": [{**good_comment, **change}]} for change in (
                     {"id": "a b"}, {"path": ""}, {"path": "a\u0000b"}, {"line": 0}, {"line": 1.5}, {"end_line": 1},
                     {"end_line": "3"}, {"side": "both"}, {"commit": "A" * 40}, {"commit": "a" * 39}, {"text": None})),
                 {**ok, "comments": [good_comment, None]}]
    relayed = run_frame_script(board, f"""
        for (const m of {json.dumps(bad)}) fromFrame(m);
        for (const m of {json.dumps(bad_lists)}) fromExtension({{ type: "comments", ...m }});
        console.log(JSON.stringify({{ sent, toFrame: toFrame.filter(([d]) => d.type !== "theme") }}));
    """)
    assert relayed == {"sent": [], "toFrame": []}


# ---- the job tab in the board's group -------------------------------------------------------------------------


FIX_IT = {"type": "openJob", "repo": "my repo", "job": "012-fix-it", "issue": 12, "title": "Fix it"}
OTHER = {"type": "openJob", "repo": "my repo", "job": "013-other", "issue": 13, "title": "Other"}

# Opens the board on a running server and waits for it to frame the page.
OPEN_BOARD = """
    rec.commands["softwareFactory.openBoard"]();
    const board = rec.panels[0];
    await until(() => board.webview.html.includes("<iframe"));
    const jobPanel = () => rec.panels.find((p) => p.viewType === "softwareFactory.job");
"""


def list_repo(home: Path, tmp_path: Path) -> None:
    (home / "repos.json").write_text(json.dumps({"repos": [{"name": "my repo", "path": str(tmp_path / "repo")}]}))


@pytest.fixture
def job_server(machine_home, tmp_path):
    """A server that answers /api/ping, named in server.lock, with "my repo" on the machine's list; yields its URL."""
    list_repo(machine_home, tmp_path)
    with http_server(200, FACTORY_PING) as url:
        write_lock(machine_home, url)
        yield url


def job_src(url: str, job: str) -> str:
    return f'src="{url}?embed=vscode&amp;tab=job#/r/my%20repo/job/{job}"'


def test_open_job_opens_one_tab_in_the_boards_group(job_server):
    out = in_vscode(OPEN_BOARD + f"""
        board.moveTo(2);
        board.send({json.dumps(FIX_IT)});
        await until(() => jobPanel() && jobPanel().webview.html.includes("<iframe"));
        const p = jobPanel();
        done({{ panels: rec.panels.length, column: p.column, title: p.title, html: p.webview.html, options: p.options,
                webviewOptions: p.webview.options, icon: icon(p), posted: jobTabs(board), jobPosted: p.posted }});
    """)
    assert out["panels"] == 2 and out["column"] == 2  # the board's group, not a split beside it
    assert out["title"] == "#12 Fix it"
    assert job_src(job_server, "012-fix-it") in out["html"] and out["html"].count("<iframe") == 1
    assert f"frame-src {job_server.rstrip('/')};" in policy(out["html"])
    assert out["options"] == {"enableScripts": True, "retainContextWhenHidden": True, "localResourceRoots": []}
    assert out["webviewOptions"] == {"enableScripts": True, "localResourceRoots": []}
    assert out["icon"] == tab_icon()
    assert out["posted"] == [{"type": "jobTab", "repo": "my repo", "job": "012-fix-it"}]
    assert out["jobPosted"] == []


def test_another_job_reuses_the_tab(job_server):
    out = in_vscode(OPEN_BOARD + f"""
        board.send({json.dumps(FIX_IT)});
        await until(() => jobPanel() && jobPanel().webview.html.includes("<iframe"));
        const p = jobPanel();
        const before = p.htmls.length;
        p.send({json.dumps(OTHER)});  // a job link inside the job tab goes the same way
        done({{ panels: rec.panels.length, title: p.title, html: p.webview.html, htmls: p.htmls.length - before,
                reveals: p.revealedTo, posted: jobTabs(board), icon: icon(p), webviewOptions: p.webview.options }});
    """)
    assert out["panels"] == 2 and out["title"] == "#13 Other" and out["htmls"] == 1
    assert job_src(job_server, "013-other") in out["html"] and "012-fix-it" not in out["html"]
    assert out["reveals"] == [None]  # wherever it is
    assert out["icon"] == tab_icon() and out["webviewOptions"] == {"enableScripts": True, "localResourceRoots": []}
    assert out["posted"] == [{"type": "jobTab", "repo": "my repo", "job": "012-fix-it"},
                             {"type": "jobTab", "repo": "my repo", "job": "013-other"}]


def test_moved_job_tab_is_reused_where_it_is(job_server):
    out = in_vscode(OPEN_BOARD + f"""
        board.send({json.dumps(FIX_IT)});
        await until(() => jobPanel() && jobPanel().webview.html.includes("<iframe"));
        const p = jobPanel();
        p.moveTo(3);
        board.send({json.dumps(OTHER)});
        await until(() => p.webview.html.includes("013-other"));
        done({{ panels: rec.panels.length, reveals: p.revealedTo, column: p.viewColumn, title: p.title,
                html: p.webview.html }});
    """)
    assert out["panels"] == 2 and out["reveals"] == [None] and out["column"] == 3
    assert out["title"] == "#13 Other" and job_src(job_server, "013-other") in out["html"]


def test_job_tab_falls_back_to_the_active_group(job_server):
    out = in_vscode(OPEN_BOARD + f"""
        board.moveTo(undefined);
        board.send({json.dumps(FIX_IT)});
        await until(() => jobPanel() && jobPanel().webview.html.includes("<iframe"));
        done({{ column: jobPanel().column }});
    """)
    assert out["column"] == -1  # ViewColumn.Active


def test_same_job_only_reveals(job_server):
    out = in_vscode(OPEN_BOARD + f"""
        board.send({json.dumps(FIX_IT)});
        await until(() => jobPanel() && jobPanel().webview.html.includes("<iframe"));
        const p = jobPanel();
        const before = {{ reveals: p.reveals, htmls: p.htmls.length, posted: jobTabs(board).length }};
        board.send({json.dumps({**FIX_IT, "title": "Renamed"})});
        done({{ before, reveals: p.reveals, htmls: p.htmls.length, posted: jobTabs(board).length, title: p.title,
                panels: rec.panels.length, icon: icon(p) }});
    """)
    before = out.pop("before")
    assert out == {"reveals": before["reveals"] + 1, "htmls": before["htmls"], "posted": before["posted"],
                   "title": "#12 Fix it", "panels": 2, "icon": tab_icon()}


def test_closing_the_job_tab_tells_the_board(job_server):
    out = in_vscode(OPEN_BOARD + f"""
        board.send({json.dumps(FIX_IT)});
        await until(() => jobPanel() && jobPanel().webview.html.includes("<iframe"));
        jobPanel().dispose();
        board.send({json.dumps(OTHER)});  // a new job tab after the old one closed
        await until(() => rec.panels.length === 3);
        done({{ posted: jobTabs(board), last: rec.panels[2].title }});
    """)
    assert out["posted"] == [{"type": "jobTab", "repo": "my repo", "job": "012-fix-it"},
                             {"type": "jobTab", "repo": None, "job": None},
                             {"type": "jobTab", "repo": "my repo", "job": "013-other"}]
    assert out["last"] == "#13 Other"


def test_malformed_open_job_is_refused(job_server):
    bad = [{**FIX_IT, "repo": "unlisted"}, {**FIX_IT, "repo": "r" * 101}, {**FIX_IT, "repo": "my\x00repo"},
           {**FIX_IT, "repo": "my repo\n"}, {**FIX_IT, "repo": ""}, {**FIX_IT, "repo": 3},
           *({**FIX_IT, "job": job} for job in ("../x", "a/b", "http://evil/", "a" * 121, "", "-x", ".x", 12)),
           *({**FIX_IT, "issue": issue} for issue in (1.5, 0, -3, "12", 2e9, None)),
           *({**FIX_IT, "title": title} for title in (None, 3, ["x"])),
           {"type": "openJob", "url": f"{job_server}?embed=vscode&tab=job#/r/my%20repo/job/012-fix-it"},
           {k: v for k, v in FIX_IT.items() if k != "title"}]
    out = in_vscode(OPEN_BOARD + f"""
        for (const message of {json.dumps(bad)}) board.send(message);
        await sleep(100);
        const refused = {{ panels: rec.panels.length, posted: jobTabs(board).length }};
        board.send({json.dumps({**FIX_IT, "url": "https://evil.example/"})});
        await until(() => jobPanel() && jobPanel().webview.html.includes("<iframe"));
        done({{ refused, html: jobPanel().webview.html, opened: rec.opened }});
    """)
    assert out["refused"] == {"panels": 1, "posted": 0}
    assert job_src(job_server, "012-fix-it") in out["html"] and "evil" not in out["html"]
    assert out["opened"] == []
    assert node_value("repos.jobTarget({ repo: 'my repo', job: 'a' + 'b'.repeat(119), issue: 1e9, title: '' }, "
                      "['my repo'])")["job"] == "a" + "b" * 119


def test_long_title_is_cut(job_server):
    title = "Fix\nthe " + "x" * 200
    out = in_vscode(OPEN_BOARD + f"""
        board.send({json.dumps({**FIX_IT, "title": title})});
        await until(() => jobPanel() && jobPanel().webview.html.includes("<iframe"));
        done({{ title: jobPanel().title, html: jobPanel().webview.html }});
    """)
    assert len(out["title"]) == 60 and out["title"].endswith("…") and out["title"].startswith("#12 Fix the xxx")
    assert "\n" not in out["title"]
    assert node_value("repos.jobTarget({ repo: 'r', job: 'j', issue: 7, title: '  \\t' }, ['r']).label") == "#7"
    assert node_value("repos.jobTarget({ repo: 'r', job: 'j', issue: 7, title: '😀'.repeat(80) }, ['r']).label") == (
        "#7 " + "😀" * 56 + "…")


def test_job_tab_state_title_is_bounded(job_server):
    long = "Fix " + "x" * 296
    target = node_value(f"repos.jobTarget({{ repo: 'r', job: 'j', issue: 7, title: {json.dumps(long)} }}, ['r'])")
    assert target["title"] == long[:200]
    assert target["label"] == ("#7 " + long)[:59] + "…"  # the uncut title's label
    # opened from the board, and restored from VS Code's saved state
    out = in_vscode(OPEN_BOARD + f"""
        board.send({json.dumps({**FIX_IT, "title": long})});
        await until(() => jobPanel() && jobPanel().webview.html.includes("<iframe"));
        done({{ title: jobPanel().title, html: jobPanel().webview.html }});
    """)
    assert len(out["title"]) == 60 and out["title"].endswith("…")
    assert run_frame_script(out["html"], "console.log(JSON.stringify(state))")["title"] == long[:200]
    state = {k: v for k, v in FIX_IT.items() if k != "type"}
    out = in_vscode(f"""
        const restored = createWebviewPanel("softwareFactory.job", "old title", 1, {{}});
        await rec.serializers["softwareFactory.job"].deserializeWebviewPanel(restored, {json.dumps({**state, "title": long})});
        await until(() => restored.webview.html.includes("<iframe"));
        done({{ html: restored.webview.html }});
    """)
    assert run_frame_script(out["html"], "console.log(JSON.stringify(state))")["title"] == long[:200]


def test_job_tab_is_restored(job_server):
    state = {k: v for k, v in FIX_IT.items() if k != "type"}
    out = in_vscode(f"""
        const restored = createWebviewPanel("softwareFactory.job", "old title", 1, {{}});
        await rec.serializers["softwareFactory.job"].deserializeWebviewPanel(restored, {json.dumps(state)});
        await until(() => restored.webview.html.includes("<iframe"));
        const bad = createWebviewPanel("softwareFactory.job", "x", 1, {{}});
        await rec.serializers["softwareFactory.job"].deserializeWebviewPanel(bad, {json.dumps({**state, "job": "../x"})});
        const missing = createWebviewPanel("softwareFactory.job", "x", 1, {{}});
        await rec.serializers["softwareFactory.job"].deserializeWebviewPanel(missing, undefined);
        rec.commands["softwareFactory.openBoard"]();
        const board = rec.panels[3];
        await until(() => board.webview.html.includes("<iframe") && jobTabs(board).length);
        done({{ title: restored.title, html: restored.webview.html, disposed: [restored.disposed, bad.disposed,
                missing.disposed], htmls: [bad.htmls.length, missing.htmls.length], posted: jobTabs(board),
                icon: icon(restored), webviewOptions: restored.webview.options }});
    """)
    assert out["title"] == "#12 Fix it" and job_src(job_server, "012-fix-it") in out["html"]
    assert out["disposed"] == [False, True, True] and out["htmls"] == [0, 0]
    assert out["icon"] == tab_icon() and out["webviewOptions"] == {"enableScripts": True, "localResourceRoots": []}
    assert out["posted"] == [{"type": "jobTab", "repo": "my repo", "job": "012-fix-it"}]  # a board opened later


def test_job_tab_follows_the_server(machine_home, tmp_path):
    list_repo(machine_home, tmp_path)
    with http_server(200, FACTORY_PING) as url:
        out = in_vscode(f"""
            rec.commands["softwareFactory.openBoard"]();
            const board = rec.panels[0];
            await until(() => board.webview.html.includes("isn't running"));
            board.send({json.dumps(FIX_IT)});
            const p = rec.panels[1];
            await until(() => p.webview.html.includes("isn't running"));
            const off = p.webview.html;
            p.send({{ command: "nonsense" }});
            require("fs").writeFileSync(process.env.FACTORY_HOME + "/server.lock", JSON.stringify({{ url: {json.dumps(url)} }}));
            await until(() => p.webview.html.includes("<iframe") && board.webview.html.includes("<iframe"));
            await until(() => jobTabs(board).length === 2);
            done({{ off, on: p.webview.html, title: p.title, posted: jobTabs(board) }});
        """)
    assert "Start server" in out["off"] and "<iframe" not in out["off"]
    assert job_src(url, "012-fix-it") in out["on"] and out["title"] == "#12 Fix it"
    # once when it opened, and again when the board's new page framed the server
    assert out["posted"] == [{"type": "jobTab", "repo": "my repo", "job": "012-fix-it"}] * 2


def test_job_html():
    evil = "</script><img src=x onerror=alert(1)>"
    target = {"repo": "my repo", "job": "012-fix-it", "issue": 12, "title": evil}
    page = node_value(f"view.jobHtml('http://localhost:8765/?embed=vscode&tab=job#/r/my%20repo/job/012-fix-it', "
                      f"'http://localhost:8765', 'abc', {json.dumps(target)})")
    assert policy(page) == ("default-src 'none'; frame-src http://localhost:8765; script-src 'nonce-abc'; "
                            "style-src 'nonce-abc'")
    assert page.count("<iframe") == 1 and 'title="Factory job"' in page
    assert 'src="http://localhost:8765/?embed=vscode&amp;tab=job#/r/my%20repo/job/012-fix-it"' in page
    assert '"*"' not in page and "vscode.setState(" in page
    assert "<img" not in page and page.count("</script>") == 1
    assert "<script src" not in page and "<link" not in page


# The frame's script under node: a stand-in window, document, frame and acquireVsCodeApi; `body` runs after it.
FRAME_SCRIPT = r"""
const sent = [], toFrame = [], listeners = {}, loads = [];
let state = null;
const frameWindow = { postMessage: (data, origin) => toFrame.push([data, origin]) };
const frame = { contentWindow: frameWindow, addEventListener: (type, fn) => loads.push(fn), style: {} };
global.acquireVsCodeApi = () => ({ postMessage: (m) => sent.push(m), setState: (s) => { state = s; } });
global.document = { getElementById: () => frame, body: { classList: { contains: () => false } }, documentElement: {} };
global.getComputedStyle = () => ({ getPropertyValue: () => "" });
global.MutationObserver = class { observe() {} };
// shaped like VS Code's webview host (webview/browser/pre/index.html): the document has the webview's own origin, its
// window.parent is set to the window itself, and the host forwards the extension's messages from its own window
const hostWindow = {};
global.window = { origin: "vscode-webview://x", addEventListener: (type, fn) => { listeners[type] = fn; } };
window.parent = window.top = window;
window.frameElement = null;
// the display's scale × the window's zoom, and the resolution queries the script watches it with; setDpr changes it
// and fires the latest query's listener
const queries = [], mediaListeners = [];
window.devicePixelRatio = 1;
window.matchMedia = (query) => {
  queries.push(query);
  return { addEventListener: (type, fn) => mediaListeners.push(fn), removeEventListener() {} };
};
const setDpr = (v) => {
  window.devicePixelRatio = v;
  mediaListeners[mediaListeners.length - 1]();
};
const fromFrame = (data, origin = "http://localhost:8765") => listeners.message({ source: frameWindow, origin, data });
const fromExtension = (data) => listeners.message({ source: hostWindow, origin: "vscode-webview://x", data });
const fromOther = (data, source = {}, origin = "https://evil") => listeners.message({ source, origin, data });
"""


def run_frame_script(page: str, body: str, pre: str = ""):
    """`pre` runs before the page's script, to change the stand-in's defaults."""
    script = re.search(r'<script nonce="[^"]*">(.*?)</script>', page, re.S).group(1)
    return run_node(FRAME_SCRIPT + pre + "\n" + script + "\n" + body)


def test_frame_script_relays_and_forwards():
    board = node_value("view.boardHtml('http://localhost:8765/?embed=vscode', 'http://localhost:8765', 'n')")
    out = run_frame_script(board, """
        fromFrame({ type: "openJob", repo: "r", job: "j", issue: 3, title: "t", url: "https://evil/" });
        fromFrame({ type: "openJob", repo: 3, job: "j", issue: "3", title: null });
        fromFrame({ type: "openJob", repo: "r", job: "j", issue: 3, title: "t" }, "https://evil");
        fromFrame({ type: "open", url: "https://example.com/" });
        fromExtension({ type: "jobTab", repo: "r", job: "../x" });
        fromExtension({ type: "jobTab", repo: "r", job: null });
        fromExtension({ type: "theme", kind: "dark" });
        fromExtension({ type: "jobTab", repo: "r", job: "012-j", extra: 1 });
        loads.forEach((fn) => fn());
        fromExtension({ type: "jobTab", repo: null, job: null });
        console.log(JSON.stringify({ sent, toFrame: toFrame.filter(([d]) => d.type !== "theme"), state,
                                     themes: toFrame.filter(([d]) => d.type === "theme").length }));
    """)
    assert out["sent"] == [{"type": "openJob", "repo": "r", "job": "j", "issue": 3, "title": "t"},
                           {"type": "openJob", "job": "j"}, {"type": "open", "url": "https://example.com/"}]
    tab = {"type": "jobTab", "repo": "r", "job": "012-j"}
    origin = "http://localhost:8765"
    assert out["toFrame"] == [[tab, origin], [tab, origin], [{"type": "jobTab", "repo": None, "job": None}, origin]]
    assert out["state"] is None and out["themes"] == 1

    # the comment messages, each rebuilt with only its fields; the extension's comments go to the frame
    c = {"id": "c-1", "path": "a b.py", "line": 2, "end_line": 4, "side": "old", "commit": "a" * 40, "text": "<b>x</b>"}
    out = run_frame_script(board, f"""
        fromFrame({{ type: "showComments", repo: "r", job: "012-j", extra: 1 }});
        fromFrame({{ type: "deleteComment", repo: "r", job: "012-j", id: "c-1", ids: ["x"] }});
        fromFrame({{ type: "commentsSent", repo: "r", job: "012-j", ids: ["c-1", "c-2"] }});
        fromFrame({{ type: "showComments", repo: "r", job: "012-j" }}, "https://evil");
        fromExtension({{ type: "comments", repo: "r", job: "012-j", comments: [{{ ...{json.dumps(c)}, repo: "x" }}], x: 1 }});
        console.log(JSON.stringify({{ sent, toFrame: toFrame.filter(([d]) => d.type !== "theme") }}));
    """)
    assert out["sent"] == [{"type": "showComments", "repo": "r", "job": "012-j"},
                           {"type": "deleteComment", "repo": "r", "job": "012-j", "id": "c-1"},
                           {"type": "commentsSent", "repo": "r", "job": "012-j", "ids": ["c-1", "c-2"]}]
    assert out["toFrame"] == [[{"type": "comments", "repo": "r", "job": "012-j", "comments": [c]}, origin]]

    # the extension's state, rebuilt and kept for the next load; the page's update and reload, as { type } only
    out = run_frame_script(board, """
        fromExtension({ type: "extension", state: "available", detail: "x" });
        fromExtension({ type: "extension", state: "failed" });
        fromExtension({ type: "extension", state: "failed", detail: 3 });
        fromExtension({ type: "extension", state: "sideways" });
        fromExtension({ type: "extension", state: "current", extra: 1 });
        fromExtension({ type: "extension", state: "failed", detail: "😀".repeat(600), extra: 1 });
        loads.forEach((fn) => fn());
        fromFrame({ type: "updateExtension", extra: 1 });
        fromFrame({ type: "reloadWindow", url: "https://evil/" });
        console.log(JSON.stringify({ sent, toFrame: toFrame.filter(([d]) => d.type !== "theme") }));
    """)
    failed = {"type": "extension", "state": "failed", "detail": "😀" * 500}
    assert out["toFrame"] == [[{"type": "extension", "state": "current"}, origin], [failed, origin], [failed, origin]]
    assert out["sent"] == [{"type": "updateExtension"}, {"type": "reloadWindow"}]

    target = {"repo": "r", "job": "j", "issue": 3, "title": "t"}
    job = node_value(f"view.jobHtml('http://localhost:8765/?embed=vscode&tab=job#/r/r/job/j', 'http://localhost:8765', "
                     f"'n', {json.dumps({**target, 'label': '#3 t'})})")
    assert run_frame_script(job, "console.log(JSON.stringify(state))") == target


def test_frame_script_ignores_other_senders():
    board = node_value("view.boardHtml('http://localhost:8765/?embed=vscode', 'http://localhost:8765', 'n')")
    c = {"id": "c-1", "path": "a.py", "line": 2, "end_line": None, "side": "new", "commit": "a" * 40, "text": "x"}
    comments = {"type": "comments", "repo": "r", "job": "012-j", "comments": [c]}
    out = run_frame_script(board, f"""
        const style = Object.assign({{}}, frame.style);
        const messages = [{{ type: "zoom", factor: 2 }}, {{ type: "jobTab", repo: "r", job: "012-j" }},
                          {json.dumps(comments)}, {{ type: "extension", state: "current" }}];
        const nested = {{ postMessage: () => {{}} }};
        for (const m of messages) {{
            for (const origin of ["https://evil", "http://localhost:8765", "null"]) {{
                fromOther(m, nested, origin);
                fromOther(m, null, origin);
            }}
            for (const source of [null, undefined]) listeners.message({{ source, origin: "vscode-webview://x", data: m }});
            fromFrame(m);
            fromFrame(m, "vscode-webview://x");
        }}
        // the page's messages from anything but the frame at the server's origin
        for (const m of [{{ type: "updateExtension" }}, {{ type: "reloadWindow" }}]) {{
            fromExtension(m);
            fromOther(m);
            fromOther(m, nested, "http://localhost:8765");
            for (const source of [null, undefined]) listeners.message({{ source, origin: "http://localhost:8765", data: m }});
            fromFrame(m, "vscode-webview://x");
            fromFrame(m, "https://evil");
        }}
        loads.forEach((fn) => fn());
        const before = {{ sent: sent.slice(), toFrame: toFrame.filter(([d]) => d.type !== "theme"),
                          same: JSON.stringify(frame.style) === JSON.stringify(style) }};
        fromExtension({{ type: "jobTab", repo: "r", job: "012-j" }});
        fromExtension({json.dumps(comments)});
        fromExtension({{ type: "zoom", factor: 2 }});
        fromExtension({{ type: "extension", state: "available" }});
        fromOther({{ type: "jobTab", repo: "r", job: "013-other" }});
        fromOther({{ type: "extension", state: "current" }});
        loads.forEach((fn) => fn());
        console.log(JSON.stringify({{ before, sent, toFrame: toFrame.filter(([d]) => d.type !== "theme"),
                                      transform: frame.style.transform }}));
    """)
    assert out["before"] == {"sent": [], "toFrame": [], "same": True}
    origin = "http://localhost:8765"
    tab = [{"type": "jobTab", "repo": "r", "job": "012-j"}, origin]
    ext = [{"type": "extension", "state": "available"}, origin]
    # the extension's: the tab and its state on receipt and again on load, the comments, and the zoom
    assert out["sent"] == [] and out["toFrame"] == [tab, [comments, origin], ext, tab, ext]
    assert out["transform"] == "scale(2)"


def test_frame_script_cuts_open_job_title():
    board = node_value("view.boardHtml('http://localhost:8765/?embed=vscode', 'http://localhost:8765', 'n')")
    titles = ["a" * 250, "b" * 200, "😀" * 250]
    out = run_frame_script(board, f"""
        for (const title of {json.dumps(titles)}) fromFrame({{ type: "openJob", repo: "r", job: "j", issue: 3, title }});
        console.log(JSON.stringify(sent.map((m) => m.title)));
    """)
    assert out == ["a" * 200, "b" * 200, "😀" * 200]
    assert len(out[2].encode("utf-16-le")) // 2 == 400 and "…" not in "".join(out)


# ---- the Factory tabs' own zoom -------------------------------------------------------------------------------


def test_zoom_level_and_factor():
    assert node_value("[100, 105, 30, 250, 'abc', null, NaN, Infinity].map(zoom.level)") == [
        100, 105, 50, 200, 100, 100, 100, 100]
    assert node_value("[zoom.stepped(200, 10), zoom.stepped(50, -10), zoom.stepped('abc', 10), zoom.stepped(250, -10),"
                      " zoom.stepped(105, 10)]") == [200, 50, 110, 190, 115]
    assert node_value("[zoom.factor(80), zoom.factor(250), zoom.factor('x'), zoom.factor(undefined)]") == [0.8, 2, 1, 1]
    assert node_value("[zoom.statusMessage(110), zoom.statusMessage(104.6)]") == ["Factory zoom: 110%",
                                                                                  "Factory zoom: 105%"]
    assert node_value("[0, 1.5, -9, 12, 'x', null, NaN].map(zoom.windowLevel)") == [0, 1.5, -8, 8, 0, 0, 0]


def test_zoom_commands_change_and_clamp_the_setting():
    out = in_vscode("""
        const before = { text: status().text, tooltip: status().tooltip, command: status().command };
        const steps = [[100, "zoomIn"], [200, "zoomIn"], [50, "zoomOut"], ["abc", "zoomIn"], [250, "zoomOut"],
                       [130, "zoomReset"]];
        for (const [value, command] of steps) {
            settings["softwareFactory.zoom"] = value;
            await rec.commands["softwareFactory." + command]();
        }
        done({ before, after: { text: status().text, tooltip: status().tooltip, command: status().command },
               updates: rec.updates, messages: rec.statusMessages });
    """)
    assert out["updates"] == [["softwareFactory.zoom", v, 1] for v in (110, 200, 50, 110, 190, 100)]  # 1: Global
    assert out["messages"] == [[f"Factory zoom: {v}%", 3000] for v in (110, 200, 50, 110, 190, 100)]
    assert out["after"] == out["before"]


def test_zoom_change_reaches_open_tabs_without_new_html(job_server):
    out = in_vscode(OPEN_BOARD + f"""
        board.send({json.dumps(FIX_IT)});
        await until(() => jobPanel() && jobPanel().webview.html.includes("<iframe"));
        const p = jobPanel();
        const htmls = [board.htmls.length, p.htmls.length];
        board.posted.length = 0;
        await vscode.workspace.getConfiguration("softwareFactory").update("zoom", 80, vscode.ConfigurationTarget.Global);
        settings["window.zoomLevel"] = 1;
        configChanged.fire({{ affectsConfiguration: (k) => k === "window.zoomLevel" }});
        configChanged.fire({{ affectsConfiguration: (k) => k === "editor.fontSize" }});
        done({{ htmls, after: [board.htmls.length, p.htmls.length], board: board.posted, job: p.posted }});
    """)
    assert out["after"] == out["htmls"]
    # nothing is posted for window.zoomLevel (the webview measures the window's zoom), and the editor's font size
    # doesn't reach the page
    for posted in (out["board"], out["job"]):
        assert posted == [{"type": "zoom", "factor": 0.8}]


def test_zoom_key_message_runs_the_command(job_server):
    out = in_vscode(OPEN_BOARD + """
        settings["softwareFactory.zoom"] = 120;
        board.send({ type: "zoomKey", action: "in" });
        await until(() => rec.updates.length === 1);
        for (const action of ["bigger", "toString", undefined]) board.send({ type: "zoomKey", action });
        board.send({ type: "zoomKey", action: "out" });
        await until(() => rec.updates.length === 2);
        board.send({ type: "zoomKey", action: "reset" });
        await until(() => rec.updates.length === 3);
        await sleep(50);
        done({ updates: rec.updates, messages: rec.statusMessages });
    """)
    assert out["updates"] == [["softwareFactory.zoom", v, 1] for v in (130, 120, 100)]
    assert [m for m, _ in out["messages"]] == ["Factory zoom: 130%", "Factory zoom: 120%", "Factory zoom: 100%"]


def test_new_board_starts_at_the_current_zoom(job_server):
    out = in_vscode(OPEN_BOARD + "done({ html: board.webview.html });", config={"settings": {"softwareFactory.zoom": 80}})
    assert "applyZoom(0.8);" in out["html"]
    style = run_frame_script(out["html"], "console.log(JSON.stringify(frame.style))")
    assert style == {"width": "125%", "height": "125%", "transform": "scale(0.8)", "transformOrigin": "0 0"}
    assert "const HINT = 0;" in out["html"]  # window.zoomLevel unset

    # window.zoomLevel 2 reaches the HTML, and at its pixel ratio the board starts offset
    out = in_vscode(OPEN_BOARD + "done({ html: board.webview.html });",
                    config={"settings": {"softwareFactory.zoom": 80, "window.zoomLevel": 2}})
    assert "const HINT = 2;" in out["html"]
    style = run_frame_script(out["html"], "console.log(JSON.stringify(frame.style))", "window.devicePixelRatio = 1.44;")
    assert scale_of(style) == pytest.approx(0.8 / 1.44)


def test_frame_script_zoom_from_vscode_host():
    # VS Code's host forwards the extension's message from its own window at the webview's origin, and the webview's
    # window.parent isn't that window: the zoom still reaches the frame
    board = node_value("view.boardHtml('http://localhost:8765/?embed=vscode', 'http://localhost:8765', 'n', 0.8)")
    out = run_frame_script(board, """
        const before = Object.assign({}, frame.style);
        fromExtension({ type: "zoom", factor: 1.25 });
        console.log(JSON.stringify({ before, after: frame.style, parent: window.parent === window }));
    """)
    assert out["parent"] is True
    assert out["before"] == {"width": "125%", "height": "125%", "transform": "scale(0.8)", "transformOrigin": "0 0"}
    assert out["after"] == {"width": "80%", "height": "80%", "transform": "scale(1.25)", "transformOrigin": "0 0"}


def test_frame_script_zoom():
    board = node_value("view.boardHtml('http://localhost:8765/?embed=vscode', 'http://localhost:8765', 'n', 0.8)")
    assert 'style="' not in board  # the CSP forbids inline style attributes: the script sets the frame's style
    out = run_frame_script(board, """
        const styles = [Object.assign({}, frame.style)];
        fromExtension({ type: "zoom", factor: 1.25 });
        styles.push(Object.assign({}, frame.style));
        for (const factor of [0, -1, "2", 100, NaN, null]) fromExtension({ type: "zoom", factor });
        fromFrame({ type: "zoom", factor: 2 });
        fromOther({ type: "zoom", factor: 2 });
        styles.push(Object.assign({}, frame.style));
        fromFrame({ type: "zoomKey", action: "in", x: 1 });
        fromFrame({ type: "zoomKey", action: "reset" });
        fromFrame({ type: "zoomKey", action: "bigger" });
        fromFrame({ type: "zoomKey", action: "out" }, "https://evil");
        fromOther({ type: "zoomKey", action: "out" });
        console.log(JSON.stringify({ styles, sent, toFrame: toFrame.filter(([d]) => d.type !== "theme") }));
    """)
    assert out["styles"][0] == {"width": "125%", "height": "125%", "transform": "scale(0.8)", "transformOrigin": "0 0"}
    zoomed = {"width": "80%", "height": "80%", "transform": "scale(1.25)", "transformOrigin": "0 0"}
    assert out["styles"][1] == zoomed and out["styles"][2] == zoomed
    assert out["sent"] == [{"type": "zoomKey", "action": "in"}, {"type": "zoomKey", "action": "reset"}]
    assert out["toFrame"] == []
    # without a factor, the frame isn't zoomed
    style = run_frame_script(node_value("view.boardHtml('http://localhost:8765/', 'http://localhost:8765', 'n')"),
                             "console.log(JSON.stringify(frame.style))")
    assert style == {"width": "100%", "height": "100%", "transform": "scale(1)", "transformOrigin": "0 0"}


def scale_of(style: dict) -> float:
    """The factor in a frame style's scale(…) transform."""
    return float(re.fullmatch(r"scale\((.*)\)", style["transform"]).group(1))


ZOOM_BOARD = "view.boardHtml('http://localhost:8765/?embed=vscode', 'http://localhost:8765', 'n', {factor}, {level})"


def test_frame_script_zoom_compensates_window_zoom():
    board = node_value(ZOOM_BOARD.format(factor=1, level=0))
    style = run_frame_script(board, "console.log(JSON.stringify(frame.style))", "window.devicePixelRatio = 1.44;")
    assert scale_of(style) == pytest.approx(1 / 1.44)
    assert float(style["width"].rstrip("%")) == pytest.approx(144) and style["height"] == style["width"]
    # 2.4 reads as a 2× display at window zoom 1
    board = node_value(ZOOM_BOARD.format(factor=0.8, level=0))
    style = run_frame_script(board, "console.log(JSON.stringify(frame.style))", "window.devicePixelRatio = 2.4;")
    assert scale_of(style) == pytest.approx(0.8 / 1.2)


def test_frame_script_window_zoom_change_rescales_in_place():
    board = node_value(ZOOM_BOARD.format(factor=1, level=0))
    out = run_frame_script(board, """
        frame.src = "board";
        const styles = [Object.assign({}, frame.style)];
        setDpr(1.2);
        styles.push(Object.assign({}, frame.style));
        const afterFirst = queries.slice();
        setDpr(1);
        styles.push(Object.assign({}, frame.style));
        setDpr(1.2);
        fromExtension({ type: "zoom", factor: 1.2 });
        styles.push(Object.assign({}, frame.style));
        console.log(JSON.stringify({ styles, afterFirst, queries, src: frame.src, loads: loads.length,
                                     listeners: mediaListeners.length }));
    """)
    assert [scale_of(s) for s in out["styles"]] == pytest.approx([1, 1 / 1.2, 1, 1])
    assert float(out["styles"][1]["width"].rstrip("%")) == pytest.approx(120)
    assert out["src"] == "board" and out["loads"] == 1  # the frame isn't replaced or reloaded
    assert out["afterFirst"] == ["(resolution: 1dppx)", "(resolution: 1.2dppx)"]
    assert out["queries"] == ["(resolution: 1dppx)", "(resolution: 1.2dppx)", "(resolution: 1dppx)",
                              "(resolution: 1.2dppx)"]
    assert out["listeners"] == 4  # a fresh query after each change


def test_frame_script_display_change_does_not_rescale():
    board = node_value(ZOOM_BOARD.format(factor=1, level=0))
    out = run_frame_script(board, """
        const styles = [Object.assign({}, frame.style)];
        for (const d of [2, 1.5, 1.25]) {
            setDpr(d);
            styles.push(Object.assign({}, frame.style));
        }
        console.log(JSON.stringify({ styles, queries }));
    """)
    assert all(s == out["styles"][0] for s in out["styles"]) and scale_of(out["styles"][0]) == 1
    assert out["queries"][-1] == "(resolution: 1.25dppx)"
    # from a 2× display at zoom 0, zooming the window in one step still rescales
    out = run_frame_script(board, """
        const before = frame.style.transform;
        setDpr(2.4);
        console.log(JSON.stringify({ before, after: frame.style }));
    """, "window.devicePixelRatio = 2;")
    assert out["before"] == "scale(1)" and scale_of(out["after"]) == pytest.approx(1 / 1.2)


@pytest.mark.parametrize("level, dpr, expected", [(0, 1.2 ** 2 * 2, 1 / 1.44), (1, 1.2 * 1.5, 1 / 1.2), (0, 1.5, 1)])
def test_frame_script_opened_while_zoomed(level, dpr, expected):
    # the window's own zoom differs from window.zoomLevel; 1.5 at level 0 could be either, and reads as a display
    board = node_value(ZOOM_BOARD.format(factor=1, level=level))
    style = run_frame_script(board, "console.log(JSON.stringify(frame.style))", f"window.devicePixelRatio = {dpr};")
    assert scale_of(style) == pytest.approx(expected)


def test_frame_script_without_device_pixel_ratio():
    board = node_value(ZOOM_BOARD.format(factor=1, level=1))
    out = run_frame_script(board, "console.log(JSON.stringify({ style: frame.style, queries }))",
                           "window.devicePixelRatio = undefined;")
    assert scale_of(out["style"]) == pytest.approx(1 / 1.2) and out["queries"] == []
    # without matchMedia, the reading at load still applies
    board = node_value(ZOOM_BOARD.format(factor=1, level=0))
    style = run_frame_script(board, "console.log(JSON.stringify(frame.style))",
                             "window.devicePixelRatio = 1.44; delete window.matchMedia;")
    assert scale_of(style) == pytest.approx(1 / 1.44)
