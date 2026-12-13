"""One server per machine: the list of repositories, the hub, what makes the page installable, notifications."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from importlib import resources
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import CONFIG, FAKE_BIN, settle
from software_factory import cli, machine, notify, server
from software_factory.config import ConfigError
from software_factory.hub import Hub
from software_factory.server import create_app

STATIC = resources.files("software_factory").joinpath("static")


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
    # git must not find a repository above tmp_path (the temp folder can sit inside one, as in a factory sandbox)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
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


def test_serve_lists_the_repository_it_starts_in(sandbox, monkeypatch, capsys):
    started = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: started.append((app, kwargs)))
    monkeypatch.chdir(sandbox.repo)
    assert cli.main(["serve", "--port", "8799"]) == 0
    out = capsys.readouterr().out
    assert "Added repo" in out and "http://localhost:8799/" in out and f"serving repo ({sandbox.repo})" in out
    app, kwargs = started[0]
    assert kwargs["port"] == 8799 and kwargs["host"] == "127.0.0.1" and app.state.allow_remote is False
    assert app.state.hub.url == "http://localhost:8799/"

    # A second `factory serve` finds the first one, hands it the list and steps aside.
    asked = []
    monkeypatch.setattr(cli, "running_server", lambda port: {"app": "software-factory"})
    monkeypatch.setattr(cli, "_local", lambda port, path, post=False: asked.append((port, path, post)) or {})
    assert cli.main(["serve", "--port", "8799"]) == 0
    assert "already running" in capsys.readouterr().out
    assert asked == [(8799, "/api/repos/sync", True)] and len(started) == 1


@pytest.fixture
def tailscale(tmp_path, monkeypatch):
    """The fake `tailscale`; returns (set its mode, read its log or None when it was never called)."""
    log = tmp_path / "tailscale.jsonl"
    monkeypatch.setenv("FACTORY_TAILSCALE", str(FAKE_BIN / "tailscale"))
    monkeypatch.setenv("FAKE_TAILSCALE_LOG", str(log))
    monkeypatch.delenv("FAKE_TAILSCALE", raising=False)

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
    assert cli.main(["serve", "--tailnet"] if from_config else ["serve", "--port", "8799", "--tailnet"]) == 0
    out = capsys.readouterr().out
    assert "  https://mac.tail1234.ts.net/ (on your tailnet)" in out and "  warning: anyone your tailnet" in out
    assert f"http://localhost:{port}/" in out and "not shared" not in out
    host, remote, during = started[0]
    assert host == "mac.tail1234.ts.net" and remote is False
    expected = [["status", "--json"], ["serve", "status", "--json"], ["serve", str(port)]]
    assert during == expected  # still running while the server ran
    assert calls() == expected + [["stopped"]]  # and stopped once it returned


def test_serve_tailnet_leaves_an_existing_serve_alone(sandbox, monkeypatch, capsys, tailscale):
    mode, calls = tailscale
    mode("serving:8799")
    started = serve_capturing(monkeypatch)
    monkeypatch.chdir(sandbox.repo)
    assert cli.main(["serve", "--port", "8799", "--tailnet"]) == 0
    assert "https://mac.tail1234.ts.net/ (on your tailnet)" in capsys.readouterr().out
    assert started[0][0] == "mac.tail1234.ts.net"
    assert calls() == [["status", "--json"], ["serve", "status", "--json"]]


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
    assert cli.main(["serve", "--port", "8799", "--tailnet"]) == 0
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
    assert cli.main(["serve", "--port", "8799"]) == 0
    assert "ts.net" not in capsys.readouterr().out
    assert started == [(None, False, None)] and calls() is None


def test_serve_tailnet_with_a_running_server(sandbox, monkeypatch, capsys, tailscale):
    _, calls = tailscale
    monkeypatch.setattr(cli, "running_server", lambda port: {"app": "software-factory"})
    monkeypatch.setattr(cli, "_local", lambda port, path, post=False: {})
    assert cli.main(["serve", "--port", "8799", "--tailnet"]) == 0
    out = capsys.readouterr().out
    assert "already running" in out and "--tailnet doesn't change the running server" in out
    assert calls() is None


def test_nothing_answers_as_a_factory_on_a_closed_port():
    assert cli.running_server(1) is None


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
        assert client.post("/api/repos/nope/queue/run", json={}).status_code == 404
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


def test_page_keeps_every_view_and_call_inside_a_repository():
    js = STATIC.joinpath("app.js").read_text()
    # Calls about jobs, issues, follow-ups and the queue go through repoPath(); only the machine's routes are spelled out.
    assert set(re.findall(r'[`"](/api/[a-z/]*)', js)) == {"/api/repos/", "/api/repos/sync", "/api/events"}
    # The dependency graph, usage and feedback are views of one repository, like its board and its jobs;
    # the old denials address still matches, and opens the feedback view.
    assert "`^#/r/([^/]+)(?:/(job)/([^/]+)|/(${NAMED_VIEWS}))?$`" in js
    assert 'graph: { label: "Graph", rest: "/graph"' in js and 'usage: { label: "Usage", rest: "/usage"' in js
    assert 'feedback: { label: "Feedback", rest: "/feedback"' in js and '"denials"].join("|")' in js
    assert "S.deps = r ? r.deps : NO_DEPS;" in js
    assert not re.search(r'[`"]#/(job|graph|usage|feedback|denials)', js)
    # The repository tabs and the Board | Graph | Usage | Feedback tabs share the bar under the top bar.
    index = STATIC.joinpath("index.html").read_text()
    bar = index[index.index('<div class="subbar"'):]
    bar = bar[:bar.index("</div>")]
    assert 'id="repos"' in bar and all(f'data-view="{v}"' in bar for v in ("board", "graph", "usage", "feedback"))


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


async def test_server_stays_quiet_while_a_page_notifies(sandbox):
    f, hub, sent = await escalated(sandbox, 61)
    hub.pages = 1
    hub.notifier.start()
    job = await f.run_issue(61)
    await settle(f)
    await drain()
    assert job["stage"] == "needs-human" and sent == []
    await hub.notifier.stop()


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
