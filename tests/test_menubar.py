"""`factory menubar`: the icon and menu worked out from the server's state, following its events, the actions,
and the command's checks. Nothing here imports menubar_app (PyObjC) or opens a port."""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import tomllib
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from conftest import FAKE_BIN, identify, sh

from software_factory import __version__, cli, machine, menubar, revision, selfupdate, updates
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
    out = ["---" if i is SEPARATOR else i.title for i in items]
    # Never both update items.
    assert not ("Check for updates…" in out and any(t.startswith("Update to ") for t in out)), out
    return out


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
        "Open the board", "Check for updates…", "About Software Factory", "---",
        "Quit Factory"]
    by = {i.title: i for i in items}
    assert not by["Needs you"].enabled and not by["Running"].enabled
    assert by["#2 Issue 2 · build"].action == ("open", "http://localhost:8765/#/r/repo/job/002-b")
    assert by["2 queued issue(s)"].action == ("open", "http://localhost:8765/#/r/repo")
    assert by["Auto-refresh"].checked and by["Auto-refresh"].action == ("auto", "repo", False)
    assert by["Open the board"].action == ("open", "http://localhost:8765/#/r/repo")
    assert by["Quit Factory"].action == ("quit", 1) and by["Quit Factory"].enabled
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
        "Open the board", "Check for updates…", "About Software Factory", "---",
        "Quit Factory"]
    by = {i.title: i for i in items}
    assert not by["alpha"].enabled and by["alpha"].action is None
    assert by["Auto-refresh: alpha"].checked and by["Auto-refresh: alpha"].action == ("auto", "alpha", False)
    assert not by["Auto-refresh: beta"].checked and by["Auto-refresh: beta"].action == ("auto", "beta", True)
    assert by["Open the board"].action == ("open", "http://localhost:8765/")
    assert [i.title for i in by["#2 Issue 2 · Needs your decision"].submenu] == ["Open job in browser"]


def test_empty_sections_are_left_out():
    items = menubar.menu(connected(repo(jobs=[job("001-a", stage="merged")], issues=[{"number": 1, "job": None}])))
    # Issue 1 has a job, so the queued line (0) isn't there either.
    assert titles(items) == ["Auto-refresh", "---", "Open the board", "Check for updates…",
                             "About Software Factory", "---", "Quit Factory"]
    by = {i.title: i for i in items}
    assert by["Quit Factory"].action == ("quit", 0)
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
    assert titles(items) == ["Start server", "Show log", "Check for updates…", "About Software Factory",
                             "Quit Factory"]
    assert items[0].action == ("start",)
    assert items[4].action == ("quit", None) and items[4].enabled
    assert items[2].action == ("check_updates",) and items[2].enabled
    assert items[3].action == ("about",) and items[3].enabled
    assert items[1].action == ("open_file", str(machine.log_path())) and not items[1].enabled
    machine.log_path().write_text("log\n")
    assert menubar.menu(Status())[1].enabled

    items = menubar.menu(Status(start_error="port 8765 is\nbusy"))
    assert titles(items) == ["Couldn't start: port 8765 is busy", "Start server", "Show log", "Check for updates…",
                             "About Software Factory", "Quit Factory"]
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


def client(transport, server=None, seen=None, kind="other", checkout=None) -> menubar.Client:
    return menubar.Client(lambda s: seen.append(s) if seen is not None else None, transport=transport,
                          read_server=lambda: server, sleep=lambda s: None, kind=kind, checkout=checkout)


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
    assert argv == [sys.executable, "-m", "software_factory.cli", "serve", "--background", "--no-menubar"]
    assert kw["cwd"] == machine.home()
    assert menubar.stop_server(run(completed(0))) is None
    assert calls[-1][0] == [sys.executable, "-m", "software_factory.cli", "stop", "--yes", "--keep-menubar"]
    assert calls[-1][1]["cwd"] == machine.home()
    assert menubar.start_server(run(completed(0)), ["--port", "9000", "--tailnet"]) is None
    assert calls[-1][0][3:] == ["serve", "--background", "--no-menubar", "--port", "9000", "--tailnet"]

    failed = ("Added x\nfactory: the background server didn't start (it exited with status 1); "
              f"the end of {machine.log_path()}:\n  Traceback\n")
    assert menubar.start_server(run(completed(1, failed))) == "the background server didn't start (it exited with status 1)"
    assert menubar.start_server(run(completed(1, "factory: " + "x" * 300))).endswith("…")
    assert menubar.start_server(run(completed(2, "Traceback\n"))) == "exited with status 2"
    assert menubar.stop_server(run(completed(1, "Stopping…\nfactory: it hasn't stopped\n\n"))) == "factory: it hasn't stopped"
    assert menubar.stop_server(run(completed(1))) == "exited with status 1"


def test_quit_factory(machine_home):
    calls = []

    def run(result):
        return lambda argv, **kw: calls.append(argv) or result

    assert menubar.quit_factory(True, run(completed(0))) is None
    assert calls == [[sys.executable, "-m", "software_factory.cli", "stop", "--yes", "--keep-menubar"]]
    assert menubar.quit_factory(True, run(completed(1, "factory: it hasn't stopped\n"))) == "factory: it hasn't stopped"
    calls.clear()
    assert menubar.quit_factory(False, run(completed(1))) is None and calls == []  # off: nothing to stop


def test_a_start_from_the_menu_reports_through_the_status(machine_home):
    seen: list[Status] = []
    c = client(FakeTransport(), None, seen)
    c.start(lambda argv, **kw: completed(1, "factory: 127.0.0.1:8765 is already in use\n"))
    assert [(s.starting, s.start_error) for s in seen] == [(True, None), (False, "127.0.0.1:8765 is already in use")]
    c.start(lambda argv, **kw: completed(0))
    assert c.status.start_error is None and not c.status.starting


# ---- checking for updates ------------------------------------------------------------------

LATEST = "c" * 40


def found(own=OWN, server=None, connected=False, own_behind=False, server_behind=False) -> updates.Check:
    return updates.Check(LATEST, None, own, own_behind, connected, server, server_behind)


@pytest.fixture
def upstream(tmp_path, monkeypatch):
    """The fake gh, with `main` at LATEST: call it with more of the state's fields. Its `calls` are the gh calls."""
    state = tmp_path / "upstream-gh.json"
    monkeypatch.setenv("FACTORY_GH", str(FAKE_BIN / "gh"))
    monkeypatch.setenv("FAKE_GH_STATE", str(state))

    def write(**fields):
        state.write_text(json.dumps({"upstream_head": LATEST} | fields))
    write.calls = lambda: json.loads(state.read_text()).get("calls", [])
    write()
    return write


