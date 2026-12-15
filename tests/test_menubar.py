"""`factory menubar`: the icon and menu worked out from the server's state, following its events, the actions,
and the command's checks. Nothing here imports menubar_app (PyObjC) or opens a port."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from conftest import identify, sh

from software_factory import __version__, cli, machine, menubar, revision
from software_factory.menubar import SEPARATOR, Item, Status
from software_factory.server import create_app


def job(id: str, issue: int = 1, stage: str = "build", active: bool = False, **extra) -> dict:
    return {"id": id, "issue": issue, "title": f"Issue {issue}", "stage": stage, "active": active, "error": None,
            "merge_after": None, "pr": None, "pr_url": None} | extra


def repo(name: str = "repo", jobs=(), issues=(), verdict=None, auto=False, error=None, loaded=True) -> dict:
    state = {"name": name, "jobs": list(jobs), "issues": list(issues), "auto": {"on": auto},
             "base_checks": {"verdict": verdict} if verdict else None} if loaded else None
    return {"name": name, "path": f"/src/{name}", "error": error, "state": state}


def connected(*repos: dict, url: str = "http://localhost:8765/") -> Status:
    return Status(snapshot={"repos": list(repos), "tailnet": None}, url=url, port=8765)


def titles(items: list[Item]) -> list[str]:
    return ["---" if i is SEPARATOR else i.title for i in items]


APPROVED = job("001-a", 1, "approved", pr=11, pr_url="https://github.com/o/r/pull/11")
RUNNING = job("002-b", 2, "build", active=True)


# ---- the icon --------------------------------------------------------------------------

def test_the_icon_says_off_with_no_server():
    icon = menubar.icon(Status())
    assert (icon.off, icon.count, icon.dot, icon.text, icon.label) == (True, 0, None, "off",
                                                                       "Software factory: off")


def test_the_icon_when_idle_and_running():
    icon = menubar.icon(connected(repo(jobs=[job("001-a", stage="merged")])))
    assert (icon.off, icon.count, icon.dot, icon.text, icon.label) == (False, 0, None, "", "Software factory: idle")
    # A job in a running stage between steps isn't running: only `active` counts, as in `factory stop`.
    icon = menubar.icon(connected(repo(jobs=[RUNNING, job("003-c", 3, "review", active=True), job("004-d", 4)])))
    assert (icon.count, icon.dot, icon.text, icon.label) == (2, None, "2", "Software factory: 2 running")


def test_the_icon_when_a_job_needs_you():
    icon = menubar.icon(connected(repo(jobs=[APPROVED])))
    assert (icon.count, icon.dot, icon.text, icon.label) == (0, "amber", "", "Software factory: 1 needs you")
    icon = menubar.icon(connected(repo(jobs=[APPROVED, RUNNING, job("003-c", 3, "needs-human")])))
    assert (icon.count, icon.dot, icon.text) == (1, "amber", "1")
    assert icon.label == "Software factory: 1 running, 2 needs you"


def test_the_icon_shows_problems_in_red_over_amber():
    icon = menubar.icon(connected(repo("myrepo", error="no factory/config.toml", loaded=False)))
    assert (icon.dot, icon.label) == ("red", "Software factory: problem: myrepo couldn't be loaded")
    icon = menubar.icon(connected(repo(verdict="FAIL")))
    assert (icon.dot, icon.label) == ("red", "Software factory: problem: repo's base branch checks fail")
    assert menubar.icon(connected(repo(verdict="PASS"))).dot is None

    icon = menubar.icon(connected(repo("myrepo", error="gone", loaded=False),
                                  repo("otherrepo", jobs=[APPROVED, RUNNING, job("003-c", 3, "review", active=True)],
                                       verdict="FAIL")))
    assert (icon.count, icon.dot, icon.text) == (2, "red", "2")
    assert icon.label == ("Software factory: 2 running, 1 needs you, problem: myrepo couldn't be loaded, "
                          "otherrepo's base branch checks fail")


# ---- the menu --------------------------------------------------------------------------

def test_the_menu_with_one_repository():
    status = connected(repo(jobs=[RUNNING, APPROVED], issues=[{"number": 5, "job": None}, {"number": 6, "job": None}],
                            auto=True))
    items = menubar.menu(status)
    assert titles(items) == [
        "Needs you", "#1 Issue 1 · Approved: PR #11 is ready to merge", "---",
        "Running", "#2 Issue 2 · build", "---",
        "2 queued issue(s)", "---",
        "Auto-refresh", "---",
        "Open the board", "Stop server…", "About Software Factory", "---",
        "Quit menu bar icon"]
    by = {i.title: i for i in items}
    assert not by["Needs you"].enabled and not by["Running"].enabled
    assert by["#2 Issue 2 · build"].action == ("open", "http://localhost:8765/#/r/repo/job/002-b")
    assert by["2 queued issue(s)"].action == ("open", "http://localhost:8765/#/r/repo")
    assert by["Auto-refresh"].checked and by["Auto-refresh"].action == ("auto", "repo", False)
    assert by["Open the board"].action == ("open", "http://localhost:8765/#/r/repo")
    assert by["Stop server…"].action == ("stop", 1)
    assert by["Quit menu bar icon"].action == ("quit",)
    sub = by["#1 Issue 1 · Approved: PR #11 is ready to merge"].submenu
    assert [(i.title, i.action) for i in sub] == [
        ("Open job in browser", ("open", "http://localhost:8765/#/r/repo/job/001-a")),
        ("Open PR on GitHub", ("open", "https://github.com/o/r/pull/11")),
        ("Merge PR #11…", ("merge", "repo", "001-a", 11, "#1 Issue 1 in repo"))]


def test_the_menu_with_several_repositories_groups_jobs():
    status = connected(repo("alpha", jobs=[job("002-b", 2, "needs-human"), job("001-a", 1, "spec", active=True)],
                            issues=[{"number": 9, "job": None}], auto=True),
                       repo("beta", jobs=[job("003-c", 3, "needs-info")]),
                       repo("gamma", error="broken", loaded=False))
    items = menubar.menu(status)
    assert titles(items) == [
        "Needs you", "alpha", "#2 Issue 2 · Needs your decision", "beta", "#3 Issue 3 · Intake has a question for the author",
        "---",
        "Running", "alpha", "#1 Issue 1 · spec", "---",
        "alpha: 1 queued issue(s)", "---",
        "Auto-refresh: alpha", "Auto-refresh: beta", "---",
        "Open the board", "Stop server…", "About Software Factory", "---",
        "Quit menu bar icon"]
    by = {i.title: i for i in items}
    assert not by["alpha"].enabled and by["alpha"].action is None
    assert by["Auto-refresh: alpha"].checked and by["Auto-refresh: alpha"].action == ("auto", "alpha", False)
    assert not by["Auto-refresh: beta"].checked and by["Auto-refresh: beta"].action == ("auto", "beta", True)
    assert by["Open the board"].action == ("open", "http://localhost:8765/")
    assert [i.title for i in by["#2 Issue 2 · Needs your decision"].submenu] == ["Open job in browser"]


def test_empty_sections_are_left_out():
    items = menubar.menu(connected(repo(jobs=[job("001-a", stage="merged")], issues=[{"number": 1, "job": None}])))
    # Issue 1 has a job, so the queued line (0) isn't there either.
    assert titles(items) == ["Auto-refresh", "---", "Open the board", "Stop server…", "About Software Factory", "---",
                             "Quit menu bar icon"]
    by = {i.title: i for i in items}
    assert by["Stop server…"].action == ("stop", 0)
    assert by["About Software Factory"].action == ("about",) and by["About Software Factory"].enabled


def test_queued_issues_follow_the_pages_rule():
    state = {"jobs": [job("001-a", 1, "build"), job("002-b", 2, "on-hold")],
             "issues": [{"number": 1, "job": None}, {"number": 2, "job": None}, {"number": 3, "job": "003-c"},
                        {"number": 4, "job": None}]}
    assert menubar.queued_count(state) == 2  # 2 is back in the queue while on hold; 4 is waiting


def test_titles_from_data_are_one_short_line():
    title = "A\nvery\x07 long\ttitle " + "word " * 40
    item = menubar.menu(connected(repo("re\npo", jobs=[job("001-a", 1, "build", active=True, title=title)])))[1]
    assert "\n" not in item.title and "\x07" not in item.title and "\t" not in item.title
    assert item.title.startswith("#1 A very long title word") and item.title.endswith(" · build")
    issue_title = item.title.removeprefix("#1 ").removesuffix(" · build")
    assert len(issue_title) == 50 and issue_title.endswith("…")
    long_reason = menubar._job_title(job("001-a", title="x" * 200), "y" * 200)
    assert len(long_reason) == 90 and long_reason.endswith("…")


def test_merge_only_for_an_approved_job_with_a_pr():
    def merge_items(j: dict) -> list[str]:
        items = menubar.menu(connected(repo(jobs=[j])))
        return [s.title for s in items[1].submenu if s.title.startswith("Merge")] if items[0].title == "Needs you" else []

    assert merge_items(APPROVED) == ["Merge PR #11…"]
    assert merge_items(job("001-a", stage="approved", pr=None, merge_after=None) | {"pr": 0}) == []
    assert merge_items(job("001-a", stage="needs-human", pr=11)) == []


def test_the_menu_with_no_server(machine_home):
    items = menubar.menu(Status())
    assert titles(items) == ["Start server", "Show log", "About Software Factory", "Quit menu bar icon"]
    assert items[0].action == ("start",)
    assert items[2].action == ("about",) and items[2].enabled
    assert items[1].action == ("open_file", str(machine.log_path())) and not items[1].enabled
    machine.log_path().write_text("log\n")
    assert menubar.menu(Status())[1].enabled

    items = menubar.menu(Status(start_error="port 8765 is\nbusy"))
    assert titles(items) == ["Couldn't start: port 8765 is busy", "Start server", "Show log", "About Software Factory",
                             "Quit menu bar icon"]
    assert not items[0].enabled

    items = menubar.menu(Status(starting=True, start_error="old"))
    assert titles(items)[:2] == ["Couldn't start: old", "Starting server…"] and not items[1].enabled


def test_the_stop_prompt():
    assert menubar.stop_prompt(2) == "2 job(s) are running; stopping cancels their steps, and you can resume them later."
    assert menubar.stop_prompt(0) == "No jobs are running."


OWN, OTHER = "a1b2c3d" + "0" * 33, "f" * 40


def rows(about: menubar.About) -> list[tuple]:
    return [(r.label, r.text, r.timestamp) for r in about.rows]


def test_about_with_one_commit():
    for server in (OWN, None):  # the server on the same commit, or no server (or an older one, without `commit`)
        about = menubar.about(OWN, server, 1767323045, looking=False)
        assert (about.name, about.version, about.link) == ("Software Factory", __version__, "https://stefanwebb.me")
        assert rows(about) == [("Commit", "a1b2c3d", None), ("Date", "", 1767323045), ("Author", "Stefan Webb", None)]


def test_about_with_a_server_on_another_commit():
    assert rows(menubar.about(OWN, OTHER, 1767323045, looking=False)) == [
        ("Commit (menu bar icon)", "a1b2c3d", None), ("Date", "", 1767323045), ("Commit (server)", "fffffff", None),
        ("Author", "Stefan Webb", None)]


def test_about_without_a_date():
    assert rows(menubar.about(OWN, None, None, looking=True))[1] == ("Date", "looking it up…", None)
    assert rows(menubar.about(OWN, None, None, looking=False))[1] == ("Date", "unavailable", None)
    assert rows(menubar.about(OWN, OTHER, None, looking=False))[:3] == [
        ("Commit (menu bar icon)", "a1b2c3d", None), ("Date", "unavailable", None), ("Commit (server)", "fffffff", None)]


def test_about_with_an_unknown_commit():
    about = menubar.about(None, None, None, looking=False)
    assert rows(about) == [("Commit", "unknown", None), ("Author", "Stefan Webb", None)]
    assert about.link == "https://stefanwebb.me"
    assert rows(menubar.about(None, OTHER, None, looking=False)) == [
        ("Commit (menu bar icon)", "unknown", None), ("Commit (server)", "fffffff", None), ("Author", "Stefan Webb", None)]


# ---- following the server --------------------------------------------------------------

def sse(*events: dict) -> list[str]:
    lines = []
    for event in events:
        lines += [f"data: {json.dumps(event)}\n", "\n"]
    return lines


class FakeTransport(menubar.Transport):
    """Answers pings on `up` ports (with the port's commit from `commits`), plays scripted streams per port and
    records every request."""

    def __init__(self, up=(), streams=None, responses=(), commits=None):
        self.up = set(up)
        self.commits = commits or {}
        self.streams = streams or {}
        self.responses = list(responses)
        self.pings: list[int] = []
        self.opened: list[tuple[int, str]] = []
        self.posts: list[tuple[int, str, object]] = []

    def ping(self, port):
        self.pings.append(port)
        if port not in self.up:
            return None
        return {"app": "software-factory", "version": "0.1.0", "commit": self.commits.get(port)}

    def stream(self, port, path):
        self.opened.append((port, path))
        for line in self.streams.get(port, []):
            if isinstance(line, Exception):
                raise line
            yield line

    def post(self, port, path, body):
        self.posts.append((port, path, body))
        response = self.responses.pop(0) if self.responses else (200, {})
        if isinstance(response, Exception):
            raise response
        return response


def client(transport, server=None, seen=None) -> menubar.Client:
    return menubar.Client(lambda s: seen.append(s) if seen is not None else None, transport=transport,
                          read_server=lambda: server, sleep=lambda s: None)


def test_parse_sse_skips_comments_and_bad_data():
    lines = [": ping\n", "\n", 'data: {"type": "a"}\n', "\n", "data: not json\n", "\n", "data: [1]\n", "\n",
             'data: {"type":\n', 'data: "b"}\n', "\n", 'data: {"type": "unfinished"}\n']
    assert list(menubar.parse_sse(lines)) == [{"type": "a"}, {"type": "b"}]


def test_following_events_updates_the_snapshot():
    hub = {"repos": [repo(jobs=[job("001-a")]), repo("off", loaded=False, error="x")], "tailnet": None}
    events = [
        {"type": "hub", "hub": hub},
        {"type": "job", "repo": "repo", "job": job("001-a", stage="review", active=True)},
        {"type": "job", "repo": "repo", "job": job("002-b", 2)},
        {"type": "base_checks", "repo": "repo", "base_checks": {"verdict": "FAIL"}},
        {"type": "issues", "repo": "repo", "issues": [{"number": 7, "job": None}], "issues_at": "now"},
        {"type": "auto", "repo": "repo", "auto": {"on": True}},
        {"type": "job", "repo": "nope", "job": job("009-z")},
        {"type": "job", "repo": "off", "job": job("009-z")},
        {"type": "run", "repo": "repo", "job": "001-a", "run": {}},
        {"type": "mystery"},
    ]
    seen: list[Status] = []
    transport = FakeTransport(up=[8765], streams={8765: [": ping\n", "\n", *sse(*events)]})
    c = client(transport, {"pid": 1, "port": 8765, "url": "http://localhost:8765/"}, seen)
    last = []
    c.on_change = lambda s: (seen.append(s), last.append(s.snapshot) if s.snapshot else None)
    assert c.cycle() is True
    assert transport.opened == [(8765, "/api/events")]  # never notify=1: the icon doesn't count as a page
    state = last[-1]["repos"][0]["state"]
    assert [(j["id"], j["stage"]) for j in state["jobs"]] == [("001-a", "review"), ("002-b", "build")]
    assert state["base_checks"] == {"verdict": "FAIL"} and state["auto"] == {"on": True}
    assert state["issues"] == [{"number": 7, "job": None}] and "issues_at" not in state
    assert last[-1]["repos"][1] == hub["repos"][1]
    assert seen[0].url == "http://localhost:8765/" and seen[0].port == 8765
    assert seen[-1] == Status()  # the stream ended: off

    replaced = menubar.apply(last[-1], {"type": "state", "repo": "repo", "state": {"jobs": []}})
    assert replaced["repos"][0]["state"] == {"jobs": []} and last[-1]["repos"][0]["state"]["jobs"]
    assert menubar.apply(last[-1], {"type": "state", "repo": "off", "state": {"jobs": []}}) == last[-1]
    assert menubar.apply(last[-1], {"type": "hub", "hub": hub}) == hub


def test_a_broken_stream_goes_off_and_comes_back_on_a_new_port():
    hub = {"repos": [repo()], "tailnet": None}
    transport = FakeTransport(up=[8765], streams={8765: [*sse({"type": "hub", "hub": hub}), TimeoutError()],
                                                  8800: sse({"type": "hub", "hub": hub})})
    server = {"port": 8765}
    seen: list[Status] = []
    c = menubar.Client(seen.append, transport=transport, read_server=lambda: server, sleep=lambda s: None)
    assert c.cycle() is True
    assert [s.snapshot is not None for s in seen] == [True, False]

    transport.up = {8800}  # restarted elsewhere: server.lock is read again on every pass
    server = {"port": 8800, "url": "http://example.test:8800/"}
    assert c.cycle() is True
    assert transport.opened == [(8765, "/api/events"), (8800, "/api/events")]
    assert seen[2].port == 8800 and seen[2].url == "http://example.test:8800/"
    assert c.status == Status()


def test_no_port_or_no_ping_stays_off():
    transport = FakeTransport(up=[])
    seen: list[Status] = []
    for info in (None, {"pid": 3}, {"port": "8765"}, {"port": True}, {"port": 8765}):
        c = client(transport, info, seen)
        assert c.cycle() is False and c.status == Status()
    assert transport.pings == [8765] and transport.opened == [] and seen == []


def test_run_retries_until_stopped():
    stop = menubar.threading.Event()
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 3:
            stop.set()

    menubar.Client(lambda s: None, transport=FakeTransport(), read_server=lambda: None, sleep=sleep).run(stop)
    assert slept == [menubar.RETRY] * 3


def test_a_connect_clears_the_last_start_failure():
    transport = FakeTransport(up=[8765], streams={8765: sse({"type": "hub", "hub": {"repos": []}})})
    seen: list[Status] = []
    c = client(transport, {"port": 8765}, seen)
    c.status = Status(start_error="boom")
    c.cycle()
    assert seen[0].start_error is None and seen[0].url == "http://localhost:8765/"


def test_a_connect_keeps_the_servers_commit_until_it_goes():
    hub = sse({"type": "hub", "hub": {"repos": []}})
    transport = FakeTransport(up=[8765, 8800], streams={8765: [*hub, TimeoutError()], 8800: hub},
                              commits={8765: OTHER, 8800: "not-a-hash"})
    seen: list[Status] = []
    server = {"port": 8765}
    c = menubar.Client(seen.append, transport=transport, read_server=lambda: server, sleep=lambda s: None)
    assert c.cycle() is True
    assert seen[0].server_commit == OTHER and seen[0].port == 8765
    assert seen[-1] == Status() and c.status.server_commit is None  # the server went

    server = {"port": 8800}  # a server whose ping has no valid hash
    assert c.cycle() is True
    assert seen[-2].port == 8800 and seen[-2].server_commit is None

    c.status = Status(snapshot={"repos": []}, port=8765, server_commit=OTHER)
    transport.up = set()
    assert c.cycle() is False and c.status == Status()


# ---- actions -----------------------------------------------------------------------------

def test_merge_and_auto_refresh_requests():
    transport = FakeTransport(responses=[(200, {}), (200, {}), (409, {"error": "x"}), (500, None), OSError("refused")])
    c = client(transport)
    c.status = Status(snapshot={"repos": []}, port=8765)
    assert c.merge("my repo", "001-a") is None
    assert c.set_auto("repo", False) is None
    assert transport.posts == [(8765, "/api/repos/my%20repo/jobs/001-a/merge", {}),
                               (8765, "/api/repos/repo/queue/auto", {"on": False})]
    assert c.merge("repo", "001-a") == "x"
    assert c.set_auto("repo", True) == "HTTP 500"
    assert c.set_auto("repo", True) == menubar.UNREACHABLE
    c.status = Status()
    assert c.merge("repo", "001-a") == menubar.UNREACHABLE

    request = menubar.Transport().request(8765, "/api/repos/repo/queue/auto", {"on": False})
    assert request.full_url == "http://127.0.0.1:8765/api/repos/repo/queue/auto" and request.get_method() == "POST"
    assert request.get_header("Content-type") == "application/json" and json.loads(request.data) == {"on": False}


class AppTransport(menubar.Transport):
    """Sends the default transport's own requests to the real app instead of a socket."""

    def __init__(self, test_client: TestClient):
        self.test_client = test_client

    def post(self, port, path, body):
        request = self.request(port, path, body)
        response = self.test_client.post(urlsplit(request.full_url).path, content=request.data,
                                         headers=dict(request.header_items()))
        return response.status_code, response.json()


def test_the_auto_refresh_request_is_accepted_by_the_server(sandbox):
    f = sandbox.factory()
    with TestClient(create_app(f), base_url="http://localhost:8765") as test_client:
        assert test_client.post("/api/repos/repo/queue/auto", json={"on": True}).json()["auto"]["on"] is True
        c = client(AppTransport(test_client))
        c.status = Status(snapshot={"repos": []}, port=8765)
        assert c.set_auto("repo", False) is None
        assert f.auto_on is False
        assert c.set_auto("nope", False) == "no repository named nope on this server's list"


def completed(code: int, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, "", stderr)


def test_start_and_stop_commands(machine_home):
    calls = []

    def run(result):
        return lambda argv, **kw: calls.append((argv, kw)) or result

    assert menubar.start_server(run(completed(0))) is None
    argv, kw = calls[-1]
    assert argv == [sys.executable, "-m", "software_factory.cli", "serve", "--background"]
    assert kw["cwd"] == machine.home()
    assert menubar.stop_server(run(completed(0))) is None
    assert calls[-1][0] == [sys.executable, "-m", "software_factory.cli", "stop", "--yes"]
    assert calls[-1][1]["cwd"] == machine.home()

    failed = ("Added x\nfactory: the background server didn't start (it exited with status 1); "
              f"the end of {machine.log_path()}:\n  Traceback\n")
    assert menubar.start_server(run(completed(1, failed))) == "the background server didn't start (it exited with status 1)"
    assert menubar.start_server(run(completed(1, "factory: " + "x" * 300))).endswith("…")
    assert menubar.start_server(run(completed(2, "Traceback\n"))) == "exited with status 2"
    assert menubar.stop_server(run(completed(1, "Stopping…\nfactory: it hasn't stopped\n\n"))) == "factory: it hasn't stopped"
    assert menubar.stop_server(run(completed(1))) == "exited with status 1"


def test_a_start_from_the_menu_reports_through_the_status(machine_home):
    seen: list[Status] = []
    c = client(FakeTransport(), None, seen)
    c.start(lambda argv, **kw: completed(1, "factory: 127.0.0.1:8765 is already in use\n"))
    assert [(s.starting, s.start_error) for s in seen] == [(True, None), (False, "127.0.0.1:8765 is already in use")]
    c.start(lambda argv, **kw: completed(0))
    assert c.status.start_error is None and not c.status.starting


# ---- the command ---------------------------------------------------------------------------

def test_importing_never_loads_pyobjc():
    code = ("import software_factory.cli, software_factory.menubar, sys; "
            "assert not {'objc','AppKit','Foundation','PyObjCTools'} & set(sys.modules)")
    subprocess.run([sys.executable, "-c", code], check=True)


def test_menubar_is_for_macos_only(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "linux")
    assert cli.main(["menubar"]) == 1
    assert capsys.readouterr().err == "factory: factory menubar is for macOS only\n"


def test_menubar_needs_its_extra(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(menubar, "has_pyobjc", lambda: False)
    assert cli.main(["menubar"]) == 1
    assert capsys.readouterr().err == (
        "factory: factory menubar needs the menubar extra. Install it with:\n"
        "  uv tool install --reinstall 'software-factory[menubar] @ git+https://github.com/stefanwebb/software-factory'\n"
        "(in a checkout: uv sync --extra menubar)\n")


def test_one_menubar_per_machine(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(menubar, "has_pyobjc", lambda: True)
    fd = machine.lock_menubar()
    try:
        assert cli.main(["menubar"]) == 0
    finally:
        os.close(fd)
    assert capsys.readouterr().out == "The factory's menu bar icon is already running.\n"


READY = """
import os, sys, time
from software_factory import machine
fd = int(sys.argv[1])
print("starting", flush=True)
machine.write_menubar(fd, {"pid": os.getpid()})
time.sleep(60)
"""

FAILS = """
import sys
print("no window server", file=sys.stderr)
sys.exit(3)
"""


def test_menubar_starts_a_detached_child_that_holds_the_lock(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(menubar, "has_pyobjc", lambda: True)
    assert menubar._child_argv(7) == [sys.executable, "-m", "software_factory.menubar", "--lock-fd", "7"]
    monkeypatch.setattr(menubar, "_child_argv", lambda fd: [sys.executable, "-c", READY, str(fd)])
    assert cli.main(["menubar"]) == 0
    assert capsys.readouterr().out == "The factory's menu bar icon is running. Quit it from its menu.\n"
    pid = machine.read_menubar()["pid"]
    try:
        assert os.getpgid(pid) == pid  # its own session
        assert machine.lock_menubar() is None  # the child holds it; the parent let go
        assert machine.menubar_log_path().read_text() == "starting\n"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)


def test_menubar_says_why_its_child_didnt_start(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(menubar, "has_pyobjc", lambda: True)
    monkeypatch.setattr(menubar, "_child_argv", lambda fd: [sys.executable, "-c", FAILS])
    assert cli.main(["menubar"]) == 1
    assert capsys.readouterr().err == (f"factory: the menu bar icon didn't start (it exited with status 3); the end of "
                                       f"{machine.menubar_log_path()}:\n  no window server\n")
    fd = machine.lock_menubar()
    assert fd is not None  # free again
    os.close(fd)


# ---- the running commit -----------------------------------------------------------------

def git_repo(root: Path, project: str, package: str = "src/software_factory") -> tuple[Path, str]:
    """A git repository at `root` whose pyproject.toml names `project`, with `package` in it; and its HEAD."""
    (root / package).mkdir(parents=True)
    (root / package / "__init__.py").write_text("")
    (root / "pyproject.toml").write_text(f'[project]\nname = "{project}"\n')
    sh(root, "git", "init", "-q", "-b", "main")
    identify(root)
    sh(root, "git", "add", ".")
    sh(root, "git", "commit", "-q", "-m", "init")
    return root / package, sh(root, "git", "rev-parse", "HEAD").strip()


def git_install(url: str, commit_id: object = OTHER) -> str:
    return json.dumps({"url": url, "vcs_info": {"vcs": "git", "commit_id": commit_id}})


def test_a_git_install_says_its_commit(tmp_path):
    rev = revision.detect(git_install("https://github.com/stefanwebb/software-factory"), tmp_path)
    assert rev == revision.Revision(OTHER, None, "stefanwebb/software-factory")
    for url in ("https://github.com/o/n.git", "ssh://git@github.com/o/n.git/", "https://github.com/o/n/"):
        assert revision.detect(git_install(url), tmp_path).github == "o/n"
    for url in ("https://gitlab.com/o/n", "file:///src/n", "http://github.com/o/n", "https://github.com/o/n/x",
                "https://github.com/o", "https://github.com/o/n%20x", None):
        assert revision.detect(git_install(url), tmp_path) == revision.Revision(OTHER, None, None)


def test_a_checkout_says_its_head(tmp_path):
    package, head = git_repo(tmp_path / "software-factory", "software-factory")
    rev = revision.detect(None, package)
    assert rev == revision.Revision(head, (tmp_path / "software-factory").resolve(), None)
    # An editable install's direct_url.json has no vcs_info: the checkout's HEAD is the answer.
    editable = json.dumps({"url": package.parent.parent.as_uri(), "dir_info": {"editable": True}})
    assert revision.detect(editable, package) == rev
    assert revision.commit_time(rev) == int(sh(rev.checkout, "git", "show", "-s", "--format=%ct", head))


def test_a_factory_installed_in_another_project_is_unknown(tmp_path):
    other = tmp_path / "other"
    package, _ = git_repo(other, "other-project", ".venv/lib/python3.12/site-packages/software_factory")
    assert revision.detect(None, package) == revision.Revision()
    # Not even when that project has its own src/software_factory.
    (other / "src" / "software_factory").mkdir(parents=True)
    assert revision.detect(None, other / "src" / "software_factory") == revision.Revision()


def test_unknown_commits(tmp_path):
    folder = tmp_path / "src" / "software_factory"
    folder.mkdir(parents=True)
    unknown = revision.Revision()
    assert revision.detect(None, folder) == unknown  # no git
    assert revision.detect("{not json", folder) == unknown
    assert revision.detect("[1]", folder) == unknown
    for bad in ("abc", OTHER.upper(), OTHER[:39], 12, None):
        assert revision.detect(git_install("https://github.com/o/n", bad), folder) == unknown
    assert revision.detect(None, tmp_path / "missing") == unknown
    assert revision.commit_time(unknown) is None
    assert revision.valid("a" * 64) == "a" * 64 and revision.valid(None) is None


def test_the_running_commit_is_kept_from_the_first_look(tmp_path, monkeypatch):
    package, head = git_repo(tmp_path / "checkout", "software-factory")
    monkeypatch.setattr(revision, "_direct_url", lambda: None)
    monkeypatch.setattr(revision, "_package_dir", lambda: package)
    revision.running.cache_clear()
    try:
        assert revision.running().commit == head
        (package / "new.py").write_text("")
        sh(package, "git", "add", ".")
        sh(package, "git", "commit", "-q", "-m", "moved on")
        assert sh(package, "git", "rev-parse", "HEAD").strip() != head
        assert revision.running().commit == head
    finally:
        revision.running.cache_clear()
