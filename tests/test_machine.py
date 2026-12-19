"""One server per machine: the list of repositories, the hub, what makes the page installable, notifications."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request
import zlib
from importlib import resources
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import CONFIG, FAKE_BIN, TOKEN, settle
from software_factory import __version__, cli, machine, notify, revision, server, tailnet, vsix
from software_factory.config import ConfigError
from software_factory.hub import Hub
from software_factory.server import create_app

STATIC = resources.files("software_factory").joinpath("static")
EXTENSION = Path(__file__).resolve().parents[1] / "vscode"


def another_repo(parent: Path, name: str = "repo", config: str | None = None) -> Path:
    """A second git repository with a factory/ folder, in its own parent folder."""
    repo = parent / name
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    (repo / "factory").mkdir()
    (repo / "factory" / "config.toml").write_text(
        CONFIG.format(auto_merge="false", token_file=parent / "no-token-file") if config is None else config)
    return repo.resolve()


@pytest.fixture
def fakes(monkeypatch):
    """What a Factory the hub builds itself picks its CLIs from."""
    monkeypatch.setenv("FACTORY_CLAUDE", str(FAKE_BIN / "claude"))
    monkeypatch.setenv("FACTORY_SRT", str(FAKE_BIN / "srt"))
    monkeypatch.setenv("FACTORY_GH", str(FAKE_BIN / "gh"))


# ---- the list ----------------------------------------------------------------------


def test_the_list_names_repositories_uniquely(sandbox, tmp_path, machine_home):
    assert machine.repos() == []
    first, added = machine.add(sandbox.repo / "factory")  # any path inside the repository will do
    assert (first.name, first.path, added) == ("repo", sandbox.repo, True)
    assert machine.add(sandbox.repo) == (first, False)

    second, added = machine.add(another_repo(tmp_path / "elsewhere"))
    assert second.name == "repo-2" and added
    assert [r.name for r in machine.repos()] == ["repo", "repo-2"]
    assert json.loads((machine_home / "repos.json").read_text())["repos"][1]["path"] == str(second.path)
    assert machine_home.stat().st_mode & 0o077 == 0  # the folder also holds the agents' token

    assert machine.remove("repo") == first
    assert machine.remove(str(second.path)) == second
    assert machine.repos() == []
    with pytest.raises(ConfigError, match="no repository named"):
        machine.remove("repo")


def test_only_a_set_up_repository_can_be_listed(tmp_path, machine_home, monkeypatch):
    # git must not find a repository above tmp_path (the temp folder can sit inside one, as in a factory sandbox);
    # git matches the ceiling against the physical path, so resolve symlinks such as macOS /var -> /private/var
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))
    bare = tmp_path / "bare"
    bare.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=bare, check=True)
    with pytest.raises(ConfigError, match="factory init"):
        machine.add(bare)
    with pytest.raises(ConfigError, match="isn't inside a git repository"):
        machine.add(tmp_path)
    (machine_home / "repos.json").write_text("{not json")
    with pytest.raises(ConfigError, match="damaged"):
        machine.repos()


def test_machine_settings_come_from_its_config(machine_home):
    assert machine.settings() == {"server": {"host": "127.0.0.1", "port": 1}, "notify": {"native": True}}
    (machine_home / "config.toml").write_text('[server]\nport = 9000\n[notify]\nnative = false\n')
    assert machine.settings() == {"server": {"host": "127.0.0.1", "port": 9000}, "notify": {"native": False}}
    (machine_home / "config.toml").unlink()
    assert machine.settings()["server"]["port"] == 8765


def test_cli_edits_the_list(sandbox, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(sandbox.repo)
    assert cli.main(["repos"]) == 0 and "no repositories listed" in capsys.readouterr().out
    assert cli.main(["add"]) == 0 and "Added repo" in capsys.readouterr().out
    assert cli.main(["add", str(sandbox.repo)]) == 0 and "Already listed" in capsys.readouterr().out
    assert cli.main(["repos"]) == 0 and f"repo  {sandbox.repo}" in capsys.readouterr().out
    assert cli.main(["remove", "repo"]) == 0 and "untouched" in capsys.readouterr().out
    assert cli.main(["remove", "repo"]) == 1 and "no repository named" in capsys.readouterr().err
    assert (sandbox.repo / "factory" / "config.toml").exists()


def test_serve_lists_the_repository_it_starts_in(sandbox, fakes, monkeypatch, capsys):
    started = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: started.append((app, kwargs)))
    monkeypatch.chdir(sandbox.repo)
    assert cli.main(["serve", "--foreground", "--port", "8799"]) == 0
    out = capsys.readouterr().out
    assert "Added repo" in out and "http://localhost:8799/" in out and f"serving repo ({sandbox.repo})" in out
    app, kwargs = started[0]
    assert kwargs["port"] == 8799 and kwargs["host"] == "127.0.0.1" and app.state.allow_remote is False
    assert app.state.hub.url == "http://localhost:8799/"

    # A second `factory serve` finds the first one, hands it the list and steps aside.
    asked = []
    monkeypatch.setattr(cli, "running_server", lambda port: {"app": "software-factory"})
    monkeypatch.setattr(cli, "_local", lambda port, path, post=False: asked.append((port, path, post)) or {})
    assert cli.main(["serve", "--foreground", "--port", "8799"]) == 0
    assert "already running" in capsys.readouterr().out
    assert asked == [(8799, "/api/repos/sync", True)] and len(started) == 1

    # The Settings view says which setting a flag overrides.
    assert app.state.flags == {"host": None, "port": 8799}
    with TestClient(app, base_url="http://localhost:8799") as client:
        server_settings = client.get("/api/settings").json()["settings"]["server"]
    assert server_settings["port"]["flag"] == 8799 and server_settings["host"]["flag"] is None


def test_serve_warns_when_loopback_roles_have_no_browser(sandbox, fakes, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: None)
    monkeypatch.setattr("software_factory.sandbox.PLAYWRIGHT_CACHES", (str(tmp_path / "cache"),))
    monkeypatch.chdir(sandbox.repo)
    cfg = sandbox.repo / "factory" / "config.toml"
    plain = cfg.read_text()

    def serve(sandbox_lines: str) -> list[str]:
        cfg.write_text(plain.replace("[sandbox]\nenabled = true\n", f"[sandbox]\n{sandbox_lines}"))
        assert cli.main(["serve", "--foreground", "--port", "8799"]) == 0
        out = capsys.readouterr().out
        assert f"serving repo ({sandbox.repo})" in out
        return [line for line in out.splitlines() if "warning:" in line]

    listed = 'enabled = true\nloopback = ["builder", "reviewer-ui"]\n'
    prefix = "  warning: repo: The [sandbox] loopback roles (builder, reviewer-ui) have no headless browser: "
    missing = serve(f'{listed}browser = "{tmp_path / "missing"}"\n')
    assert missing == [prefix + "none was found on this machine. Set [sandbox] browser to a Chromium-family binary, "
                                "or run `npx playwright install chromium`."]
    available = f'{listed}browser = "{FAKE_BIN / "gh"}"\n'  # any program will do
    assert serve(available) == []
    assert serve('enabled = false\nloopback = ["builder"]\n') == []
    assert serve("enabled = true\nloopback = []\n") == []

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sys, "executable", str(home / ".local" / "bin" / "python3"))
    monkeypatch.setattr(sys, "base_prefix", str(home / ".local"))
    limited = serve(available)
    assert len(limited) == 1 and limited[0].startswith(
        "  warning: repo: The [sandbox] loopback roles (builder, reviewer-ui) have a headless browser for screenshots "
        "and DOM dumps, but no `browser run` to interact with pages: the factory's Python is in ")
    assert limited[0].endswith("Set [sandbox] python to a Python that isn't in your home folder, a folder above it or "
                               "a folder directly in it (Homebrew's, say), or run the factory from such a Python.")


def test_state_carries_the_browser_status(sandbox, tmp_path, monkeypatch):
    monkeypatch.setattr("software_factory.sandbox.PLAYWRIGHT_CACHES", (str(tmp_path / "cache"),))
    f = sandbox.factory()
    app = create_app(f)
    with TestClient(app, base_url="http://localhost:8765") as client:
        assert client.get("/api/repos/repo/state").json()["browser"] is None
        assert client.get("/api/state").json()["repos"][0]["state"]["browser"] is None
        f.sandbox.loopback, f.sandbox.browser_setting = ["builder"], str(tmp_path / "missing")
        assert client.get("/api/repos/repo/state").json()["browser"] is None  # worked out once, not on each read
        f.refresh_browser_status()
        for browser in (client.get("/api/repos/repo/state").json()["browser"],
                        client.get("/api/state").json()["repos"][0]["state"]["browser"]):
            assert browser["state"] == "missing" and browser["roles"] == ["builder"] and browser["binary"] is None
            assert browser["message"].startswith("The [sandbox] loopback roles (builder) have no headless browser: "
                                                 "none was found on this machine.")
            assert browser["python"] is None
        home = tmp_path / "home"  # a browser, and the factory's Python in a folder directly in the home folder
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr(sys, "executable", str(home / ".local" / "bin" / "python3"))
        monkeypatch.setattr(sys, "base_prefix", str(home / ".local"))
        f.sandbox.browser_setting = str(FAKE_BIN / "gh")  # any program will do
        f.refresh_browser_status()
        browser = client.get("/api/repos/repo/state").json()["browser"]
        assert browser["state"] == "limited" and browser["binary"] == str((FAKE_BIN / "gh").resolve())
        assert "python" in browser and browser["python"] is None


def test_page_shows_the_browser_warning_as_text():
    html = STATIC.joinpath("index.html").read_text()
    assert ('<div class="down tailnet" id="tailnet" role="status" hidden></div>\n'
            '  <div class="down browser-warning" id="browser-warning" role="status" hidden></div>') in html
    js = STATIC.joinpath("app.js").read_text()
    body = js[js.index("function showBrowserWarning("):]
    body = body[:body.index("\n}\n")]
    assert "innerHTML" not in body and "fill(el, shown)" in body and "el.dataset.shown === shown" in body
    assert 'view !== "settings" && view !== "blank"' in body and "status.message" in body
    for caller in ("function applyHub(", "function route(", "function onEvent("):
        start = js.index(caller)
        assert "showBrowserWarning();" in js[start:js.index("\n}\n", start)], caller
    css = STATIC.joinpath("app.css").read_text()
    assert ".browser-warning { background: var(--warn-bg); color: var(--warn); overflow-wrap: anywhere; }" in css


@pytest.fixture
def tailscale(tmp_path, monkeypatch):
    """The fake `tailscale`; returns (set its mode, read its log or None when it was never called)."""
    log = tmp_path / "tailscale.jsonl"
    monkeypatch.setenv("FACTORY_TAILSCALE", str(FAKE_BIN / "tailscale"))
    monkeypatch.setenv("FAKE_TAILSCALE_LOG", str(log))
    monkeypatch.delenv("FAKE_TAILSCALE", raising=False)
    monkeypatch.setattr(tailnet, "EARLY_EXIT", 0.05)
    monkeypatch.setattr(tailnet, "POLL", 0.05)
    monkeypatch.setattr(tailnet, "SHARE_WAIT", 0.5)

    def mode(value: str) -> None:
        monkeypatch.setenv("FAKE_TAILSCALE", value)

    def calls() -> list | None:
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else None

    return mode, calls


def serve_capturing(monkeypatch, calls=None) -> list:
    """Stub uvicorn.run; record the app's tailnet state and what tailscale had logged while it ran."""
    started = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: started.append(
        (app.state.tailnet_host, app.state.allow_remote, calls() if calls else None)))
    return started