def compares(upstream) -> list[str]:
    return [c[1] for c in upstream.calls() if "/compare/" in c[1]]


def settle(c: menubar.Client) -> None:
    deadline = time.monotonic() + 30
    while c._checking:
        assert time.monotonic() < deadline, "the check didn't end"
        time.sleep(0.01)


def test_no_update_when_the_icon_and_the_server_are_on_the_newest(upstream):
    check = updates.check(LATEST, LATEST, True)
    assert check == updates.Check(LATEST, None, LATEST, False, True, LATEST, False)
    assert upstream.calls() == [["api", "repos/stefanwebb/software-factory/commits/main"]]
    assert not updates.applies(check, True, LATEST)
    assert updates.dialog(check, True, LATEST) == updates.Dialog(
        "The factory is up to date", "Running commit ccccccc; the newest on GitHub is ccccccc.")
    upstream(upstream_compare={OWN: "identical"})
    assert not updates.check(OWN, None, False).own_behind
    assert compares(upstream) == [f"repos/stefanwebb/software-factory/compare/{LATEST}...{OWN}"]


def test_the_icon_behind(upstream):
    upstream(upstream_compare={OWN: "behind"})
    check = updates.check(OWN, LATEST, True)
    assert (check.error, check.own_behind, check.server_behind) == (None, True, False)
    # The icon's own update applies with a server or without one.
    assert updates.applies(check, True, LATEST) and updates.applies(check, False, None)
    assert updates.dialog(check, True, LATEST) == updates.Dialog(
        "A newer commit of the factory is available",
        f"Menu bar icon: a1b2c3d\nServer: ccccccc\nNewest on GitHub: ccccccc\n\n{updates.MANUAL}")
    assert updates.dialog(replace(check, connected=False, server=None), False, None).text == (
        f"Menu bar icon: a1b2c3d\nNewest on GitHub: ccccccc\n\n{updates.MANUAL}")


def test_only_the_server_behind(upstream):
    check = updates.check(LATEST, OTHER, True)  # OTHER isn't listed: behind
    assert (check.error, check.own_behind, check.server_behind) == (None, False, True)
    assert updates.applies(check, True, OTHER)
    assert updates.dialog(check, True, OTHER).text.startswith("Menu bar icon: ccccccc\nServer: fffffff\n")
    # The same commit is compared once.
    upstream()
    assert updates.check(OTHER, OTHER, True).server_behind and len(compares(upstream)) == 1


def test_a_connected_server_with_no_commit_is_behind(upstream):
    check = updates.check(LATEST, None, True)
    assert check.server_behind and compares(upstream) == []
    assert updates.applies(check, True, None) and not updates.applies(check, True, OTHER)
    assert "\nServer: unknown\n" in updates.dialog(check, True, None).text
    assert not updates.check(LATEST, None, False).server_behind  # no server connected


def test_local_work_is_not_an_update(upstream):
    for status in ("ahead", "diverged", "missing"):  # missing: GitHub doesn't know the commit (404)
        upstream(upstream_compare={OWN: status, OTHER: status})
        check = updates.check(OWN, OTHER, True)
        assert (check.error, check.own_behind, check.server_behind) == (None, False, False), status
        assert updates.dialog(check, True, OTHER).title == "The factory is up to date"
        assert titles(menubar.menu(replace(connected(repo()), server_commit=OTHER, update=check)))[-4] == (
            "Check for updates…")


def test_one_behind_and_the_other_local_is_an_update(upstream):
    upstream(upstream_compare={OWN: "missing", OTHER: "behind"})
    check = updates.check(OWN, OTHER, True)
    assert not check.own_behind and check.server_behind and updates.applies(check, True, OTHER)
    upstream(upstream_compare={OWN: "behind", OTHER: "diverged"})
    check = updates.check(OWN, OTHER, True)
    assert check.own_behind and not check.server_behind and updates.applies(check, True, OTHER)


def test_the_icons_commit_unknown(upstream):
    check = updates.check(None, None, False)
    assert check == updates.Check(LATEST, None, None, False, False, None, False) and compares(upstream) == []
    assert not updates.applies(check, False, None)
    assert updates.dialog(check, False, None) == updates.Dialog(
        "The running commit can't be determined",
        "The newest on GitHub is ccccccc, but this install doesn't record which commit it runs.")
    assert not updates.check(None, LATEST, True).server_behind


def test_failed_checks_say_why(upstream, monkeypatch):
    upstream(offline=True)
    assert updates.check(OWN, None, False) == updates.Check(None, "fake gh: offline", OWN, False, False, None, False)
    upstream(upstream_compare={OWN: "error"})
    assert updates.check(OWN, None, False).error == "gh: something went wrong (HTTP 502)"
    upstream(upstream_head="not-a-hash")
    assert updates.check(OWN, None, False).error == "GitHub didn't give a commit for main"
    monkeypatch.setenv("FAKE_GH_STATE", str(FAKE_BIN / "nothing.json"))
    monkeypatch.setenv("FACTORY_GH", str(FAKE_BIN / "missing-gh"))
    check = updates.check(OWN, OTHER, True)
    assert (check.error, check.own_behind, check.server_behind) == ("gh isn't installed", False, False)
    assert updates.dialog(check, True, OTHER) == updates.Dialog("Couldn't check for updates", "gh isn't installed")


def test_the_update_item_with_a_server_and_without_one():
    for status in (Status(update=found(own_behind=True)), replace(connected(repo()), update=found(own_behind=True))):
        items = menubar.menu(replace(status, installable=True))
        at = titles(items).index("About Software Factory")
        assert items[at - 1] == Item("Update to ccccccc…", ("check_updates",))
        assert "Check for updates…" not in titles(items)
    assert "Check for updates…" in titles(menubar.menu(Status(update=found(), installable=True)))


def test_a_server_only_update_goes_with_the_server():
    behind = replace(connected(repo()), server_commit=OTHER, installable=True,
                     update=found(own=LATEST, server=OTHER, connected=True, server_behind=True))
    assert "Update to ccccccc…" in titles(menubar.menu(behind))
    gone = replace(behind, snapshot=None, url=None, port=None, server_commit=None)
    assert "Check for updates…" in titles(menubar.menu(gone))
    another = replace(behind, server_commit="d" * 40)
    assert "Check for updates…" in titles(menubar.menu(another))
    assert "Update to ccccccc…" in titles(menubar.menu(replace(gone, update=found(own_behind=True))))


