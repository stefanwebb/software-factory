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
    """The JSON of an (awaited) expression over the lib modules: server, cli, repos, view and review."""
    script = (f"const server = {lib('server.js')}, cli = {lib('cli.js')}, repos = {lib('repos.js')}, "
              f"view = {lib('view.js')}, review = {lib('review.js')};\n{setup}\n"
              f"(async () => console.log(JSON.stringify(await ({expr}))))()"
              ".catch((e) => { console.error(e && e.stack || e); process.exit(1); });")
    return run_node(script, env)


# The vscode API, as far as extension.js uses it, recording what was asked of it in `rec`. CONFIG gives the
# settings, workspace folders and the file showOpenDialog picks.
STAND_IN = r"""
const Module = require("module");
const rec = { commands: {}, serializers: {}, panels: [], statusItems: [], opened: [], terminals: [], info: [],
              dialogs: 0, updates: [], documents: [], executed: [], providers: [], warnings: [] };
const settings = Object.assign({}, CONFIG.settings || {});
function event() {
  const listeners = [];
  const on = (listener) => { listeners.push(listener); return { dispose() {} }; };
  on.fire = (value) => listeners.forEach((l) => l(value));
  return on;
}
const Uri = {
  file: (p) => ({ scheme: "file", fsPath: p, toString: () => "file://" + p }),
  parse: (s) => ({ value: s, toString: () => s }),
  from: ({ scheme, path, query }) => ({ scheme, path, query, toString: () => scheme + ":" + path + "?" + query }),
};
function createWebviewPanel(viewType, title, column, options) {
  const onMessage = event(), onDispose = event();
  const panel = {
    viewType, title, column, options, reveals: 0, revealedTo: [], htmls: [], posted: [], disposed: false,
    get viewColumn() { return column; },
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
const vscode = {
  StatusBarAlignment: { Left: 1, Right: 2 },
  ViewColumn: { Active: -1, Beside: -2, One: 1 },
  ConfigurationTarget: { Global: 1, Workspace: 2, WorkspaceFolder: 3 },
  Uri,
  commands: {
    registerCommand(id, fn) { rec.commands[id] = fn; return { dispose() {} }; },
    executeCommand(id, ...args) {
      if (id === "vscode.changes" || id === "vscode.diff") { rec.executed.push([id, ...args]); return Promise.resolve(); }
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
    registerWebviewPanelSerializer(viewType, serializer) { rec.serializers[viewType] = serializer; return { dispose() {} }; },
    createTerminal(options) { const t = { options, shown: false, show() { t.shown = true; } }; rec.terminals.push(t); return t; },
    async showOpenDialog() { rec.dialogs++; return CONFIG.pick ? [Uri.file(CONFIG.pick)] : undefined; },
    showInformationMessage(message) { rec.info.push(message); return Promise.resolve(); },
    showWarningMessage(message, ...items) { rec.warnings.push({ message, items }); return Promise.resolve(CONFIG.choose); },
    async showTextDocument(doc) { rec.documents.push(doc.uri.fsPath); },
  },
  workspace: {
    workspaceFolders: (CONFIG.folders || []).map((p) => ({ uri: Uri.file(p) })),
    getConfiguration(section) {
      return {
        get: (key) => settings[section + "." + key],
        update: async (key, value, target) => { settings[section + "." + key] = value; rec.updates.push([section + "." + key, value, target]); },
      };
    },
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
const context = { subscriptions: [] };
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function until(check, ms = 15000) {
  const end = Date.now() + ms;
  while (!check()) {
    if (Date.now() > end) throw new Error("timed out waiting for " + check);
    await sleep(20);
  }
}
const panel = () => rec.panels[rec.panels.length - 1];
const status = () => rec.statusItems[0];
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


def in_vscode(body: str, config: dict | None = None, env: dict | None = None):
    """Activate the extension with the stand-in, run `body` (which ends with done(value)) and return the value."""
    script = (f"const CONFIG = {json.dumps(config or {})};\nconst EXTENSION = {json.dumps(str(EXT / 'extension.js'))};\n"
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
def routed_server(routes: dict[str, tuple[int, str]]):
    """A small HTTP server that answers GET <path> with routes[path]'s (status, JSON body), and 404 for any other
    path; yields its base URL and the list of paths it was asked for."""
    requested: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requested.append(self.path)
            status, body = routes.get(self.path, (404, '{"detail": "Not Found"}'))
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
    assert not {"keybindings", "viewsContainers", "views"} & set(contributes)
    setting = contributes["configuration"]["properties"]["softwareFactory.path"]
    assert setting["type"] == "string" and setting["default"] == "" and setting["scope"] == "machine"
    assert (EXT / "LICENSE").read_text() == (ROOT / "LICENSE").read_text()

    commands = {c["command"] for c in contributes["commands"]}
    commands |= {m["command"] for menu in contributes["menus"].values() for m in menu}
    assert commands == {"softwareFactory.openBoard", "softwareFactory.openInBrowser"}
    out = in_vscode("done({ commands: Object.keys(rec.commands), serializers: Object.keys(rec.serializers) });")
    assert set(out["commands"]) >= commands
    assert out["serializers"] == ["softwareFactory.board", "softwareFactory.job"]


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
        assert node_value(find) == {"running": True, "url": url, "origin": url.rstrip("/")}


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
    assert options["shellArgs"] == ["serve"] and options["cwd"] == "/" and options["strictEnv"] is True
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
                    webviewOptions: panel().webview.options, after: status().text, info: rec.info,
                    opened: rec.opened, starts: panel().htmls.filter((h) => h.includes("Starting")).length }});
        """, config={"folders": [str(repo / "sub")]})
    origin = url.rstrip("/")
    assert out["before"] == {"text": "Factory off", "tooltip": "The factory server isn't running",
                             "command": "softwareFactory.openBoard", "shown": True}
    assert out["panels"] == 1 and out["reveals"] == 1
    assert out["title"] == "Factory" and out["viewType"] == "softwareFactory.board"
    assert out["options"] == {"enableScripts": True, "retainContextWhenHidden": True, "localResourceRoots": []}
    assert out["webviewOptions"] == {"enableScripts": True, "localResourceRoots": []}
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
        done({ panels: rec.panels.length, reveals: restored.reveals, options: restored.webview.options });
    """)
    assert out == {"panels": 1, "reveals": 1, "options": {"enableScripts": True, "localResourceRoots": []}}


# ---- reviewing a job's changes --------------------------------------------------------------------------------


REPO = "my repo+1"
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
            {"type": "review", "repo": "my repo", "job": "a.B_c-1", "path": "src/a b.py"},
            {"type": "review", "repo": "r", "job": "1", "path": "x", "sha": "f" * 40, "url": "https://x"}]
    assert node_value(f"{json.dumps(good)}.map(review.parseMessage)") == [
        {"repo": "r", "job": "1-x", "path": None}, {"repo": "my repo", "job": "a.B_c-1", "path": "src/a b.py"},
        {"repo": "r", "job": "1", "path": "x"}]  # extra fields aren't passed on
    ok = {"type": "review", "repo": "r", "job": "1"}
    bad = [None, "review", 3, [ok], {**ok, "type": "open"}, {**ok, "repo": 3}, {**ok, "repo": ""},
           {**ok, "repo": "x" * 201}, {**ok, "repo": "a\nb"}, {**ok, "repo": "a\u0085b"}, {**ok, "job": 1},
           {**ok, "job": "a/b"}, {**ok, "job": "a b"}, {**ok, "job": ""}, {**ok, "job": "x" * 201},
           {**ok, "job": "../x/y"}, {**ok, "path": ""}, {**ok, "path": "a\u0000b"}, {**ok, "path": "a\tb"},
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
    assert not [p for p in requested if p == job_path(REPO, JOB)]  # nor a look for the PR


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


# ---- the job tab beside the board -----------------------------------------------------------------------------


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


def test_open_job_opens_one_tab_beside_the_board(job_server):
    out = in_vscode(OPEN_BOARD + f"""
        board.send({json.dumps(FIX_IT)});
        await until(() => jobPanel() && jobPanel().webview.html.includes("<iframe"));
        const p = jobPanel();
        done({{ panels: rec.panels.length, column: p.column, title: p.title, html: p.webview.html, options: p.options,
                webviewOptions: p.webview.options, posted: board.posted, jobPosted: p.posted }});
    """)
    assert out["panels"] == 2 and out["column"] == -2  # ViewColumn.Beside
    assert out["title"] == "#12 Fix it"
    assert job_src(job_server, "012-fix-it") in out["html"] and out["html"].count("<iframe") == 1
    assert f"frame-src {job_server.rstrip('/')};" in policy(out["html"])
    assert out["options"] == {"enableScripts": True, "retainContextWhenHidden": True, "localResourceRoots": []}
    assert out["webviewOptions"] == {"enableScripts": True, "localResourceRoots": []}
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
                reveals: p.revealedTo, posted: board.posted }});
    """)
    assert out["panels"] == 2 and out["title"] == "#13 Other" and out["htmls"] == 1
    assert job_src(job_server, "013-other") in out["html"] and "012-fix-it" not in out["html"]
    assert out["reveals"] == [None]  # wherever it is
    assert out["posted"] == [{"type": "jobTab", "repo": "my repo", "job": "012-fix-it"},
                             {"type": "jobTab", "repo": "my repo", "job": "013-other"}]