@pytest.mark.parametrize("from_config", [False, True])
def test_serve_tailnet_starts_and_stops_tailscale_serve(sandbox, monkeypatch, capsys, tailscale, machine_home,
                                                        from_config):
    _, calls = tailscale
    started = serve_capturing(monkeypatch, calls)
    monkeypatch.chdir(sandbox.repo)
    if from_config:
        (machine_home / "config.toml").write_text("[server]\nport = 8798\n")
        monkeypatch.setattr(cli, "running_server", lambda port: None)
    port = 8798 if from_config else 8799
    assert cli.main(["serve", "--foreground", "--tailnet"] if from_config else ["serve", "--foreground", "--port", "8799", "--tailnet"]) == 0
    out = capsys.readouterr().out
    assert "  https://mac.tail1234.ts.net/ (on your tailnet)" in out and "  warning: anyone your tailnet" in out
    assert f"http://localhost:{port}/" in out and "not shared" not in out and "tailscale serve stopped" not in out
    host, remote, during = started[0]
    assert host == "mac.tail1234.ts.net" and remote is False
    expected = [["status", "--json"], ["serve", "status", "--json"], ["serve", str(port)]]
    # still running while the server ran, after `serve status` said it serves the port
    assert during[:3] == expected and during[3:] and all(c == ["serve", "status", "--json"] for c in during[3:])
    assert calls() == during + [["stopped"]]  # and stopped once it returned


def test_serve_tailnet_leaves_an_existing_serve_alone(sandbox, monkeypatch, capsys, tailscale):
    mode, calls = tailscale
    mode("serving:8799")
    started = serve_capturing(monkeypatch)
    monkeypatch.chdir(sandbox.repo)
    assert cli.main(["serve", "--foreground", "--port", "8799", "--tailnet"]) == 0
    assert "https://mac.tail1234.ts.net/ (on your tailnet)" in capsys.readouterr().out
    assert started[0][0] == "mac.tail1234.ts.net"
    assert calls() == [["status", "--json"], ["serve", "status", "--json"]]


TAILNET_NAME = "mac.tail1234.ts.net"


def until(condition, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


def serve_running(monkeypatch, check) -> list:
    """Stub uvicorn.run with `check(app, client, notices)`, run against the started app; returns what it returned."""
    results = []

    def run(app, **kwargs):
        notices = []
        app.state.hub.bus.subscribe(lambda e: e.get("type") == "notice" and notices.append(e) and False)
        with TestClient(app, base_url="http://localhost:8799", client=("127.0.0.1", 50000)) as client:
            results.append(check(app, client, notices))

    monkeypatch.setattr("uvicorn.run", run)
    return results


def test_serve_tailnet_waits_while_serve_isnt_enabled(sandbox, monkeypatch, capsys, tailscale):
    mode, calls = tailscale
    mode("serve-pending")

    def check(app, client, notices):
        assert app.state.tailnet_host is None
        r = client.get("/", headers={"host": TAILNET_NAME})
        assert r.status_code == 403 and r.text == "forbidden host"
        view = client.get("/api/settings").json()
        assert view["writable"] is False and view["tailnet"] is True
        r = client.post("/api/settings", json={"port": 9000})
        assert r.status_code == 403 and r.json() == {"error": server.NOT_WHILE_SHARED}
        until(lambda: notices)
        # A page opened after startup missed that notice, but its first snapshot says what Tailscale said.
        assert client.get("/api/state").json()["tailnet"] == {"state": "pending", "lines": [
            "Serve is not enabled on your tailnet.", "To enable, visit:",
            "https://login.tailscale.com/f/serve?node=nFAKE123"]}
        return notices

    ran = serve_running(monkeypatch, check)
    monkeypatch.chdir(sandbox.repo)
    assert cli.main(["serve", "--foreground", "--port", "8799", "--tailnet"]) == 0
    out = capsys.readouterr().out
    assert "  tailnet: not shared yet:\n    Serve is not enabled on your tailnet.\n" in out
    assert "    https://login.tailscale.com/f/serve?node=nFAKE123" in out
    assert "(on your tailnet)" not in out and "warning: anyone" not in out
    assert ran == [[{"type": "notice", "level": "error", "text": (
        "Not shared on your tailnet yet. Tailscale says: Serve is not enabled on your tailnet. To enable, visit: "
        "https://login.tailscale.com/f/serve?node=nFAKE123")}]]
    assert calls()[-1] == ["stopped"]


def test_serve_tailnet_shares_once_tailscale_serves(sandbox, monkeypatch, capsys, tailscale, tmp_path):
    mode, _ = tailscale
    mode("serve-pending")

    def check(app, client, notices):
        assert app.state.tailnet_host is None
        assert "(on your tailnet)" not in capsys.readouterr().out
        hubs = []  # what a connected page hears: the banner goes once the snapshot says it's shared
        app.state.hub.bus.subscribe(lambda e: e["type"] == "hub" and hubs.append(e["hub"]["tailnet"]) and False)
        (tmp_path / "tailscale.jsonl.enable").touch()
        until(lambda: app.state.tailnet_host == TAILNET_NAME)
        assert client.get("/", headers={"host": TAILNET_NAME}).status_code == 200
        until(lambda: any(n["level"] == "info" for n in notices))
        shared = f"Shared on your tailnet: https://{TAILNET_NAME}/"
        assert {"type": "notice", "level": "info", "text": shared} in notices
        until(lambda: hubs)
        assert hubs == [{"state": "shared", "url": f"https://{TAILNET_NAME}/"}]
        assert client.get("/api/state").json()["tailnet"] == {"state": "shared", "url": f"https://{TAILNET_NAME}/"}
        return capsys.readouterr().out

    ran = serve_running(monkeypatch, check)
    monkeypatch.chdir(sandbox.repo)
    assert cli.main(["serve", "--foreground", "--port", "8799", "--tailnet"]) == 0
    assert f"  https://{TAILNET_NAME}/ (on your tailnet)\n  warning: anyone your tailnet" in ran[0]


def test_serve_tailnet_reports_a_late_exit(sandbox, monkeypatch, capsys, tailscale, tmp_path):
    _, calls = tailscale

    def check(app, client, notices):
        assert app.state.tailnet_host == TAILNET_NAME
        assert client.get("/", headers={"host": TAILNET_NAME}).status_code == 200
        (tmp_path / "tailscale.jsonl.exit").touch()
        until(lambda: app.state.tailnet_host is None)
        assert client.get("/", headers={"host": TAILNET_NAME}).status_code == 403
        assert client.get("/api/settings").json()["writable"] is False  # still locked
        until(lambda: notices)
        assert client.get("/api/state").json()["tailnet"] == {
            "state": "stopped", "reason": "error: lost connection to tailscaled"}
        return notices

    ran = serve_running(monkeypatch, check)
    monkeypatch.chdir(sandbox.repo)
    assert cli.main(["serve", "--foreground", "--port", "8799", "--tailnet"]) == 0
    out = capsys.readouterr().out
    assert "(on your tailnet)" in out
    assert [line for line in out.splitlines() if "tailscale serve stopped" in line] == [
        "  tailnet: not shared: tailscale serve stopped: error: lost connection to tailscaled"]
    assert ran == [[{"type": "notice", "level": "error", "text": "Not shared on your tailnet any more: "
                     "tailscale serve stopped: error: lost connection to tailscaled"}]]
    assert ["stopped"] not in calls()  # it had stopped by itself


def test_serve_tailnet_refuses_when_funnel_turned_on_while_starting(sandbox, monkeypatch, capsys, tailscale,
                                                                     tmp_path):
    _, calls = tailscale
    (tmp_path / "tailscale.jsonl.funnel").touch()  # the started serve's status has Funnel on
    started = serve_capturing(monkeypatch, calls)
    monkeypatch.chdir(sandbox.repo)
    assert cli.main(["serve", "--foreground", "--port", "8799", "--tailnet"]) == 0
    out = capsys.readouterr().out
    assert [line for line in out.splitlines() if line.startswith("  tailnet: not shared")] == [
        f"  tailnet: not shared: {tailnet.FUNNEL_ON}"]
    assert "(on your tailnet)" not in out and "ts.net" not in out and "warning" not in out
    host, remote, during = started[0]
    assert host is None and remote is False
    assert ["serve", "8799"] in during and ["stopped"] in during[during.index(["serve", "8799"]):]


def test_serve_tailnet_refuses_when_funnel_turned_on_while_pending(sandbox, monkeypatch, capsys, tailscale,
                                                                    tmp_path):
    mode, calls = tailscale
    mode("serve-pending")

    def check(app, client, notices):
        until(lambda: notices)  # the startup "not shared yet" notice
        (tmp_path / "tailscale.jsonl.funnel").touch()
        (tmp_path / "tailscale.jsonl.enable").touch()
        until(lambda: ["stopped"] in calls())
        until(lambda: len(notices) == 2)
        assert app.state.tailnet_host is None
        assert client.get("/", headers={"host": TAILNET_NAME}).status_code == 403
        assert client.get("/api/state").json()["tailnet"] == {"state": "refused", "reason": tailnet.FUNNEL_ON}
        assert client.get("/api/settings").json()["writable"] is False  # still locked
        return notices[1:]

    ran = serve_running(monkeypatch, check)
    monkeypatch.chdir(sandbox.repo)
    assert cli.main(["serve", "--foreground", "--port", "8799", "--tailnet"]) == 0
    out = capsys.readouterr().out
    assert [line for line in out.splitlines() if line.startswith("  tailnet: not shared:")] == [
        f"  tailnet: not shared: {tailnet.FUNNEL_ON}"]
    assert "tailscale serve stopped" not in out and "(on your tailnet)" not in out
    assert ran == [[{"type": "notice", "level": "error", "text": f"Not shared on your tailnet: {tailnet.FUNNEL_ON}"}]]
    assert calls().count(["stopped"]) == 1


@pytest.mark.parametrize("mode, reason", [
    ("missing", "tailscale not found (set FACTORY_TAILSCALE)"),
    ("disconnected", "Tailscale isn't connected (BackendState: NeedsLogin)"),
    ("failing", "tailscale status failed: tailscale: failed to connect to local tailscaled"),
    ("serve-fails", "tailscale serve stopped at once: error: serve config denied"),
    ("funnel:8799", "this machine has Tailscale Funnel turned on (public internet); turn it off to share"),
    ("funnel:9000", "this machine has Tailscale Funnel turned on (public internet); turn it off to share"),
])
def test_serve_tailnet_failures_only_print_a_line(sandbox, monkeypatch, capsys, tailscale, mode, reason):
    set_mode, calls = tailscale
    if mode == "missing":
        monkeypatch.setenv("FACTORY_TAILSCALE", "/nonexistent/tailscale")
    else:
        set_mode(mode)
    started = serve_capturing(monkeypatch)
    monkeypatch.chdir(sandbox.repo)
    assert cli.main(["serve", "--foreground", "--port", "8799", "--tailnet"]) == 0
    out = capsys.readouterr().out
    assert [line for line in out.splitlines() if line.startswith("  tailnet: not shared:")] == [
        f"  tailnet: not shared: {reason}"]
    assert "ts.net" not in out and "warning" not in out
    assert started == [(None, False, None)]
    if mode.startswith("funnel:"):  # with Funnel on, nothing is started either
        assert calls() == [["status", "--json"], ["serve", "status", "--json"]]


def test_serve_without_tailnet_never_calls_tailscale(sandbox, monkeypatch, capsys, tailscale):
    _, calls = tailscale
    started = serve_capturing(monkeypatch)
    monkeypatch.chdir(sandbox.repo)
    assert cli.main(["serve", "--foreground", "--port", "8799"]) == 0
    assert "ts.net" not in capsys.readouterr().out
    assert started == [(None, False, None)] and calls() is None


def test_serve_tailnet_with_a_running_server(sandbox, monkeypatch, capsys, tailscale):
    _, calls = tailscale
    monkeypatch.setattr(cli, "running_server", lambda port: {"app": "software-factory"})
    monkeypatch.setattr(cli, "_local", lambda port, path, post=False: {})
    assert cli.main(["serve", "--foreground", "--port", "8799", "--tailnet"]) == 0
    out = capsys.readouterr().out
    assert "already running" in out and "--tailnet doesn't change the running server" in out
    assert calls() is None


def test_nothing_answers_as_a_factory_on_a_closed_port():
    assert cli.running_server(1) is None


# ---- the server lock ----------------------------------------------------------------

HOLDER = """
import json, subprocess, sys, time
from software_factory import machine
fd = machine.lock_server()
assert fd is not None
machine.write_server(fd, json.loads(sys.argv[1]))
if sys.argv[2] == "child":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], close_fds=False)
    print(child.pid, flush=True)
print("locked", flush=True)
time.sleep(60)
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def hold_lock(info: dict, child: bool = False):
    """Another process holding the machine's server lock, as a running server would; yields it and its
    child's pid (with `child`, one it started with close_fds=False)."""
    proc = subprocess.Popen([sys.executable, "-c", HOLDER, json.dumps(info), "child" if child else ""],
                            stdout=subprocess.PIPE, text=True)
    kid = None
    try:
        line = proc.stdout.readline().strip()
        if child:
            kid = int(line)
            line = proc.stdout.readline().strip()
        assert line == "locked"
        yield proc, kid
    finally:
        proc.kill()
        proc.wait()
        if kid:
            try:
                os.kill(kid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.stdout.close()


def running_job(sandbox) -> tuple[Path, bytes]:
    """A listed repository with a job in build: a second server that loaded it would mark it interrupted."""
    machine.add(sandbox.repo)
    store = sandbox.factory().store
    job = store.create({"number": 7, "title": "Running", "url": "u"})
    job["stage"] = "build"
    store.save(job)
    path = store.dir(job["id"]) / "job.json"
    return path, path.read_bytes()


def test_serve_hands_over_to_the_lock_holder_on_another_port(sandbox, fakes, monkeypatch, capsys):
    path, before = running_job(sandbox)
    started = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: started.append(app))
    p, q = 8797, 8799
    monkeypatch.setattr(cli, "running_server", lambda port: {"app": "software-factory"} if port == p else None)
    asked = []
    monkeypatch.setattr(cli, "_local", lambda port, path, post=False: asked.append((port, path, post)) or {})
    with hold_lock({"pid": 1, "host": "127.0.0.1", "port": p, "url": f"http://localhost:{p}/"}):
        assert cli.main(["serve", "--foreground", "--port", str(q)]) == 0
    out = capsys.readouterr().out
    assert "already running" in out and f"http://localhost:{p}/" in out and f":{q}/" not in out
    assert asked == [(p, "/api/repos/sync", True)] and started == []
    assert path.read_bytes() == before and json.loads(before).get("error") is None


def test_serve_gives_up_when_the_lock_holder_never_answers(sandbox, fakes, monkeypatch, capsys):
    path, before = running_job(sandbox)
    started = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: started.append(app))
    monkeypatch.setattr(cli, "SERVE_WAIT", 0.3)
    monkeypatch.setattr(cli, "SERVE_POLL", 0.05)
    port = free_port()
    with hold_lock({"pid": 1, "host": "127.0.0.1", "port": port, "url": f"http://localhost:{port}/"}):
        assert cli.main(["serve", "--foreground", "--port", "8799"]) == 1
    captured = capsys.readouterr()
    assert captured.out.count("Another factory server is starting on this machine; waiting for it to answer") == 1
    assert captured.err.splitlines() == [
        f"factory: the factory server holding {machine.lock_path()} didn't answer on port {port}"]
    assert started == [] and path.read_bytes() == before