def test_a_failed_check_at_start_changes_nothing(upstream, monkeypatch, capsys):
    seen: list[Status] = []
    c = menubar.Client(seen.append, transport=FakeTransport(), read_server=lambda: None, sleep=lambda s: None,
                       own=OWN, check=updates.check)
    upstream(offline=True)
    c.request_check()
    settle(c)
    monkeypatch.setenv("FACTORY_GH", str(FAKE_BIN / "missing-gh"))
    c.request_check()
    settle(c)
    assert seen == [] and c.status == Status()
    assert titles(menubar.menu(c.status))[2] == "Check for updates…"
    assert capsys.readouterr().err == ("menubar: couldn't check for updates: fake gh: offline\n"
                                       "menubar: couldn't check for updates: gh isn't installed\n")


def test_a_failed_check_from_the_menu_keeps_the_last_result(upstream):
    upstream(upstream_compare={OWN: "behind"})
    c = client(FakeTransport(), kind="uv-tool")
    c.own, c.check = OWN, updates.check
    assert c.check_now().own_behind and c.status.update.own_behind
    upstream(offline=True)
    check = c.check_now()
    assert updates.dialog(check, False, None) == updates.Dialog("Couldn't check for updates", "fake gh: offline")
    assert c.status.update.own_behind and "Update to ccccccc…" in titles(menubar.menu(c.status))


def test_update_to_checks_again_and_finds_nothing_newer(upstream):
    c = client(FakeTransport(), kind="uv-tool")
    c.own, c.check = OWN, updates.check
    c.status = Status(update=found(own_behind=True), installable=True)
    assert menubar.update_item(c.status).title == "Update to ccccccc…"
    upstream(upstream_head=OWN)  # the icon is the newest now
    check = c.check_now()
    assert updates.dialog(check, False, None) == updates.Dialog(
        "The factory is up to date", "Running commit a1b2c3d; the newest on GitHub is a1b2c3d.")
    assert titles(menubar.menu(c.status))[2] == "Check for updates…"


def test_checks_while_one_runs_make_exactly_one_more():
    started, release, calls = threading.Event(), threading.Event(), []

    def check(own, server, connected):
        calls.append((own, server, connected))
        started.set()
        release.wait(30)
        return found()

    c = client(FakeTransport())
    c.own, c.check = OWN, check
    c.request_check()
    assert started.wait(30)
    c.status = connected(repo())  # the second check sees the server
    c.request_check()
    c.request_check()
    release.set()
    settle(c)
    assert calls == [(OWN, None, False), (OWN, None, True)]


def test_each_connect_checks_once():
    calls = []
    hub = sse({"type": "hub", "hub": {"repos": []}}, {"type": "hub", "hub": {"repos": []}})
    transport = FakeTransport(up=[8765], streams={8765: hub}, commits={8765: OTHER})
    c = client(transport, {"port": 8765})
    c.own, c.check = OWN, lambda *args: calls.append(args) or found()
    c.cycle()
    settle(c)
    c.cycle()
    settle(c)
    assert len(calls) == 2  # two hub snapshots in one stream are one connect
    assert c.status.update == found()  # kept while off
    assert client(transport, {"port": 8765}).cycle() and calls[2:] == []  # no `check`: no automatic checks


# ---- updating from the menu ----------------------------------------------------------------

DIRECT = {"url": "https://github.com/stefanwebb/software-factory", "vcs_info": {"vcs": "git", "commit_id": OWN}}
REQUIREMENT = '{ name = "software-factory", extras = ["menubar"], git = "https://github.com/stefanwebb/software-factory"'
SF_ORIGIN = "https://github.com/stefanwebb/software-factory.git"


def receipt(*requirements: str) -> str:
    return f"[tool]\nrequirements = [{', '.join(requirements or (REQUIREMENT + ' }',))}]\n"


def kind_of(tmp_path, direct=DIRECT, receipt_text=None, venv=None, commit=OWN, checkout=True, branch="main",
            origin=SF_ORIGIN) -> str:
    root = tmp_path / "software-factory"
    rev = revision.Revision(commit, root if checkout else None)
    return selfupdate.classify(json.dumps(direct) if isinstance(direct, dict) else direct, receipt_text,
                               venv or root / ".venv", rev, branch, origin)


def test_the_kinds_of_install(tmp_path):
    vcs = DIRECT["vcs_info"]
    uv_tool = dict(receipt_text=receipt(), checkout=False, venv=tmp_path / "tools" / "software-factory")
    assert kind_of(tmp_path, **uv_tool) == "uv-tool"
    without_extras = REQUIREMENT.replace(' extras = ["menubar"],', '') + " }"
    assert kind_of(tmp_path, **uv_tool | {"receipt_text": receipt(without_extras)}) == "uv-tool"
    assert kind_of(tmp_path, **(uv_tool | {"direct": DIRECT | {"url": "git+https://github.com/stefanwebb/"
                                                                        "software-factory.git"}})) == "other"
    for direct in (DIRECT | {"vcs_info": vcs | {"requested_revision": "v1"}},  # pinned
                   DIRECT | {"url": "https://github.com/someone/software-factory"},  # a fork
                   DIRECT | {"vcs_info": {"vcs": "git"}},  # no commit
                   DIRECT | {"vcs_info": vcs | {"commit_id": "abc"}}):
        assert kind_of(tmp_path, **uv_tool | {"direct": direct}) == "other", direct
    pinned = [REQUIREMENT + ', rev = "abc" }', REQUIREMENT + ', tag = "v1" }', REQUIREMENT + ', branch = "dev" }',
              REQUIREMENT.replace('factory"', 'factory@v1"') + " }", REQUIREMENT.replace('factory"', 'factory?rev=a"') + " }",
              REQUIREMENT.replace('factory"', 'factory#x"') + " }",
              REQUIREMENT.replace("stefanwebb", "someone") + " }",
              REQUIREMENT.replace('"software-factory",', '"other",') + " }"]
    for text in [receipt(r) for r in pinned] + [receipt(REQUIREMENT + " }", '{ name = "httpx" }'), "[tool]\n", "x ="]:
        assert kind_of(tmp_path, **uv_tool | {"receipt_text": text}) == "other", text
    assert kind_of(tmp_path, checkout=False, receipt_text=None) == "other"  # not a uv tool environment

    checkout = dict(direct=None)
    assert kind_of(tmp_path, **checkout) == "checkout"
    assert kind_of(tmp_path, **checkout, origin="https://github.com/stefanwebb/software-factory") == "checkout"
    assert kind_of(tmp_path, **checkout, branch="dev") == "other"
    assert kind_of(tmp_path, **checkout, branch=None) == "other"  # detached
    assert kind_of(tmp_path, **checkout, origin="https://github.com/someone/software-factory.git") == "other"
    for origin in ("git@github.com:stefanwebb/software-factory.git", "git@github.com:stefanwebb/software-factory"):
        assert kind_of(tmp_path, **checkout, origin=origin) == "checkout", origin
    for origin in ("git@github.com:someone/software-factory.git", "git@gitlab.com:stefanwebb/software-factory.git"):
        assert kind_of(tmp_path, **checkout, origin=origin) == "other", origin
    assert kind_of(tmp_path, **checkout, origin=None) == "other"
    assert kind_of(tmp_path, **checkout, venv=tmp_path / "elsewhere") == "other"  # another environment
    assert kind_of(tmp_path, **checkout, checkout=False) == "other"
    assert kind_of(tmp_path, direct="not json", checkout=False, receipt_text=receipt()) == "other"  # never raises