def test_same_job_only_reveals(job_server):
    out = in_vscode(OPEN_BOARD + f"""
        board.send({json.dumps(FIX_IT)});
        await until(() => jobPanel() && jobPanel().webview.html.includes("<iframe"));
        const p = jobPanel();
        const before = {{ reveals: p.reveals, htmls: p.htmls.length, posted: board.posted.length }};
        board.send({json.dumps({**FIX_IT, "title": "Renamed"})});
        done({{ before, reveals: p.reveals, htmls: p.htmls.length, posted: board.posted.length, title: p.title,
                panels: rec.panels.length }});
    """)
    before = out.pop("before")
    assert out == {"reveals": before["reveals"] + 1, "htmls": before["htmls"], "posted": before["posted"],
                   "title": "#12 Fix it", "panels": 2}


def test_closing_the_job_tab_tells_the_board(job_server):
    out = in_vscode(OPEN_BOARD + f"""
        board.send({json.dumps(FIX_IT)});
        await until(() => jobPanel() && jobPanel().webview.html.includes("<iframe"));
        jobPanel().dispose();
        board.send({json.dumps(OTHER)});  // a new job tab after the old one closed
        await until(() => rec.panels.length === 3);
        done({{ posted: board.posted, last: rec.panels[2].title }});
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
        const refused = {{ panels: rec.panels.length, posted: board.posted.length }};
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
        await until(() => board.webview.html.includes("<iframe") && board.posted.length);
        done({{ title: restored.title, html: restored.webview.html, disposed: [restored.disposed, bad.disposed,
                missing.disposed], htmls: [bad.htmls.length, missing.htmls.length], posted: board.posted }});
    """)
    assert out["title"] == "#12 Fix it" and job_src(job_server, "012-fix-it") in out["html"]
    assert out["disposed"] == [False, True, True] and out["htmls"] == [0, 0]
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
            await until(() => board.posted.length === 2);
            done({{ off, on: p.webview.html, title: p.title, posted: board.posted }});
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
const frame = { contentWindow: frameWindow, addEventListener: (type, fn) => loads.push(fn) };
global.acquireVsCodeApi = () => ({ postMessage: (m) => sent.push(m), setState: (s) => { state = s; } });
global.document = { getElementById: () => frame, body: { classList: { contains: () => false } }, documentElement: {} };
global.getComputedStyle = () => ({ getPropertyValue: () => "" });
global.MutationObserver = class { observe() {} };
global.window = { addEventListener: (type, fn) => { listeners[type] = fn; } };
const fromFrame = (data, origin = "http://localhost:8765") => listeners.message({ source: frameWindow, origin, data });
const fromExtension = (data) => listeners.message({ source: null, origin: "vscode-webview://x", data });
"""


def run_frame_script(page: str, body: str):
    script = re.search(r'<script nonce="[^"]*">(.*?)</script>', page, re.S).group(1)
    return run_node(FRAME_SCRIPT + script + "\n" + body)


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
    target = {"repo": "r", "job": "j", "issue": 3, "title": "t"}
    job = node_value(f"view.jobHtml('http://localhost:8765/?embed=vscode&tab=job#/r/r/job/j', 'http://localhost:8765', "
                     f"'n', {json.dumps({**target, 'label': '#3 t'})})")
    assert run_frame_script(job, "console.log(JSON.stringify(state))") == target