def test_a_killed_servers_lock_doesnt_block_the_next(sandbox, fakes, monkeypatch, capsys):
    started = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: started.append(app))
    with hold_lock({"pid": 1, "host": "127.0.0.1", "port": 8797, "url": "http://localhost:8797/"}) as (proc, _):
        proc.send_signal(signal.SIGKILL)
        proc.wait()
        assert cli.main(["serve", "--foreground", "--port", str(free_port())]) == 0
    assert len(started) == 1 and "already running" not in capsys.readouterr().out


def test_serve_refuses_a_port_another_program_holds(sandbox, fakes, monkeypatch, capsys):
    path, before = running_job(sandbox)
    started = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: started.append(app))
    monkeypatch.setattr(cli, "running_server", lambda port: None)  # it isn't a factory; don't wait for its answer
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = other.getsockname()[1]
        assert cli.main(["serve", "--foreground", "--port", str(port)]) == 1
    assert capsys.readouterr().err.splitlines() == [
        f"factory: 127.0.0.1:{port} is already in use by another program; stop it or choose another --port"]
    assert started == [] and path.read_bytes() == before
    fd = machine.lock_server()
    assert fd is not None
    machine.unlock_server(fd)


def test_the_lock_file_says_where_the_server_is(sandbox, fakes, monkeypatch):
    seen = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: seen.append(machine.read_server()))
    port = free_port()
    assert cli.main(["serve", "--foreground", "--port", str(port)]) == 0
    assert seen == [{"pid": os.getpid(), "host": "127.0.0.1", "port": port, "url": f"http://localhost:{port}/",
                     "flags": {"host": None, "port": port, "tailnet": False, "watch": None}}]


def test_the_lock_file_records_the_flags_as_given(sandbox, fakes, machine_home, monkeypatch):
    seen = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: seen.append(machine.read_server()))
    port = free_port()
    (machine_home / "config.toml").write_text(f"[server]\nport = {port}\n")
    assert cli.main(["serve", "--foreground", "--host", "0.0.0.0", "--watch"]) == 0
    [info] = seen
    assert info["host"] == "0.0.0.0" and info["port"] == port  # resolved from config.toml; the flags aren't
    assert info["flags"] == {"host": "0.0.0.0", "port": None, "tailnet": False, "watch": ""}


def test_children_dont_keep_the_servers_lock():
    with hold_lock({"pid": 1, "port": 8797}, child=True) as (proc, kid):
        proc.kill()
        proc.wait()
        os.kill(kid, 0)  # the child still runs
        fd = machine.lock_server()
        assert fd is not None
        machine.unlock_server(fd)


# ---- serve --background and stop --------------------------------------------------------


def _kill(pid: int) -> None:
    """SIGKILL a process, and its whole group when it leads one."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)


def lock_free() -> bool:
    fd = machine.lock_server()
    if fd is not None:
        machine.unlock_server(fd)
    return fd is not None


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.fixture
def spawned(tmp_path, monkeypatch):
    """Runs the test in a folder outside any repository, so no server it starts lists one, and collects the
    processes (Popens or pids) the test starts. Afterwards each one's process group is killed, and so is the
    server the lock file names while it holds this test's lock: one the test started."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))
    monkeypatch.chdir(tmp_path)
    started: list = []
    try:
        yield started
    finally:
        pid = (machine.read_server() or {}).get("pid")
        if isinstance(pid, int) and pid > 1 and not lock_free():
            _kill(pid)
        for p in started:
            _kill(p if isinstance(p, int) else p.pid)
            if not isinstance(p, int):
                p.wait()


def start_background(spawned: list, port: int, *extra: str, icon: bool = False) -> subprocess.Popen:
    """`factory serve --background` in a process of its own; with no icon unless `icon`."""
    proc = subprocess.Popen([sys.executable, "-m", "software_factory.cli", "serve", "--background", "--port", str(port),
                             *([] if icon else ["--no-menubar"]), *extra], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True, env=os.environ.copy())
    spawned.append(proc)
    return proc


def wait_ping(port: int) -> None:
    until(lambda: cli.running_server(port) is not None, timeout=30)


def server_pid(spawned: list) -> int:
    pid = machine.read_server()["pid"]
    spawned.append(pid)
    return pid


def test_background_serve_detaches_and_logs(spawned):
    port = free_port()
    proc = start_background(spawned, port)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 0, err
    log = machine.log_path()
    assert out.splitlines()[-4:] == ["The factory server is running in the background:", f"  http://localhost:{port}/",
                                     f"  log: {log}", "Stop it with `factory stop`."]
    pid = server_pid(spawned)
    assert os.getsid(pid) == pid and os.getsid(pid) != os.getsid(0)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)  # whatever is left of the starter's group
    assert cli.running_server(port) and not lock_free()
    assert "Software factory" in log.read_text()


def test_background_serve_records_the_same_flags_in_starter_and_child(spawned, monkeypatch):
    port = free_port()
    flags = {"host": "127.0.0.1", "port": port, "tailnet": False, "watch": "30"}
    monkeypatch.setattr(cli, "_start_menubar", lambda: None)
    for mode in (["--background"], [], ["--background", "--no-menubar"], ["--no-menubar"]):
        starter = []

        def spawn(args, fd):
            starter.append(machine.read_server())
            return cli._child_argv(args, fd)
        monkeypatch.setattr(cli, "_spawn_background", spawn)
        monkeypatch.setattr(cli, "_await_background", lambda argv, args, port, url: starter.append(argv) or 0)
        assert cli.main(["serve", *mode, "--host", "127.0.0.1", "--port", str(port), "--watch=30"]) == 0
        record, argv = starter
        assert "pid" not in record and record["flags"] == flags  # --no-menubar isn't recorded
        assert argv[argv.index("serve") + 1:-2] == ["--host", "127.0.0.1", "--port", str(port), "--watch=30"]

    proc = start_background(spawned, port, "--host", "127.0.0.1", "--watch=30")
    assert proc.communicate(timeout=60) and proc.returncode == 0
    server_pid(spawned)
    assert machine.read_server()["flags"] == flags