def test_an_other_install_never_offers_to_update(machine_home):
    check = found(own_behind=True)
    for status in (Status(update=check), replace(connected(repo()), update=check)):
        assert "Check for updates…" in titles(menubar.menu(status))
    c = client(FakeTransport())
    c.status = Status(update=check)
    assert c.answer(check) == (updates.Dialog(
        "A newer commit of the factory is available",
        "Menu bar icon: a1b2c3d\nNewest on GitHub: ccccccc\n\nThis install can't be updated from the menu. Update it "
        "the way it was made, then Quit Factory from the menu and run `factory serve` again."), False)
    assert not c.installable and not selfupdate.install("other", None, LATEST).ok


FLAGS = {"host": "0.0.0.0", "port": 9000, "tailnet": True, "watch": ""}
LOCK = {"pid": 1, "host": "0.0.0.0", "port": 9000, "url": "http://0.0.0.0:9000/", "flags": FLAGS}
OLD_LOCK = {"pid": 1, "host": "127.0.0.1", "port": 8765, "url": "http://localhost:8765/"}
FACTORY = [sys.executable, "-m", "software_factory.cli"]


def test_the_confirmation(machine_home):
    check = found(own_behind=True, connected=True, server=OWN)
    stop = "The server will be stopped and started again in the background."
    terminal = "A server started in a terminal comes back in the background."
    c = client(FakeTransport(), LOCK, kind="uv-tool")
    c.status = replace(connected(repo()), installable=True, server_commit=OWN, update=check)
    assert c.answer(check) == (updates.Dialog(
        "Update the factory to ccccccc?",
        f"Menu bar icon: a1b2c3d\nNewest on GitHub: ccccccc\n\n{stop} No jobs are running. {terminal}"), True)
    c.status = replace(c.status, snapshot=connected(repo(jobs=[RUNNING, job("003-c", 3, active=True)])).snapshot)
    assert c.answer(check)[0].text == (
        f"Menu bar icon: a1b2c3d\nNewest on GitHub: ccccccc\n\n{stop} 2 job(s) are running; stopping cancels their "
        f"steps, and you can resume them later. {terminal}")
    c = client(FakeTransport(), OLD_LOCK, kind="checkout")
    server_behind = found(own=LATEST, connected=True, server=OTHER, server_behind=True)
    c.status = replace(connected(repo()), installable=True, server_commit=OTHER, update=server_behind)
    assert c.answer(server_behind)[0].text == (
        f"Menu bar icon: ccccccc\nServer: fffffff\nNewest on GitHub: ccccccc\n\n{stop} No jobs are running. "
        f"{terminal} This server didn't record how it was started, so it comes back on 127.0.0.1:8765 without a "
        "tailnet share or --watch.")
    c = client(FakeTransport(), None, kind="uv-tool")
    c.status = Status(installable=True, update=found(own_behind=True))
    assert c.answer(found(own_behind=True)) == (updates.Dialog(
        "Update the factory to ccccccc?",
        "Menu bar icon: a1b2c3d\nNewest on GitHub: ccccccc\n\nNo server is running; none will be started."), True)
    # A failed check and one with nothing newer say so, as before.
    assert c.answer(updates.Check(None, "fake gh: offline", OWN, False, False, None, False)) == (
        updates.Dialog("Couldn't check for updates", "fake gh: offline"), False)
    assert c.answer(found())[0].title == "The factory is up to date"


def test_the_menu_while_updating(machine_home):
    machine.log_path().write_text("log\n")
    behind = found(own_behind=True)
    for status in (Status(installable=True, update=behind, updating=True),
                   replace(connected(repo(jobs=[APPROVED, RUNNING], issues=[{"number": 9, "job": None}])),
                           installable=True, update=behind, updating=True)):
        items = [i for i in menubar.menu(status) if i is not SEPARATOR]
        assert Item("Updating…", enabled=False) in items
        off = {i.title for i in items if i.action is not None and not i.enabled}
        assert off == ({"Start server", "Quit Factory"} if status.snapshot is None else {"Quit Factory"})
        assert "Stop server…" not in titles(items)
        assert not any(t.startswith("Update to") or t == "Check for updates…" for t in titles(items))
        if status.snapshot is not None:
            assert {"Open the board", "About Software Factory", "Auto-refresh", "1 queued issue(s)"} <= {
                i.title for i in items if i.enabled}
            assert all(sub.enabled for i in items for sub in i.submenu or [])
        else:
            assert {"Show log", "About Software Factory"} <= {i.title for i in items if i.enabled}
    for status in (Status(installable=True, update=behind), replace(connected(repo()), installable=True,
                                                                     update=behind)):
        items = menubar.menu(status)
        assert all(i.enabled for i in items if i.action is not None)
        assert "Update to ccccccc…" in titles(items)