def test_background_serve_failure_prints_log_tail_and_leaves_nothing(spawned):
    proc = start_background(spawned, free_port(), "--host", "192.0.2.1")  # uvicorn can't bind it
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 1
    lines = err.splitlines()
    assert lines[0].startswith("factory: the background server didn't start (it exited with status ")
    assert lines[0].endswith(f"); the end of {machine.log_path()}:")
    assert len(lines) > 1 and all(line.startswith("  ") for line in lines[1:])
    assert "Software factory" in err
    pid = machine.read_server()["pid"]  # the child got as far as writing its pid
    assert lock_free() and not alive(pid)


def test_background_serve_timeout_ends_its_child(spawned, monkeypatch, capsys):
    monkeypatch.setattr(cli, "running_server", lambda port: None)
    monkeypatch.setattr(cli, "BACKGROUND_WAIT", 1.0)
    monkeypatch.setattr(cli, "SERVE_POLL", 0.05)
    ended = []
    end_child = cli._end_child
    monkeypatch.setattr(cli, "_end_child", lambda proc: ended.append(proc) or spawned.append(proc) or end_child(proc))
    port = free_port()
    assert cli.main(["serve", "--background", "--port", str(port)]) == 1
    err = capsys.readouterr().err
    assert err.startswith(f"factory: the background server didn't start (it didn't answer on port {port} within "
                          f"1 seconds); the end of {machine.log_path()}:")
    [proc] = ended
    assert proc.returncode is not None
    with pytest.raises(ProcessLookupError):
        os.killpg(proc.pid, 0)  # nothing it started is left
    assert lock_free()


def test_background_serve_keeps_previous_log(spawned, capsys):
    log, previous = machine.log_path(), machine.log_path().with_name("server.log.1")
    pids = []
    for _ in range(3):
        proc = start_background(spawned, free_port())
        assert proc.communicate(timeout=60) and proc.returncode == 0
        pids.append(server_pid(spawned))
        assert cli.main(["stop"]) == 0 and "has stopped" in capsys.readouterr().out
        assert f"Started server process [{pids[-1]}]" in log.read_text()
        if len(pids) == 1:
            assert not previous.exists()
        else:
            assert f"Started server process [{pids[-2]}]" in previous.read_text()  # the third replaced the first's
            assert f"Started server process [{pids[-1]}]" not in previous.read_text()


def test_concurrent_background_starts_give_one_server(spawned):
    port = free_port()
    procs = [start_background(spawned, port) for _ in range(2)]
    outs = [p.communicate(timeout=90)[0] for p in procs]
    assert [p.returncode for p in procs] == [0, 0]
    assert all(f"  http://localhost:{port}/" in out for out in outs)
    assert sum("The factory is already running on this machine:" in out for out in outs) == 1
    pid = server_pid(spawned)
    assert alive(pid) and not lock_free() and cli.running_server(port)
    assert machine.log_path().read_text().count("Started server process") == 1
    assert not machine.log_path().with_name("server.log.1").exists()


def test_background_serve_hands_over_to_a_running_server(spawned, monkeypatch, capsys):
    p, q = 8797, 8799
    monkeypatch.setattr(cli, "running_server", lambda port: {"app": "software-factory"} if port == p else None)
    monkeypatch.setattr(cli, "_local", lambda port, path, post=False: {})
    spawns = []
    monkeypatch.setattr(cli, "_spawn_background", lambda *a: spawns.append(a))
    machine.log_path().write_text("the running server's log\n")
    with hold_lock({"pid": 1, "host": "127.0.0.1", "port": p, "url": f"http://localhost:{p}/"}):
        assert cli.main(["serve", "--background", "--port", str(q)]) == 0
    out = capsys.readouterr().out
    assert f"The factory is already running on this machine:\n  http://localhost:{p}/" in out
    assert spawns == [] and machine.log_path().read_text() == "the running server's log\n"
    assert not machine.log_path().with_name("server.log.1").exists()


def test_background_serve_refuses_bad_watch_before_starting(spawned, monkeypatch, capsys):
    spawns = []
    monkeypatch.setattr(cli, "_spawn_background", lambda *a: spawns.append(a))
    assert cli.main(["serve", "--background", "--watch", "soon"]) == 1
    assert "[watch] interval must be" in capsys.readouterr().err
    assert spawns == [] and not machine.log_path().exists() and machine.read_server() is None


def test_stop_ends_a_foreground_server(spawned, capsys):
    port = free_port()
    proc = subprocess.Popen([sys.executable, "-m", "software_factory.cli", "serve", "--foreground", "--no-menubar",
                             "--port", str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=os.environ.copy())
    spawned.append(proc)
    wait_ping(port)
    threading.Thread(target=proc.wait, daemon=True).start()  # reap it, or its zombie looks alive
    assert cli.main(["stop"]) == 0
    assert capsys.readouterr().out.splitlines() == [f"Stopping the factory server (pid {proc.pid})…",
                                                    "The factory server has stopped."]
    assert lock_free()


def test_stop_ends_a_background_server(spawned, capsys):
    port = free_port()
    proc = start_background(spawned, port)
    assert proc.communicate(timeout=60) and proc.returncode == 0
    pid = server_pid(spawned)
    assert cli.main(["stop"]) == 0 and "has stopped" in capsys.readouterr().out
    assert lock_free() and not alive(pid) and cli.running_server(port) is None


@pytest.mark.parametrize("answer, tty, flags, stops", [
    ("y", True, [], True), ("n", True, [], False), (None, False, ["--yes"], True), (None, False, [], False)])
def test_stop_asks_when_jobs_are_running(spawned, monkeypatch, capsys, answer, tty, flags, stops):
    state = {"repos": [{"state": {"jobs": [{"active": True}, {"active": False}]}}, {"state": None}]}
    monkeypatch.setattr(cli, "_local", lambda port, path, post=False: state if (port, path) == (8797, "/api/state")
                        else None)
    monkeypatch.setattr(sys, "stdin", type("Stdin", (), {"isatty": lambda self: tty})())
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or answer)
    with hold_lock({"pid": 1, "port": 8797}) as (proc, _):
        machine.lock_path().write_text(json.dumps({"pid": proc.pid, "port": 8797}))  # the holder's own pid
        threading.Thread(target=proc.wait, daemon=True).start()
        code = cli.main(["stop", *flags])
        captured = capsys.readouterr()
        assert "1 job(s) are running; stopping the server cancels their steps, and you can resume them later." \
            in captured.out
        assert asked == (["Stop the factory server? [y/N] "] if answer else [])
        if stops:
            assert code == 0 and "has stopped" in captured.out and lock_free()
        else:
            assert code == 1 and proc.poll() is None and not lock_free()
            assert ("Not stopped." in captured.out) if tty else captured.err.splitlines() == [
                "factory: not stopped; run `factory stop --yes` to stop it anyway"]


def test_stop_with_nothing_running(spawned, capsys):
    assert cli.main(["stop"]) == 0
    assert capsys.readouterr().out == "No factory server is running on this machine.\n"


def test_stop_never_signals_a_stale_lock_file(spawned, capsys):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    spawned.append(sleeper)
    machine.lock_path().write_text(json.dumps({"pid": sleeper.pid, "host": "127.0.0.1", "port": 1}))
    assert cli.main(["stop"]) == 0
    assert "No factory server is running" in capsys.readouterr().out
    time.sleep(0.2)
    assert sleeper.poll() is None


def test_stop_points_at_a_lockless_server(spawned, machine_home, monkeypatch, capsys):
    port = free_port()
    (machine_home / "config.toml").write_text(f"[server]\nport = {port}\n")
    monkeypatch.setattr(cli, "running_server", lambda p: {"app": "software-factory"} if p == port else None)
    assert cli.main(["stop"]) == 1
    assert capsys.readouterr().err.splitlines() == [
        f"factory: a factory server answers on port {port} but doesn't hold the machine's lock (an older version); "
        "stop it where it was started"]


# ---- the menu bar icon that serve starts and stop ends -------------------------------------

ICON_UP = "The factory's menu bar icon is running. Quit Factory in its menu stops it and the server."


def icon_starts(tmp_path) -> list[dict]:
    """The starts fake_bin/menubar recorded."""
    log = tmp_path / "menubar.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def icon_up() -> int:
    """A stand-in icon (fake_bin/menubar), started as `factory serve` starts one; its pid."""
    from software_factory import menubar
    assert menubar.launch() == 0
    return machine.read_menubar()["pid"]


def icon_lock_free() -> bool:
    fd = machine.lock_menubar()
    if fd is not None:
        os.close(fd)
    return fd is not None


def started_in_background(monkeypatch) -> list:
    """Stand in for the detached server: it 'starts' and answers at once. Records each start."""
    starts = []
    monkeypatch.setattr(cli, "_spawn_background", lambda args, fd: starts.append(args) or None)
    monkeypatch.setattr(cli, "_await_background", lambda proc, args, port, url: 0)
    return starts


def test_serve_defaults_to_the_background_with_the_menubar_icon(spawned, tmp_path):
    port = free_port()
    proc = subprocess.Popen([sys.executable, "-m", "software_factory.cli", "serve", "--port", str(port)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
                            env=os.environ.copy())
    spawned.append(proc)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 0, err
    assert out.splitlines()[-5:] == ["The factory server is running in the background:", f"  http://localhost:{port}/",
                                     f"  log: {machine.log_path()}", "Stop it with `factory stop`.", ICON_UP]
    pid = server_pid(spawned)
    assert os.getsid(pid) == pid and cli.running_server(port)
    [start] = icon_starts(tmp_path)
    assert start["argv"][0] == "--lock-fd" and machine.read_menubar() == {"pid": start["pid"]}
    assert not icon_lock_free() and os.getsid(start["pid"]) == start["pid"]


@pytest.mark.parametrize("mode, icon", [([], True), (["--background"], True), (["--foreground"], True),
                                        (["--no-menubar"], False), (["--foreground", "--no-menubar"], False)])
def test_serve_menubar_icon_flags(spawned, tmp_path, monkeypatch, capsys, mode, icon):
    starts = started_in_background(monkeypatch)
    ran = []

    def run(app, **kwargs):  # the foreground server: up until the thread starting its icon is done
        ran.append(kwargs)
        until(lambda: not any(t.name == "menubar-start" for t in threading.enumerate()), timeout=15)
    monkeypatch.setattr("uvicorn.run", run)
    monkeypatch.setattr(cli, "running_server", lambda port: {"app": "software-factory"} if ran else None)
    monkeypatch.setattr(cli, "SERVE_POLL", 0.05)
    assert cli.main(["serve", *mode, "--port", str(free_port())]) == 0
    foreground = "--foreground" in mode
    assert (len(ran), len(starts)) == ((1, 0) if foreground else (0, 1))
    assert len(icon_starts(tmp_path)) == (1 if icon else 0)
    assert (ICON_UP in capsys.readouterr().out) == icon


def test_serve_menubar_foreground_and_background_together_is_a_usage_error(spawned, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve", "--foreground", "--background"])
    assert exc.value.code == 2 and "not allowed with argument" in capsys.readouterr().err


@pytest.mark.parametrize("platform, pyobjc, line", [
    ("linux", True, "No menu bar icon: it's for macOS only."),
    ("darwin", False, "No menu bar icon: PyObjC is missing, so this install is broken; reinstall the factory with: "
                      "uv tool install --reinstall git+https://github.com/stefanwebb/software-factory "
                      "(in a checkout: uv sync)")])
def test_serve_without_a_menubar_icon_says_why(spawned, tmp_path, monkeypatch, capsys, platform, pyobjc, line):
    from software_factory import menubar
    monkeypatch.delenv("FACTORY_MENUBAR")
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(menubar, "has_pyobjc", lambda: pyobjc)
    starts = started_in_background(monkeypatch)
    assert cli.main(["serve", "--port", str(free_port())]) == 0
    captured = capsys.readouterr()
    assert len(starts) == 1 and captured.out.splitlines() == [line] and captured.err == ""
    assert icon_starts(tmp_path) == [] and icon_lock_free()


def test_a_menubar_icon_that_fails_to_start_is_a_warning(spawned, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_MENUBAR_FAIL", "no status bar here")
    started_in_background(monkeypatch)
    assert cli.main(["serve", "--port", str(free_port())]) == 0
    lines = capsys.readouterr().err.splitlines()
    assert lines[0] == (f"factory: the menu bar icon didn't start (it exited with status 3); the end of "
                        f"{machine.menubar_log_path()}:")
    assert "  no status bar here" in lines
    assert lines[-1] == ("factory: warning: the server is running, but the menu bar icon didn't start; "
                         "run `factory serve` again to retry")
    assert len(icon_starts(tmp_path)) == 1 and icon_lock_free()


def test_serve_already_running_and_icon(spawned, tmp_path, monkeypatch, capsys):
    port = free_port()
    monkeypatch.setattr(cli, "running_server", lambda p: {"app": "software-factory"} if p == port else None)
    monkeypatch.setattr(cli, "_local", lambda p, path, post=False: {})
    starts = started_in_background(monkeypatch)
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: pytest.fail("started a second server"))
    assert cli.main(["serve", "--foreground", "--port", str(port)]) == 0
    out = capsys.readouterr().out
    assert "The factory is already running on this machine:" in out and out.splitlines()[-1] == ICON_UP
    assert len(icon_starts(tmp_path)) == 1 and not icon_lock_free()

    # The icon is up now, so a second start leaves it be.
    assert cli.main(["serve", "--port", str(port)]) == 0
    out = capsys.readouterr().out
    assert "The factory is already running on this machine:" in out
    assert out.splitlines()[-1] == "The factory's menu bar icon is already running."
    assert len(icon_starts(tmp_path)) == 1 and starts == []

    assert cli.main(["serve", "--no-menubar", "--port", str(port)]) == 0
    assert "menu bar icon" not in capsys.readouterr().out


@contextlib.contextmanager
def server_to_stop(monkeypatch):
    """A server holding the machine's lock with no jobs running, which a `factory stop` ends."""
    monkeypatch.setattr(cli, "_local", lambda port, path, post=False: {"repos": []} if path == "/api/state" else None)
    with hold_lock({"pid": 1, "port": 8797}) as (proc, _):
        machine.lock_path().write_text(json.dumps({"pid": proc.pid, "port": 8797}))  # the holder's own pid
        threading.Thread(target=proc.wait, daemon=True).start()
        yield proc


def test_stop_ends_the_icon(spawned, monkeypatch, capsys):
    pid = icon_up()
    capsys.readouterr()
    with server_to_stop(monkeypatch) as proc:
        assert cli.main(["stop"]) == 0
        assert proc.poll() is not None
    assert capsys.readouterr().out.splitlines()[-2:] == ["The factory server has stopped.", "The menu bar icon has quit."]
    assert os.waitpid(pid, 0)[0] == pid  # it has exited
    assert icon_lock_free()


def test_stop_keep_menubar_leaves_the_icon(spawned, monkeypatch, capsys):
    pid = icon_up()
    capsys.readouterr()
    with server_to_stop(monkeypatch):
        assert cli.main(["stop", "--yes", "--keep-menubar"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "The factory server has stopped."
    assert alive(pid) and not icon_lock_free() and machine.read_menubar() == {"pid": pid}


def test_stop_with_no_server_leaves_the_icon(spawned, capsys):
    pid = icon_up()
    capsys.readouterr()
    assert cli.main(["stop"]) == 0
    assert capsys.readouterr().out == "No factory server is running on this machine.\n"
    assert alive(pid) and not icon_lock_free()


def test_stop_never_signals_a_stale_menubar_pid_but_ends_the_server_icon_free(spawned, monkeypatch, capsys):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    spawned.append(sleeper)
    (machine.home() / machine.MENUBAR_LOCK).write_text(json.dumps({"pid": sleeper.pid}))  # nobody holds it
    with server_to_stop(monkeypatch):
        assert cli.main(["stop"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "The factory server has stopped."
    time.sleep(0.2)
    assert sleeper.poll() is None


def test_stop_warns_when_the_icon_wont_quit(spawned, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_MENUBAR_IGNORE_TERM", "1")
    monkeypatch.setattr(cli, "MENUBAR_STOP_WAIT", 0.5)
    pid = icon_up()
    capsys.readouterr()
    with server_to_stop(monkeypatch):
        assert cli.main(["stop"]) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines()[-1] == "The factory server has stopped."
    assert captured.err.splitlines() == [
        f"factory: warning: the menu bar icon (pid {pid}) hasn't quit; choose Quit Factory in its menu"]
    assert alive(pid) and not icon_lock_free()
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)

    # An icon still starting (it hasn't written its pid yet) is left alone, with a warning.
    fd = machine.lock_menubar()
    machine.write_menubar(fd, {})
    try:
        with server_to_stop(monkeypatch):
            assert cli.main(["stop"]) == 0
    finally:
        os.close(fd)
    assert capsys.readouterr().err.splitlines() == [
        "factory: warning: couldn't end the menu bar icon (it is still starting); choose Quit Factory in its menu"]


def foreground_server(spawned: list, port: int) -> subprocess.Popen:
    """`factory serve --foreground --no-menubar` in a process of its own, answering on `port`."""
    proc = subprocess.Popen([sys.executable, "-m", "software_factory.cli", "serve", "--foreground", "--no-menubar",
                             "--port", str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env=os.environ.copy())
    spawned.append(proc)
    wait_ping(port)
    return proc


def test_page_shutdown_ends_the_server_and_the_icon(spawned, capsys):
    pid = icon_up()
    port = free_port()
    proc = foreground_server(spawned, port)
    request = urllib.request.Request(f"http://localhost:{port}/api/shutdown", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as r:
        assert r.status == 202 and json.loads(r.read()) == {"stopping": True}
    assert proc.wait(timeout=30) == 0
    assert lock_free()
    assert os.waitpid(pid, 0)[0] == pid  # the icon has exited
    assert icon_lock_free()


@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGINT])
def test_a_crash_or_ctrl_c_leaves_the_icon(spawned, sig):
    port = free_port()
    proc = foreground_server(spawned, port)
    pid = icon_up()
    proc.send_signal(sig)
    proc.wait(timeout=30)
    assert lock_free()
    assert alive(pid) and not icon_lock_free() and machine.read_menubar() == {"pid": pid}


def test_a_failing_icon_end_doesnt_block_the_shutdown(spawned, monkeypatch, capsys):
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: setattr(app.state, "stopping", True))
    monkeypatch.setattr(cli, "_end_menubar", lambda: (_ for _ in ()).throw(OSError("boom")))
    assert cli.main(["serve", "--foreground", "--no-menubar", "--port", str(free_port())]) == 0
    assert "factory: warning: couldn't end the menu bar icon: boom" in capsys.readouterr().err
    assert lock_free()


# ---- the hub ------------------------------------------------------------------------


async def test_hub_follows_the_list(sandbox, tmp_path, fakes):
    machine.add(sandbox.repo)
    broken = another_repo(tmp_path / "elsewhere", "broken", config="this is not toml [")
    machine.add(broken)

    hub = Hub()
    events, unsubscribe = hub.bus.subscribe(lambda e: e["type"] == "hub")
    await hub.start()
    try:
        assert list(hub.factories) == ["repo"] and hub.get("repo").name == "repo"
        snapshot = hub.snapshot()
        assert [(r["name"], r["state"] is not None) for r in snapshot["repos"]] == [("repo", True), ("broken", False)]
        assert snapshot["repos"][0]["state"]["name"] == "repo" and "config.toml" in snapshot["repos"][1]["error"]
        assert events.get_nowait()["hub"]["repos"][0]["name"] == "repo"

        # Fixing a broken repository and removing one are both picked up without a restart.
        (broken / "factory" / "config.toml").write_text(CONFIG.format(auto_merge="false", token_file=tmp_path / "x"))
        machine.remove("repo")
        await hub.sync()
        assert list(hub.factories) == ["broken"] and hub.errors == {}
        assert [r["name"] for r in events.get_nowait()["hub"]["repos"]] == ["broken"]
    finally:
        unsubscribe()
        await hub.stop()


async def test_every_event_says_which_repository_it_is_about(sandbox):
    sandbox.add_issue(1, "Add a feature file")
    f = sandbox.factory()
    hub = Hub.of(f)
    everything, stop_all = hub.bus.subscribe()
    own, stop_own = f.bus.subscribe(lambda e: e["type"] == "job")
    await f.run_issue(1)
    await settle(f)
    stop_all()
    stop_own()
    seen = [everything.get_nowait() for _ in range(everything.qsize())]
    assert seen and {e["repo"] for e in seen} == {"repo"}
    assert {"job", "run", "log"} <= {e["type"] for e in seen}
    assert own.qsize() > 0  # a factory's own subscribers still hear it


def test_ping_says_the_servers_commit(sandbox, monkeypatch):
    commit = "c0ffee" + "0" * 34
    for found, said in ((revision.Revision(commit, sandbox.repo, None), commit), (revision.Revision(), None)):
        monkeypatch.setattr(revision, "running", lambda found=found: found)
        with TestClient(create_app(sandbox.factory()), base_url="http://localhost:8765") as client:
            assert client.get("/api/ping").json() == {"app": "software-factory", "version": __version__,
                                                      "commit": said, "vscode_extension": vsix.fingerprint(EXTENSION)}


def test_ping_reports_the_extension_fingerprint_from_disk(sandbox, tmp_path, monkeypatch):
    copy = tmp_path / "ext"
    shutil.copytree(EXTENSION, copy)
    monkeypatch.setattr(vsix, "source_dir", lambda package_dir=None: copy)
    with TestClient(create_app(sandbox.factory()), base_url="http://localhost:8765") as client:
        first = client.get("/api/ping").json()["vscode_extension"]
        assert first == vsix.fingerprint(copy) == vsix.fingerprint(EXTENSION)
        assert client.get("/api/ping").json()["vscode_extension"] == first
        (copy / "lib" / "cli.js").write_text((copy / "lib" / "cli.js").read_text() + "// changed\n")
        second = client.get("/api/ping").json()["vscode_extension"]
        assert second != first and second == vsix.fingerprint(copy)
        monkeypatch.setattr(vsix, "source_dir", lambda package_dir=None: None)
        assert client.get("/api/ping").json()["vscode_extension"] is None


def test_api_is_per_repository(sandbox):
    sandbox.add_issue(1, "Add a feature file")
    app = create_app(sandbox.factory())
    with TestClient(app, base_url="http://localhost:8765") as client:
        assert client.get("/api/ping").json()["app"] == "software-factory"
        machine_state = client.get("/api/state").json()
        assert [r["name"] for r in machine_state["repos"]] == ["repo"]
        assert machine_state["repos"][0]["state"]["jobs"] == [] and machine_state["repos"][0]["error"] is None
        assert client.get("/api/repos/repo/state").json()["name"] == "repo"
        r = client.get("/api/repos/nope/state")
        assert r.status_code == 404 and "no repository named nope" in r.json()["error"]
        assert client.post("/api/repos/nope/queue/auto", json={"on": True}).status_code == 404
        r = client.get("/api/repos/nope/pipeline")
        assert r.status_code == 404 and "no repository named nope" in r.json()["error"]
        assert client.get("/api/jobs/x").status_code == 404  # the old, repository-less addresses are gone
        assert client.post("/api/repos/sync", json={}).json() == machine_state


class Page:
    """Stands in for a browser's request on the event stream: connected until told otherwise."""

    def __init__(self) -> None:
        self.gone = False

    async def is_disconnected(self) -> bool:
        return self.gone


async def test_a_notifying_page_is_counted_while_it_is_connected(sandbox, monkeypatch):
    monkeypatch.setattr(server, "PAGE_PING", 0.05)
    hub = Hub.of(sandbox.factory())
    app = create_app(hub)
    events = next(r.endpoint for r in app.routes if getattr(r, "path", None) == "/api/events")

    async def connect(notify: int) -> tuple[Page, object, dict]:
        page = Page()
        stream = (await events(page, notify=notify)).body_iterator
        first = await anext(stream)
        return page, stream, json.loads(first.removeprefix("data: "))

    page, stream, first = await connect(1)
    assert first["type"] == "hub" and [r["name"] for r in first["hub"]["repos"]] == ["repo"]
    assert hub.pages == 1
    quiet, quiet_stream, _ = await connect(0)
    assert hub.pages == 1  # a page that doesn't notify doesn't keep the server quiet

    hub.bus.publish({"type": "notice", "level": "info", "text": "hello", "repo": "repo"})
    assert json.loads((await anext(stream)).removeprefix("data: "))["text"] == "hello"

    page.gone = quiet.gone = True
    assert [chunk async for chunk in stream] in ([], [": ping\n\n"])  # it ends at the next keep-alive
    assert hub.pages == 0
    async for _ in quiet_stream:
        pass
    assert hub.pages == 0 and not hub.bus._subs


# ---- settings view -------------------------------------------------------------------

LOCAL = {"base_url": "http://localhost:8765", "client": ("127.0.0.1", 50000)}  # a request from this computer


def test_settings_writer_keeps_unknown_tables(machine_home):
    config = machine_home / "config.toml"
    config.write_text(
        '# my settings\n'
        '[server]\nport = 1  # for tests\nhost = "127.0.0.1"\nproxy = "kept"\n\n'
        '[tailnet]\nname = "box"\nwhen = 2026-01-02T03:04:05Z\n'
        'quote = "she said \\"hi\\"\\nline two, naïve ☃ \\\\ \\u0001"\nweights = [1.5, inf, -2]\n'
        'inline = {a = 1, "b c" = [true, {d = "e"}]}\n\n'
        '[a.b]\nc = 3\n\n[[arr]]\nx = 1\n[arr.sub]\ny = 2\n\n[[arr]]\nx = 2\n')
    before = tomllib.loads(config.read_text())
    assert machine.save_settings({"port": 9000})["server"]["port"] == 9000
    written = config.read_text()
    after = tomllib.loads(written)
    before["server"]["port"] = 9000
    assert after == before and list(after) == ["server", "tailnet", "a", "arr"]
    assert "#" not in written  # comments aren't kept

    # Tables that aren't there yet are added at the end.
    machine.save_settings({"native": False})
    assert list(tomllib.loads(config.read_text())) == ["server", "tailnet", "a", "arr", "notify"]
    assert machine.settings()["notify"]["native"] is False


def test_saving_settings_keeps_tailnet_users(sandbox, machine_home):
    config = machine_home / "config.toml"
    config.write_text('[server]\nport = 1\ntailnet_users = ["Alice@example.com", "bob@example.com"]\n')
    app = create_app(sandbox.factory())
    with TestClient(app, **LOCAL) as client:
        assert "tailnet_users" not in client.get("/api/settings").json()["settings"]["server"]
        assert client.post("/api/settings", json={"port": 9000}).status_code == 200
        assert client.post("/api/settings", json={"native": False}).status_code == 200
        r = client.post("/api/settings", json={"tailnet_users": ["mallory@example.com"]})
        assert r.status_code == 409 and "tailnet_users" in r.json()["error"]  # not one of the page's settings
    assert tomllib.loads(config.read_text())["server"] == {
        "port": 9000, "tailnet_users": ["Alice@example.com", "bob@example.com"]}
    assert machine.tailnet_users() == ("alice@example.com", "bob@example.com")


def test_bad_settings_are_refused_and_nothing_is_written(sandbox, machine_home):
    config = machine_home / "config.toml"
    app = create_app(sandbox.factory())
    with TestClient(app, **LOCAL) as client:
        for body in ({"port": 0}, {"port": 65536}, {"port": "8765"}, {"port": True}, {"host": ""}, {"host": "a b"},
                     {"native": "yes"}, {"colour": 1}, {}, {"port": 9000, "bogus": 1}, [1]):
            before, mtime = config.read_bytes(), config.stat().st_mtime_ns
            r = client.post("/api/settings", json=body)
            assert r.status_code == 409, body
            assert config.read_bytes() == before and config.stat().st_mtime_ns == mtime, body
            named = [k for k in ("port", "host", "native", "colour", "bogus") if k in body] if isinstance(body, dict) else []
            assert all(k in r.json()["error"] for k in named[-1:]), (body, r.json())
        assert client.post("/api/settings", json={"port": 9000, "host": "::1"}).status_code == 200
        assert machine.settings()["server"] == {"host": "::1", "port": 9000}


def test_settings_refuse_to_overwrite_a_broken_file(sandbox, machine_home):
    config = machine_home / "config.toml"
    config.write_text("[server\nport = ")
    before = config.read_bytes()
    app = create_app(sandbox.factory())
    with TestClient(app, **LOCAL) as client:
        r = client.post("/api/settings", json={"port": 9000})
        assert r.status_code == 409 and "config.toml" in r.json()["error"]
        assert client.get("/api/settings").status_code == 409
    assert config.read_bytes() == before


def test_settings_page_refuses_an_empty_port_before_sending():
    js = STATIC.joinpath("app.js").read_text()
    body = js[js.index("function saveSettings("):]
    body = body[:min(i for i in (body.find("\nfunction ", 1), body.find("\n// ----")) if i != -1)]
    # An empty or non-numeric port is refused on the page, before the change check and the host confirmation.
    message = "Enter a port number from 1 to 65535."
    assert message in body
    assert body.index(message) < body.index("Nothing changed.") and body.index(message) < body.index("ask(")
    assert '$("set-port").focus()' in body


def test_settings_and_repos_are_written_only_from_this_machine(sandbox, machine_home, monkeypatch):
    config, listed = machine_home / "config.toml", machine_home / "repos.json"
    app = create_app(sandbox.factory())
    app.state.allow_remote = True
    writes = [("/api/settings", {"port": 9000}), ("/api/repos", {"path": str(sandbox.repo)}),
              ("/api/repos/remove", {"name": "repo"}), ("/api/shutdown", {})]
    exits = []
    monkeypatch.setattr(server, "request_exit", lambda: exits.append(1))
    machine.add(sandbox.repo)
    files = (config.read_bytes(), listed.read_bytes())
    for base_url, peer in (("http://192.168.1.5:8765", "127.0.0.1"), ("http://localhost:8765", "192.168.1.5"),
                           ("http://localhost:8765", "testclient")):
        with TestClient(app, base_url=base_url, client=(peer, 50000)) as client:
            for path, body in writes:
                r = client.post(path, json=body)
                assert r.status_code == 403, (base_url, peer, path)
                assert r.json() == {"error": "Settings can only be changed from the computer the factory server runs on."}
            assert client.get("/api/settings").json()["writable"] is False  # but it may read them
        assert (config.read_bytes(), listed.read_bytes()) == files
        assert exits == [] and app.state.stopping is False  # a refused shutdown never starts one
    with TestClient(app, **LOCAL) as client:
        assert client.get("/api/settings").json()["writable"] is True
        assert client.post("/api/settings", json={"port": 9000}).status_code == 200
    with TestClient(app, base_url="http://[::1]:8765", client=("::ffff:127.0.0.1", 50000)) as client:
        assert client.post("/api/repos/remove", json={"name": "repo"}).status_code == 200
    assert machine.repos() == []


def test_settings_and_repos_are_read_only_while_shared_on_the_tailnet(sandbox, machine_home, monkeypatch):
    """`tailscale serve` forwards from this machine, so a tailnet request has a loopback peer and any Host it likes."""
    config, listed = machine_home / "config.toml", machine_home / "repos.json"
    app = create_app(sandbox.factory())
    name = "mac.tail1234.ts.net"
    writes = [("/api/settings", {"port": 9000}), ("/api/repos", {"path": str(sandbox.repo)}),
              ("/api/repos/remove", {"name": "repo"}), ("/api/shutdown", {})]
    exits = []
    monkeypatch.setattr(server, "request_exit", lambda: exits.append(1))
    machine.add(sandbox.repo)
    files = (config.read_bytes(), listed.read_bytes())
    with TestClient(app, **LOCAL) as client:
        assert client.get("/api/settings").json()["tailnet"] is False
        app.state.tailnet_host = name
        # Through the proxy as itself, through the proxy claiming to be localhost, and from this machine's own page.
        for headers in ({"host": name, "origin": f"https://{name}"}, {"host": "localhost:8765"}, {}):
            for path, body in writes:
                r = client.post(path, json=body, headers=headers)
                assert r.status_code == 403, (headers, path)
                assert r.json() == {"error": server.NOT_WHILE_SHARED}
            view = client.get("/api/settings", headers=headers).json()
            assert view["writable"] is False and view["tailnet"] is True
            # everything else the page does still works
            assert client.post("/api/repos/repo/queue/refresh", json={}, headers=headers).status_code == 200
        assert (config.read_bytes(), listed.read_bytes()) == files
        # A `tailscale serve` that hasn't started sharing yet locks them too, though the name isn't answered.
        app.state.tailnet_host, app.state.tailnet_locked = None, True
        for path, body in writes:
            r = client.post(path, json=body)
            assert r.status_code == 403 and r.json() == {"error": server.NOT_WHILE_SHARED}, path
        view = client.get("/api/settings").json()
        assert view["writable"] is False and view["tailnet"] is True
        assert (config.read_bytes(), listed.read_bytes()) == files
        assert exits == [] and app.state.stopping is False  # a refused shutdown never starts one
        app.state.tailnet_locked = False
        assert client.get("/api/settings").json()["writable"] is True
        assert client.post("/api/settings", json={"port": 9000}).status_code == 200


def test_shutdown_answers_202_once(sandbox, machine_home, monkeypatch):
    exits = []
    monkeypatch.setattr(server, "request_exit", lambda: exits.append(1))
    app = create_app(sandbox.factory())
    with TestClient(app, **LOCAL) as client:
        assert app.state.stopping is False
        for _ in range(2):  # a second request while stopping is harmless
            r = client.post("/api/shutdown", json={})
            assert r.status_code == 202 and r.json() == {"stopping": True}
        assert exits == [1] and app.state.stopping is True


def test_shutdown_needs_json_from_the_page(sandbox, machine_home, monkeypatch):
    exits = []
    monkeypatch.setattr(server, "request_exit", lambda: exits.append(1))
    app = create_app(sandbox.factory())
    with TestClient(app, **LOCAL) as client:
        assert client.post("/api/shutdown", content=b"{}", headers={"content-type": "text/plain"}).status_code == 415
        assert client.post("/api/shutdown", json={}, headers={"origin": "http://evil.example"}).status_code == 403
    assert exits == [] and app.state.stopping is False


def test_settings_never_send_the_token(sandbox, machine_home):
    (machine_home / "oauth-token").write_text(TOKEN)
    app = create_app(sandbox.factory())
    with TestClient(app, **LOCAL) as client:
        shown = client.get("/api/settings")
        assert shown.json()["token_saved"] is True and shown.json()["home"] == str(machine_home)
        bodies = [shown, client.post("/api/settings", json={"native": True}),
                  client.post("/api/repos", json={"path": str(sandbox.repo)}), client.get("/api/state")]
        assert all(r.status_code == 200 for r in bodies)
        assert not any(TOKEN in r.text for r in bodies)
        (machine_home / "oauth-token").unlink()
        assert client.get("/api/settings").json()["token_saved"] is False


def test_repositories_are_added_and_removed_from_the_page(sandbox, tmp_path, machine_home, fakes, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    listed = machine_home / "repos.json"
    with TestClient(create_app(Hub()), **LOCAL) as client:
        r = client.post("/api/repos", json={"path": str(sandbox.repo)})
        assert r.status_code == 200 and (r.json()["name"], r.json()["added"]) == ("repo", True)
        [entry] = r.json()["repos"]
        assert entry["name"] == "repo" and entry["state"] is not None and entry["error"] is None
        r = client.post("/api/repos", json={"path": str(sandbox.repo)})
        assert r.status_code == 200 and r.json()["added"] is False

        bare = tmp_path / "bare"
        bare.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=bare, check=True)
        with pytest.raises(ConfigError) as refused:
            machine.add(bare)
        before = listed.read_bytes()
        for path, error in (("repo", "isn't an absolute path"), (str(tmp_path / "missing"), "isn't a folder"),
                            (str(bare), str(refused.value)), ("  ", "give the repository's path")):
            r = client.post("/api/repos", json={"path": path})
            assert r.status_code == 409 and error in r.json()["error"], path
        assert "factory init" in str(refused.value) and listed.read_bytes() == before

        for name in ("nope", str(sandbox.repo)):  # only a name on the list will do, never a path
            r = client.post("/api/repos/remove", json={"name": name})
            assert r.status_code == 404 and "no repository named" in r.json()["error"]
        r = client.post("/api/repos/remove", json={"name": "repo"})
        assert r.status_code == 200 and r.json()["repos"] == [] and r.json()["name"] == "repo"
        assert machine.repos() == [] and (sandbox.repo / "factory" / "config.toml").exists()


def test_removing_a_repository_with_running_jobs_waits(sandbox, machine_home, fakes):
    machine.add(sandbox.repo)
    hub = Hub()
    with TestClient(create_app(hub), **LOCAL) as client:
        factory = hub.get("repo")
        factory.tasks["fake-job"] = object()
        try:
            r = client.post("/api/repos/remove", json={"name": "repo"})
        finally:
            factory.tasks.pop("fake-job")
        assert r.status_code == 200
        [entry] = r.json()["repos"]
        assert entry["name"] == "repo" and "still has jobs running" in entry["error"]
        assert machine.repos() == []


def test_native_notifications_follow_the_setting_at_once(sandbox, machine_home):
    hub = Hub.of(sandbox.factory())
    with TestClient(create_app(hub), **LOCAL) as client:
        assert hub.notifier.enabled is True
        r = client.post("/api/settings", json={"native": False})
        assert r.status_code == 200 and r.json()["settings"]["notify"]["native"] == {
            "value": False, "default": True, "flag": None}
        assert hub.notifier.enabled is False
        assert r.json()["settings"]["server"]["port"] == {"value": 1, "default": 8765, "flag": None}


# ---- installable ---------------------------------------------------------------------


def test_the_page_can_be_installed_as_an_app(sandbox):
    app = create_app(sandbox.factory())
    with TestClient(app, base_url="http://localhost:8765") as client:
        r = client.get("/manifest.webmanifest")
        assert r.status_code == 200 and r.headers["content-type"].startswith("application/manifest+json")
        manifest = r.json()
        assert manifest["display"] == "standalone" and manifest["start_url"] == "/" and manifest["scope"] == "/"
        sizes = {i["sizes"] for i in manifest["icons"]}
        assert {"192x192", "512x512"} <= sizes and any(i["purpose"] == "maskable" for i in manifest["icons"])
        for icon in manifest["icons"]:
            png = client.get(icon["src"])
            assert png.status_code == 200 and png.content.startswith(b"\x89PNG")
            width = int.from_bytes(png.content[16:20], "big")
            assert icon["sizes"] == f"{width}x{width}"

        index = client.get("/").text
        assert '<link rel="manifest" href="/manifest.webmanifest">' in index

        sw = client.get("/sw.js")  # from the root, so its scope is the whole site
        assert sw.status_code == 200 and "javascript" in sw.headers["content-type"]
        assert sw.headers["cache-control"] == "no-cache"
        assert 'const OFFLINE = "/static/offline.html";' in sw.text and '"navigate"' in sw.text

        offline = client.get("/static/offline.html")
        assert offline.status_code == 200
        assert "The factory isn't running" in offline.text and "<code id=\"cmd\">factory serve</code>" in offline.text
        # Shown from the cache while the server is down, so it must not need anything else from the server.
        assert "<link" not in offline.text and "src=" not in offline.text and "/api/ping" in offline.text


def test_only_the_page_and_vscode_may_frame_it(sandbox):
    app = create_app(sandbox.factory())
    with TestClient(app, **LOCAL) as client:
        for path in ("/", "/api/settings", "/static/app.js"):
            r = client.get(path)
            assert r.status_code == 200, path
            assert r.headers["content-security-policy"] == "frame-ancestors 'self' vscode-webview: vscode-file:", path
            assert "x-frame-options" not in r.headers, path


def _png_pixels(data: bytes) -> tuple[int, list[bytes]]:
    """The width and the RGBA rows of a PNG as make_icons.py writes it: 8-bit RGBA, no row filters."""
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    pos, idat, width = 8, b"", 0
    while pos < len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        if kind == b"IHDR":
            width, height, depth, colour = struct.unpack(">IIBB", body[:10])
            assert (depth, colour) == (8, 6)
        elif kind == b"IDAT":
            idat += body
        pos += 12 + length
    raw = zlib.decompress(idat)
    stride = 1 + 4 * width
    assert len(raw) == stride * height
    rows = []
    for j in range(height):
        assert raw[j * stride] == 0
        rows.append(raw[j * stride + 1:(j + 1) * stride])
    return width, rows


def test_the_app_icons_are_drawn_large_and_match_the_script(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, str(repo / "scripts/make_icons.py"), str(tmp_path)], check=True,
                   capture_output=True)
    for name in ("icon-192.png", "icon-512.png", "icon-maskable-512.png", "apple-touch-icon.png"):
        width, rows = _png_pixels((tmp_path / name).read_bytes())
        assert (width, rows) == _png_pixels(STATIC.joinpath("icons", name).read_bytes()), f"{name}: run make_icons.py"
        # Drawing pixels: anything not transparent and not the tile's blue (its antialiased corners keep the blue).
        drawn = [(i, j) for j, row in enumerate(rows) for i in range(width)
                 if row[4 * i + 3] and tuple(row[4 * i:4 * i + 3]) != (30, 64, 175)]
        xs, ys = [i for i, _ in drawn], [j for _, j in drawn]
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        across = (x1 - x0 + 1) / width
        if name == "icon-maskable-512.png":  # a little smaller, so that the braces' bends stay in the safe circle
            assert 0.76 <= across <= 0.79, (name, across)
            farthest = max(((i + 0.5 - width / 2) ** 2 + (j + 0.5 - width / 2) ** 2) ** 0.5 for i, j in drawn)
            assert farthest / width <= 0.40, (name, farthest / width)
        else:
            assert 0.78 <= across <= 0.82, (name, across)
            margins = (x0 / width, (width - 1 - x1) / width, y0 / width, (width - 1 - y1) / width)
            assert min(margins) >= 0.09, (name, margins)


def test_page_keeps_every_view_and_call_inside_a_repository():
    js = STATIC.joinpath("app.js").read_text()
    # Calls about jobs, issues, follow-ups and the queue go through repoPath(); only the machine's routes are spelled out.
    assert set(re.findall(r'[`"](/api/[a-z/]*)', js)) == {
        "/api/repos/", "/api/repos/sync", "/api/events", "/api/repos", "/api/repos/remove", "/api/settings",
        "/api/shutdown"}
    # The dependency graph, pipeline, usage, tests and feedback are views of one repository, like its board and
    # its jobs; the old denials address still matches, and opens the feedback view.
    assert "`^#/r/([^/]+)(?:/(job)/([^/]+)|/(${NAMED_VIEWS}))?$`" in js
    assert 'graph: { label: "Graph", rest: "/graph"' in js and 'usage: { label: "Usage", rest: "/usage"' in js
    assert 'pipeline: { label: "Pipeline", rest: "/pipeline"' in js
    assert 'tests: { label: "Tests", rest: "/tests"' in js
    assert 'feedback: { label: "Feedback", rest: "/feedback"' in js and '"denials"].join("|")' in js
    assert "S.deps = r ? r.deps : NO_DEPS;" in js
    assert not re.search(r'[`"]#/(job|graph|pipeline|usage|tests|feedback|denials)', js)
    # The repository tabs and the Board | Graph | Pipeline | Usage | Tests | Feedback tabs share the bar under the top bar.
    index = STATIC.joinpath("index.html").read_text()
    bar = index[index.index('<div class="subbar"'):]
    bar = bar[:bar.index("</div>")]
    views = ("board", "graph", "pipeline", "usage", "tests", "feedback")
    assert 'id="repos"' in bar and all(f'data-view="{v}"' in bar for v in views)
    # The machine's Settings view is opened from the top bar, not from among one repository's views.
    top = index[index.index('<header class="topbar"'):index.index("</header>")]
    assert 'href="#/settings"' in top and "#/settings" not in bar


def test_settings_selects_no_repository_tab():
    js = STATIC.joinpath("app.js").read_text()
    body = js[js.index("function renderRepos("):]
    body = body[:body.index("\n}\n")]
    # Settings is the machine's, so no tab is marked as the current page, on entry and on every hub re-render.
    assert 'const selected = S.view === "settings" ? null : S.repo;' in body
    assert 'name === selected ? " active" : ""' in body and '"aria-current": name === selected ? "page" : null' in body
    assert "name === S.repo" not in body
    route = js[js.index("function route("):]
    settings = route[route.index('if (location.hash === "#/settings")'):]
    settings = settings[:settings.index("return;")]
    assert settings.index('S.view = document.body.dataset.view = "settings"') < settings.index("renderRepos();")


def test_embedded_repo_switcher_is_a_select():
    js = STATIC.joinpath("app.js").read_text()
    body = js[js.index("function renderRepos("):]
    body = body[:body.index("\n}\n")]
    assert "if (EMBED) {" in body
    assert 'renderRepoSelect(repoPicker(S.order, S.repos, S.repo, recall("factory.repo")))' in body
    select = js[js.index("function renderRepoSelect("):]
    select = select[:select.index("\n}\n")]
    # One long-lived select: re-renders don't close an open list. Repository names are untrusted text.
    assert "innerHTML" not in select
    assert 'h("select", { id: "repo-select", "aria-label": "Repository"' in select
    assert "if (repoSelect.parentNode !== $(\"repos\")) fill($(\"repos\"), repoSelect);" in select


def test_page_script_registers_the_worker_and_notifies():
    js = STATIC.joinpath("app.js").read_text()
    assert 'navigator.serviceWorker.register("/sw.js")' in js
    assert "new Notification(" in js and "Notification.requestPermission()" in js
    assert '`/api/events${notifying() ? "?notify=1" : ""}`' in js
    assert "innerHTML" not in js  # repository names, titles and errors are untrusted text
    # The page and the server decide "this job needs you" by the same rule, with the same words.
    waiting = [{"stage": "needs-info"}, {"stage": "needs-human"}, {"stage": "approved", "pr": 7},
               {"stage": "build", "error": "boom"}]
    for job in waiting:
        reason = notify.needs_you(job)
        assert reason and reason.replace("PR #7", "PR #${job.pr}") in js
    assert notify.needs_you({"stage": "cancelled"}) is None and notify.needs_you({"stage": "build"}) is None
    # set aside until another job merges: it waits for that job, not for a person
    assert notify.needs_you({"stage": "approved", "pr": 7, "merge_after": 3}) is None


# ---- notifications -------------------------------------------------------------------


async def escalated(sandbox, number: int, hub_of=None):
    """A job that runs to needs-human, on a factory wrapped in a hub whose notifier records what it sends."""
    sandbox.add_issue(number, "Needs a decision")
    sandbox.scenario(approver=[{"decision": "ESCALATE", "for_human": "?"}])
    f = sandbox.factory()
    hub = Hub.of(f)
    hub.url = "http://localhost:8765/"
    sent: list[tuple[str, str, str]] = []
    hub.notifier.send = lambda *note: sent.append(note)
    return f, hub, sent


async def drain() -> None:
    await asyncio.sleep(0.1)  # let the notifier read what the job just published


async def test_server_notifies_when_no_page_is_connected(sandbox):
    f, hub, sent = await escalated(sandbox, 60)
    hub.notifier.start()
    job = await f.run_issue(60)
    await settle(f)
    await drain()
    assert job["stage"] == "needs-human"
    assert sent == [("Software factory · repo", "#60 Needs a decision: Needs your decision",
                     f"http://localhost:8765/#/r/repo/job/{job['id']}")]

    # Feedback takes it out of waiting; coming back to needs-human is news again.
    await f.feedback(job["id"], "Do it this way.")
    await settle(f)
    await drain()
    assert job["stage"] == "needs-human" and len(sent) == 2
    await hub.notifier.stop()


@pytest.mark.extended
async def test_server_stays_quiet_while_a_page_notifies(sandbox):
    f, hub, sent = await escalated(sandbox, 61)
    hub.pages = 1
    hub.notifier.start()
    job = await f.run_issue(61)
    await settle(f)
    await drain()
    assert job["stage"] == "needs-human" and sent == []
    await hub.notifier.stop()


@pytest.mark.extended
async def test_what_was_already_waiting_is_not_announced_again(sandbox):
    f, hub, sent = await escalated(sandbox, 62)
    job = await f.run_issue(62)
    await settle(f)
    assert job["stage"] == "needs-human"
    hub.notifier.start()  # as after a server restart
    f.save(job)
    await drain()
    assert sent == []
    hub.notifier.enabled = False  # [notify] native = false
    job["error"], job["stage"] = "boom", "build"
    f.save(job)
    await drain()
    assert sent == []
    await hub.notifier.stop()


@pytest.mark.extended
async def test_the_notification_command_gets_text_only_as_arguments(sandbox, tmp_path, monkeypatch):
    # The recording stand-in from conftest is what $FACTORY_NOTIFY points at.
    sandbox.add_issue(63, 'Title with "quotes" and $(a command)\nand a second line')
    sandbox.scenario(approver=[{"decision": "ESCALATE", "for_human": "?"}])
    f = sandbox.factory()
    hub = Hub.of(f)
    hub.notifier.start()
    job = await f.run_issue(63)
    await settle(f)
    log = tmp_path / "notifications.jsonl"
    for _ in range(100):
        if log.exists():
            break
        await asyncio.sleep(0.05)
    title, body, url = json.loads(log.read_text().splitlines()[0])
    assert title == "Software factory · repo" and url.endswith(f"#/r/repo/job/{job['id']}")
    assert body == '#63 Title with "quotes" and $(a command) and a second line: Needs your decision'
    await hub.notifier.stop()

    monkeypatch.delenv("FACTORY_NOTIFY")
    monkeypatch.setattr(notify.sys, "platform", "darwin")
    monkeypatch.setattr(notify.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "osascript" else None)
    cmd = notify.command("T", 'B"; do shell script "x', "http://localhost:8765/")
    assert cmd[0] == "/usr/bin/osascript" and cmd[-2:] == ["T", 'B"; do shell script "x']
    assert not any("do shell script" in part for part in cmd[:-2])  # the text is never part of the script
    monkeypatch.setattr(notify.shutil, "which", lambda name: f"/opt/{name}")
    assert notify.command("T", "B", "http://x/")[:6] == ["/opt/terminal-notifier", "-title", "T", "-message", "B", "-open"]
    monkeypatch.setattr(notify.sys, "platform", "linux")
    assert notify.command("T", "B", "http://x/") is None


# ---- `factory queue-pr`: pull requests made outside the factory, in its merge queue -------------------------


def test_queueing_an_outside_pr_needs_the_local_token_even_while_shared(sandbox):
    n = sandbox.add_outside_pr("hand-made", "hand.txt", "x\n")
    sandbox.set_ci("pass", ci_pending=10_000)  # it stays in the queue, waiting for its checks
    app = create_app(sandbox.factory())
    path = "/api/repos/repo/outside-prs"
    with TestClient(app, **LOCAL) as client:
        r = client.post(path, json={"pr": n})  # from this computer, but without the token: refused
        assert r.status_code == 403 and "factory queue-pr" in r.json()["error"]
        r = client.post(path, json={"pr": n}, headers={machine.LOCAL_TOKEN_HEADER: "a-guess"})
        assert r.status_code == 403
        token = machine.local_token()
        assert machine.local_token() == token  # made once, then read
        assert (machine.home() / "local-token").stat().st_mode & 0o777 == 0o600
        with_token = {machine.LOCAL_TOKEN_HEADER: token}
        for body in ({}, {"pr": str(n)}, {"pr": True}, {"pr": 0}, [n]):
            assert client.post(path, json=body, headers=with_token).status_code == 409, body
        app.state.tailnet_host, app.state.tailnet_locked = None, True  # shared: no request counts as local now
        r = client.post(path, json={"pr": n}, headers=with_token)
        assert r.status_code == 200 and r.json()["status"] == "queued" and r.json()["kind"] == "outside"
        assert client.get(f"{path}/{n}").json()["status"] in ("queued", "merging")
        assert [e["pr"] for e in client.get("/api/repos/repo/state").json()["outside"]] == [n]
        r = client.post(f"{path}/{n}/remove", json={})  # the page takes it out, as it can cancel a job
        assert r.status_code == 200 and r.json()["status"] == "removed"
        assert client.get(f"{path}/{n}").json()["status"] == "removed"
        app.state.tailnet_locked = False


def test_factory_queue_pr_waits_until_the_pr_merges_or_needs_you(sandbox, monkeypatch, capsys):
    good = sandbox.add_outside_pr("good", "good.txt", "x\n")
    clash = sandbox.add_outside_pr("clash", "README.md", "mine\n")
    sandbox.advance_base("README.md", "theirs\n")
    sandbox.set_ci("pass")
    monkeypatch.chdir(sandbox.repo)
    assert cli.main(["add"]) == 0
    monkeypatch.setenv("FACTORY_QUEUE_POLL", "0.05")
    app = create_app(sandbox.factory())
    with TestClient(app, **LOCAL) as client:
        def call(port, method, path, body=None, *, token=None):
            headers = {machine.LOCAL_TOKEN_HEADER: token} if token else {}
            r = client.request(method, path, headers=headers, json=None if method == "GET" else (body or {}))
            return r.status_code, r.json()

        monkeypatch.setattr(cli, "_call", call)
        monkeypatch.setattr(cli, "running_server", lambda port: {"app": "software-factory"})
        capsys.readouterr()
        assert cli.main(["queue-pr", str(good), "--wait"]) == 0
        out = capsys.readouterr().out
        assert f"PR #{good} is in repo's merge queue" in out and f"Merged PR #{good}." in out
        assert cli.main(["queue-pr", str(good)]) == 1 and "already merged" in capsys.readouterr().err

        assert cli.main(["queue-pr", str(clash), "--wait"]) == 1
        assert f"PR #{clash} needs you" in capsys.readouterr().err
        assert cli.main(["queue-pr", str(clash), "--remove"]) == 0
        assert f"Took PR #{clash} out" in capsys.readouterr().out

    monkeypatch.setattr(cli, "running_server", lambda port: None)
    assert cli.main(["queue-pr", str(clash)]) == 2 and "no factory server" in capsys.readouterr().err