@pytest.fixture
def fake_uv(tmp_path, monkeypatch):
    """The stand-in uv as $FACTORY_UV; call it for the calls it recorded."""
    log = tmp_path / "uv.jsonl"
    monkeypatch.setenv("FACTORY_UV", str(FAKE_BIN / "uv"))
    monkeypatch.setenv("FAKE_UV_LOG", str(log))
    monkeypatch.delenv("FAKE_UV_FAIL", raising=False)
    return lambda: [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def recording(calls: list, stop: int = 0, start: int = 0):
    """A `run` that records every command, runs the stand-in uv, and answers `factory stop` and `serve` with
    `stop`'s and `start`'s exit status."""
    def run(argv, **kw):
        calls.append(argv)
        if argv[0] == os.environ["FACTORY_UV"]:
            return subprocess.run(argv, **kw)
        if argv[:len(FACTORY)] == FACTORY and argv[3] == "stop":
            return completed(stop, "Stopping…\nfactory: it hasn't stopped within 30 seconds\n" if stop else "")
        if argv[:len(FACTORY)] == FACTORY and argv[3] == "serve":
            return completed(start, "factory: port 9000 is in use\n" if start else "")
        raise AssertionError(argv)
    return run


def factory_calls(calls: list) -> list[list[str]]:
    return [argv[len(FACTORY):] for argv in calls if argv[:len(FACTORY)] == FACTORY]


def updatable(kind: str, lock: dict | None, on: bool, seen=None, checkout=None) -> menubar.Client:
    c = client(FakeTransport(), lock, seen, kind=kind, checkout=checkout)
    c.own = OWN
    base = connected(repo()) if on else Status()
    c.status = replace(base, installable=True, server_commit=OWN if on else None,
                       update=found(own_behind=True, connected=on, server=OWN if on else None))
    return c


def test_a_uv_tool_install_upgrades_and_restarts_the_server(machine_home, fake_uv):
    seen, calls, again = [], [], []
    c = updatable("uv-tool", LOCK, True, seen)
    run = recording(calls)

    def first(argv, **kw):
        if argv[0] == str(FAKE_BIN / "uv"):
            again.append(c.update(run))  # one update at a time
        return run(argv, **kw)
    outcome = c.update(first)
    assert again == [None]
    assert fake_uv() == [{"argv": ["tool", "upgrade", "software-factory"], "cwd": str(machine.home().resolve())}]
    assert factory_calls(calls) == [["stop", "--yes", "--keep-menubar"], ["serve", "--background", "--no-menubar", "--host", "0.0.0.0", "--port",
                                                         "9000", "--watch=", "--tailnet"]]
    assert outcome.installed.ok and outcome.installed.commit == LATEST  # not a git install: the check's commit
    assert [s.updating for s in seen] == [True, True, False]  # marked, installed, cleared
    assert c.status.installed == LATEST and not c.status.updating
    assert selfupdate.outcome_dialog(outcome, OWN) == updates.Dialog(
        "The factory is updated to ccccccc",
        "ccccccc is installed. The server was restarted on it.\n\nThe menu bar icon still runs a1b2c3d: Quit Factory "
        "from its menu, then run `factory serve` to start both on the new commit.")
    # The installed commit isn't offered again; a newer one is.
    assert "Check for updates…" in titles(menubar.menu(c.status))
    assert c.answer(found(own_behind=True)) == (updates.Dialog(
        "The factory is updated", "ccccccc is installed; the menu bar icon still runs a1b2c3d until you Quit Factory "
        "from its menu and run `factory serve` again."), False)
    newer = replace(found(own_behind=True), latest="d" * 40)
    c.status = replace(c.status, update=newer)
    assert "Update to ddddddd…" in titles(menubar.menu(c.status))
    assert c.answer(newer)[1] is True


def test_a_failed_uv_tool_install_touches_nothing(machine_home, fake_uv, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_UV_FAIL", "error: no network")
    calls = []
    c = updatable("uv-tool", LOCK, True)
    outcome = c.update(recording(calls))
    assert fake_uv()[0]["argv"] == ["tool", "upgrade", "software-factory"]
    assert factory_calls(calls) == [] and c.status.installed is None and not c.status.updating
    assert selfupdate.outcome_dialog(outcome, OWN) == updates.Dialog(
        "The update wasn't installed",
        f"error: no network\n\nThe server wasn't touched.\n\nThe full output is in {machine.menubar_log_path()}.")
    assert "error: no network" in capsys.readouterr().err  # menubar.log
    monkeypatch.setenv("FACTORY_UV", str(FAKE_BIN / "missing-uv"))
    outcome = c.update(recording(calls))
    assert not outcome.installed.ok and "couldn't be run" in outcome.installed.reason and factory_calls(calls) == []


def test_restarting_the_server(machine_home, fake_uv):
    calls = []
    outcome = updatable("uv-tool", None, False).update(recording(calls))  # no server: none started
    assert factory_calls(calls) == [] and outcome.installed.ok
    assert selfupdate.outcome_dialog(outcome, OWN).text == (
        "ccccccc is installed. No server was running, so none was started.\n\nThe menu bar icon still runs a1b2c3d: "
        "Quit Factory from its menu, then run `factory serve` to start both on the new commit.")

    calls = []
    updatable("uv-tool", OLD_LOCK, True).update(recording(calls))  # from before `flags`: where it ran
    assert factory_calls(calls) == [["stop", "--yes", "--keep-menubar"], ["serve", "--background", "--no-menubar", "--host", "127.0.0.1", "--port",
                                                         "8765"]]
    calls = []
    updatable("uv-tool", LOCK | {"flags": {"host": None, "port": None, "tailnet": False, "watch": None}},
              True).update(recording(calls))
    assert factory_calls(calls) == [["stop", "--yes", "--keep-menubar"], ["serve", "--background", "--no-menubar"]]

    calls = []
    outcome = updatable("uv-tool", LOCK, True).update(recording(calls, stop=1))
    assert factory_calls(calls) == [["stop", "--yes", "--keep-menubar"]]
    assert selfupdate.outcome_dialog(outcome, OWN) == updates.Dialog(
        "The update is installed, but the server wasn't restarted",
        "ccccccc is installed, but the server couldn't be stopped: factory: it hasn't stopped within 30 seconds\n\n"
        "The server still runs the old commit: restart it with Quit Factory, then run `factory serve`.\n\n"
        "The menu bar icon still runs a1b2c3d: Quit Factory from its menu, then run `factory serve` to start both on "
        "the new commit.")

    calls = []
    outcome = updatable("uv-tool", LOCK, True).update(recording(calls, start=1))
    assert [c[0] for c in factory_calls(calls)] == ["stop", "serve"]
    assert selfupdate.outcome_dialog(outcome, OWN) == updates.Dialog(
        "The update is installed, but the server didn't start again",
        "ccccccc is installed and the server was stopped, but it didn't start again: port 9000 is in use. Show log "
        "has the rest.\n\nThe menu bar icon still runs a1b2c3d: Quit Factory from its menu, then run `factory serve` "
        "to start both on the new commit.")


def test_the_update_restart_keeps_the_icon(machine_home, tmp_path, monkeypatch):
    """The restart after an update, for real: `factory stop` and `serve` from the icon never end it or start another."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))  # no repository gets listed
    monkeypatch.chdir(tmp_path)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    pids = []
    try:
        # From a process of its own, so the server isn't this one's child (whose zombie would look alive to stop).
        subprocess.run(FACTORY + ["serve", "--background", "--no-menubar", "--port", str(port)], check=True,
                       capture_output=True, timeout=60)
        before = machine.read_server()
        pids.append(before["pid"])
        assert menubar.launch() == 0
        icon_pid = machine.read_menubar()["pid"]
        pids.append(icon_pid)
        outcome = menubar.restart(selfupdate.Installed(ok=True, commit=LATEST), True, before)
        assert outcome.stop_error is None and outcome.start_error is None
        after = machine.read_server()
        pids.append(after["pid"])
        assert after["pid"] != before["pid"] and cli.running_server(port) is not None
        assert after["flags"] == before["flags"]
        assert machine.read_menubar() == {"pid": icon_pid} and machine.lock_menubar() is None
        os.kill(icon_pid, 0)  # still the same icon
        log = tmp_path / "menubar.jsonl"
        assert len(log.read_text().splitlines()) == 1  # and no second one was started
    finally:
        for pid in pids:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)


def scratch_checkout(tmp_path: Path) -> tuple[Path, Path]:
    """A checkout of `main` with a local bare origin, and a second clone to push new commits from."""
    origin, checkout, other = tmp_path / "origin.git", tmp_path / "checkout", tmp_path / "other"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    for clone in (checkout, other):
        sh(tmp_path, "git", "clone", "-q", str(origin), str(clone))
        identify(clone)
        sh(clone, "git", "checkout", "-q", "-B", "main")
    (checkout / "README.md").write_text("factory\n")
    sh(checkout, "git", "add", ".")
    sh(checkout, "git", "commit", "-q", "-m", "first")
    sh(checkout, "git", "push", "-q", "origin", "main")
    sh(other, "git", "pull", "-q", "origin", "main")
    return checkout, other


def push_commit(other: Path, name: str) -> str:
    (other / name).write_text("new\n")
    sh(other, "git", "add", name)
    sh(other, "git", "commit", "-q", "-m", f"add {name}")
    sh(other, "git", "push", "-q", "origin", "main")
    return sh(other, "git", "rev-parse", "HEAD").strip()


def test_a_checkout_fast_forwards_main_and_syncs(machine_home, fake_uv, tmp_path):
    checkout, other = scratch_checkout(tmp_path)
    new = push_commit(other, "feature.py")
    calls = []
    outcome = updatable("checkout", LOCK, True, checkout=checkout).update(recording(calls))
    assert outcome.installed.ok and outcome.installed.commit == new
    assert sh(checkout, "git", "rev-parse", "HEAD").strip() == new and (checkout / "feature.py").exists()
    assert fake_uv() == [{"argv": ["sync"], "cwd": str(checkout.resolve())}]
    assert factory_calls(calls)[0] == ["stop", "--yes", "--keep-menubar"]
    # Already current: only the sync.
    outcome = updatable("checkout", None, False, checkout=checkout).update(recording(calls))
    assert outcome.installed.ok and outcome.installed.commit == new
    assert [c["argv"] for c in fake_uv()] == [["sync"]] * 2


def test_a_checkout_that_cant_fast_forward_changes_nothing(machine_home, fake_uv, tmp_path):
    checkout, other = scratch_checkout(tmp_path)
    head = sh(checkout, "git", "rev-parse", "HEAD").strip()
    push_commit(other, "feature.py")
    (checkout / "feature.py").write_text("mine\n")  # untracked, in the incoming commit's way
    calls = []
    outcome = updatable("checkout", LOCK, True, checkout=checkout).update(recording(calls))
    assert not outcome.installed.ok
    assert outcome.installed.reason == ("Git can't fast-forward main: these files would be overwritten: feature.py. "
                                        "Nothing was changed.")
    assert sh(checkout, "git", "rev-parse", "HEAD").strip() == head
    assert (checkout / "feature.py").read_text() == "mine\n"
    assert fake_uv() == [] and factory_calls(calls) == []
    assert selfupdate.outcome_dialog(outcome, OWN).title == "The update wasn't installed"


def test_checkout_failures_in_one_line():
    from software_factory.gitops import CheckoutUpdate
    reason = selfupdate._checkout_reason
    assert reason(CheckoutUpdate("local-commits")) == "main has commits that aren't on GitHub"
    assert reason(CheckoutUpdate("busy")) == "a merge, rebase, cherry-pick or bisect is under way in the checkout"
    assert reason(CheckoutUpdate("offline", detail="fatal: x\nfatal: no route\n")) == (
        "couldn't fetch from origin: fatal: no route")
    assert reason(CheckoutUpdate("failed", detail="error: a\nerror: b")) == "error: b"


def test_restart_flags():
    assert selfupdate.restart_flags(None) == []
    assert selfupdate.restart_flags({"flags": FLAGS}) == ["--host", "0.0.0.0", "--port", "9000", "--watch=",
                                                          "--tailnet"]
    assert selfupdate.restart_flags({"flags": {"watch": "30", "tailnet": "yes", "port": True}}) == ["--watch=30"]
    assert selfupdate.restart_flags(OLD_LOCK) == ["--host", "127.0.0.1", "--port", "8765"]
    assert selfupdate.restart_flags({"host": 7, "port": "8765", "flags": None}) == []


# ---- the command ---------------------------------------------------------------------------

def test_importing_never_loads_pyobjc():
    code = ("import software_factory.cli, software_factory.menubar, software_factory.updates, "
            "software_factory.selfupdate, sys; "
            "assert not {'objc','AppKit','Foundation','PyObjCTools'} & set(sys.modules)")
    subprocess.run([sys.executable, "-c", code], check=True)


def test_menubar_is_for_macos_only(monkeypatch, capsys):
    monkeypatch.delenv("FACTORY_MENUBAR")
    monkeypatch.setattr(sys, "platform", "linux")
    assert cli.main(["menubar"]) == 1
    assert capsys.readouterr().err == "factory: factory menubar is for macOS only\n"


def test_menubar_without_pyobjc_says_reinstall(monkeypatch, capsys):
    monkeypatch.delenv("FACTORY_MENUBAR")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(menubar, "has_pyobjc", lambda: False)
    assert cli.main(["menubar"]) == 1
    assert capsys.readouterr().err == (
        "factory: factory menubar needs PyObjC, which this install is missing. Reinstall the factory with:\n"
        "  uv tool install --reinstall git+https://github.com/stefanwebb/software-factory\n"
        "(in a checkout: uv sync)\n")


def test_install_hints_never_mention_the_menubar_extra(machine_home, fake_uv, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("FACTORY_MENUBAR")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(menubar, "has_pyobjc", lambda: False)
    assert menubar.command() == 1
    checkout, other = scratch_checkout(tmp_path)
    push_commit(other, "feature.py")
    monkeypatch.setenv("FAKE_UV_FAIL", "error: no network")
    outcome = updatable("checkout", LOCK, True, checkout=checkout).update(recording([]))
    assert not outcome.installed.ok
    texts = [menubar.unavailable(), capsys.readouterr().err, menubar.INSTALL, outcome.installed.reason,
             selfupdate.__doc__]
    for text in texts:
        assert "[menubar]" not in text and "--extra" not in text, text
        assert not re.search(r"menubar extra", text, re.IGNORECASE), text


def test_pyobjc_is_a_macos_dependency():
    project = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())["project"]
    assert "pyobjc-framework-Cocoa>=10; sys_platform == 'darwin'" in project["dependencies"]
    assert project["optional-dependencies"]["menubar"] == []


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
    assert menubar._child_argv(7) == [os.environ["FACTORY_MENUBAR"], "--lock-fd", "7"]  # the tests' stand-in
    monkeypatch.delenv("FACTORY_MENUBAR")
    assert menubar._child_argv(7) == [sys.executable, "-m", "software_factory.menubar", "--lock-fd", "7"]
    monkeypatch.setattr(menubar, "_child_argv", lambda fd, *extra: [sys.executable, "-c", READY, str(fd)])
    assert cli.main(["menubar"]) == 0
    assert capsys.readouterr().out == ("The factory's menu bar icon is running. Quit Factory in its menu stops it and "
                                       "the server.\n")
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
    monkeypatch.setattr(menubar, "_child_argv", lambda fd, *extra: [sys.executable, "-c", FAILS])
    assert cli.main(["menubar"]) == 1
    assert capsys.readouterr().err == (f"factory: the menu bar icon didn't start (it exited with status 3); the end of "
                                       f"{machine.menubar_log_path()}:\n  no window server\n")
    fd = machine.lock_menubar()
    assert fd is not None  # free again
    os.close(fd)


# ---- relaunching the icon after an update -----------------------------------------------

HANDS_OVER = """
import json, os, sys, time
from software_factory import machine
fd, record = int(sys.argv[1]), sys.argv[2]
with open(record, "w") as f:
    json.dump(sys.argv[3:], f)
machine.write_menubar(fd, {"pid": os.getpid()})
time.sleep(60)
"""

NEVER_UP = """
import sys, time
from software_factory import machine
machine.write_menubar(int(sys.argv[1]), {"starting": True})
time.sleep(60)
"""


def handing_over(monkeypatch, script: str, *args: str) -> list[subprocess.Popen]:
    """Run `script` as the new icon (with the lock's descriptor, `args` and the notice arguments); the processes
    started."""
    started, spawn = [], menubar._spawn

    def recorded(fd, *extra):
        started.append(spawn(fd, *extra))
        return started[-1]
    monkeypatch.setattr(menubar, "_spawn", recorded)
    monkeypatch.setattr(menubar, "_child_argv", lambda fd, *extra: [sys.executable, "-c", script, str(fd), *args,
                                                                    *extra])
    return started


@contextlib.contextmanager
def the_icon(c: menubar.Client):
    """The test as the running icon: it holds menubar.lock, which names it, and `c` knows the descriptor."""
    fd = machine.lock_menubar()
    machine.write_menubar(fd, {"pid": os.getpid()})
    c.lock_fd = fd
    try:
        yield fd
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def ended(procs: list[subprocess.Popen]) -> None:
    for proc in procs:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


@contextlib.contextmanager
def watching_the_lock():
    """Try to take menubar.lock all along; yields the list of times it was free."""
    stop, free = threading.Event(), []

    def poll() -> None:
        while not stop.is_set():
            if (fd := machine.lock_menubar()) is not None:
                free.append(fd)
                os.close(fd)
            time.sleep(0.005)
    thread = threading.Thread(target=poll)
    thread.start()
    try:
        yield free
    finally:
        stop.set()
        thread.join()


def test_an_update_hands_the_icon_over(fake_uv, monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("FACTORY_MENUBAR")  # the real icon's argv
    assert menubar._child_argv(7, "--x", "y") == [sys.executable, "-m", "software_factory.menubar", "--lock-fd", "7",
                                                  "--x", "y"]
    record = tmp_path / "argv.json"
    started = handing_over(monkeypatch, HANDS_OVER, str(record))
    calls = []
    c = updatable("uv-tool", LOCK, True)
    try:
        with the_icon(c):
            outcome = c.update(recording(calls))
            [proc] = started
            assert outcome.relaunched and outcome.relaunch_error is None
            assert machine.read_menubar() == {"pid": proc.pid}
            assert machine.lock_menubar() is None  # held by both, until the old icon exits
            assert os.getpgid(proc.pid) == proc.pid  # its own session
        assert machine.lock_menubar() is None  # the old icon's descriptor is gone: the new one holds it
        assert proc.poll() is None
        notice = selfupdate.outcome_dialog(outcome, OWN)
        assert notice == updates.Dialog(
            "The factory is updated to ccccccc",
            "ccccccc is installed. The server was restarted on it.\n\nThe menu bar icon has restarted on ccccccc.")
        assert json.loads(record.read_text()) == ["--notice-title", notice.title, "--notice-text", notice.text]
        assert [argv[0] for argv in factory_calls(calls)] == ["stop", "serve"]
        assert c.status.installed == LATEST and not c.status.updating
        assert f"menubar: update: the icon restarted as pid {proc.pid}\n" in capsys.readouterr().err
    finally:
        ended(started)


def test_the_lock_is_never_free_during_a_handover(fake_uv, monkeypatch, tmp_path):
    for script in (HANDS_OVER, FAILS):
        started = handing_over(monkeypatch, script, str(tmp_path / "argv.json"))
        c = updatable("uv-tool", None, False)
        try:
            with the_icon(c), watching_the_lock() as free:
                outcome = c.update(recording([]))
            assert free == [] and outcome.relaunched == (script is HANDS_OVER)
        finally:
            ended(started)


def failed_handover(c: menubar.Client, started: list[subprocess.Popen], reason: str) -> None:
    calls = []
    try:
        with the_icon(c):
            outcome = c.update(recording(calls))
            assert not outcome.relaunched and outcome.relaunch_error == reason
            assert all(proc.poll() is not None for proc in started)  # ended
            assert machine.read_menubar() == {"pid": os.getpid()}  # this icon again
            assert machine.lock_menubar() is None  # still held
            assert c.status.installed == LATEST and not c.status.updating
            dialog = selfupdate.outcome_dialog(outcome, OWN)
            assert dialog.text.endswith(
                f"\n\nThe menu bar icon couldn't restart on ccccccc ({reason}); it still runs a1b2c3d: Quit Factory "
                "from its menu, then run `factory serve` to start both on the new commit. Its output is in "
                f"{machine.menubar_log_path()}.")
    finally:
        ended(started)


def test_a_relaunch_that_exits_keeps_the_old_icon(fake_uv, monkeypatch, capsys):
    started = handing_over(monkeypatch, FAILS)
    failed_handover(updatable("uv-tool", LOCK, True), started, "it exited with status 3")
    assert len(started) == 1
    assert "menubar: update: the icon didn't restart: it exited with status 3\n" in capsys.readouterr().err
    assert machine.menubar_log_path().read_text() == "no window server\n"
    # One that can't be started at all.
    monkeypatch.setattr(menubar, "_child_argv", lambda fd, *extra: [str(FAKE_BIN / "missing-python")])
    failed_handover(updatable("uv-tool", None, False), [], "it couldn't be started: No such file or directory")


def test_a_relaunch_that_never_comes_up_keeps_the_old_icon(fake_uv, monkeypatch):
    monkeypatch.setattr(menubar, "READY_WAIT", 0.5)
    started = handing_over(monkeypatch, NEVER_UP)
    failed_handover(updatable("uv-tool", LOCK, True), started, "it wasn't up within 0.5 seconds")


def test_a_failed_install_relaunches_nothing(fake_uv, monkeypatch):
    monkeypatch.setenv("FAKE_UV_FAIL", "error: no network")

    def never(fd, *extra):
        raise AssertionError("an icon was started")
    monkeypatch.setattr(menubar, "_child_argv", never)
    c = updatable("uv-tool", LOCK, True)
    with the_icon(c):
        outcome = c.update(recording([]))
        assert not outcome.installed.ok and not outcome.relaunched and outcome.relaunch_error is None
        assert machine.read_menubar() == {"pid": os.getpid()}
    assert selfupdate.outcome_dialog(outcome, OWN).title == "The update wasn't installed"


def test_the_child_passes_its_notice_on(monkeypatch, tmp_path):
    import types

    import software_factory
    runs = []
    fake = types.ModuleType("software_factory.menubar_app")
    fake.run = lambda fd, notice=None: runs.append((fd, notice))
    monkeypatch.setitem(sys.modules, "software_factory.menubar_app", fake)
    monkeypatch.setattr(software_factory, "menubar_app", fake, raising=False)
    fd = os.open(tmp_path / "lock", os.O_RDWR | os.O_CREAT)
    try:
        assert menubar.main(["--lock-fd", str(fd)]) == 0
        assert menubar.main(["--lock-fd", str(fd), "--notice-title", "Updated", "--notice-text", "a\n\nb"]) == 0
        assert runs == [(fd, None), (fd, updates.Dialog("Updated", "a\n\nb"))]
        with pytest.raises(SystemExit):
            menubar.main(["--lock-fd", str(fd), "--notice-title", "Updated"])
        assert len(runs) == 2
    finally:
        os.close(fd)


def test_outcome_dialogs_after_a_relaunch():
    installed = selfupdate.Installed(True, LATEST)
    done = "The menu bar icon has restarted on ccccccc."
    failed = (f"The menu bar icon couldn't restart on ccccccc (it exited with status 3); it still runs a1b2c3d: Quit "
              "Factory from its menu, then run `factory serve` to start both on the new commit. Its output is in "
              f"{machine.menubar_log_path()}.")
    for outcome, before in [
        (selfupdate.Outcome(installed, True), "ccccccc is installed. The server was restarted on it."),
        (selfupdate.Outcome(installed, True, stop_error="busy"),
         "ccccccc is installed, but the server couldn't be stopped: busy\n\nThe server still runs the old commit: "
         "restart it with Quit Factory, then run `factory serve`."),
        (selfupdate.Outcome(installed, True, start_error="port 9000 is in use"),
         "ccccccc is installed and the server was stopped, but it didn't start again: port 9000 is in use. Show log "
         "has the rest."),
    ]:
        title = selfupdate.outcome_dialog(outcome, OWN).title
        assert selfupdate.outcome_dialog(replace(outcome, relaunched=True), OWN) == updates.Dialog(
            title, f"{before}\n\n{done}")
        assert selfupdate.outcome_dialog(replace(outcome, relaunch_error="it exited with status 3"), OWN) == (
            updates.Dialog(title, f"{before}\n\n{failed}"))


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
    for url in ("https://github.com/o/n.git", "ssh://git@github.com/o/n.git/", "https://github.com/o/n/",
                "git@github.com:o/n.git", "git@github.com:o/n", "git@github.com:o/n/", "git@github.com:o/n.git/"):
        assert revision.detect(git_install(url), tmp_path).github == "o/n", url
    for url in ("https://gitlab.com/o/n", "file:///src/n", "http://github.com/o/n", "https://github.com/o/n/x",
                "https://github.com/o", "https://github.com/o/n%20x", None,
                "git@gitlab.com:o/n.git", "git@GitHub.com:o/n", "git@github.com.evil.com:o/n", "me@github.com:o/n",
                "github.com:o/n.git", "@github.com:o/n", "git@github.com:o", "git@github.com:o/n/x",
                "git@github.com:/o/n", "git@github.com:o//n", "git@github.com:o/.git", "git@github.com:",
                "git@github.com:o/n x", "git@github.com:o/n\n", " git@github.com:o/n", "git@github.com:o/n%20x",
                "git@github.com:22/o/n"):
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
