"""Ending what an agent run leaves running (reap.py): the fake claude's `_leave` plays a forgotten dev server."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import settle
from software_factory import claude, reap
from software_factory.sandbox import REDACTED, Sandbox


@pytest.fixture(autouse=True)
def quick_samples(monkeypatch) -> None:
    monkeypatch.setattr(reap, "SAMPLE_SECONDS", 0.1)


@pytest.fixture
def bystander(sandbox):
    """Start processes of the test's own (`start(cwd)`), in their own sessions; killed when the test ends."""
    started: list[subprocess.Popen] = []

    def start(cwd: Path) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"], cwd=cwd, start_new_session=True)
        started.append(p)
        return p

    yield start
    for p in started:
        p.kill()
        p.wait()


def alive(pid: int) -> bool:
    return reap.start_time(pid) is not None


def left_pid(sandbox, name: str) -> int:
    return int((sandbox.claude_dir / f"left-{name}.pid").read_text())


async def until(check, timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.05)


async def run_builder(sandbox, number: int, builder: dict, factory=None) -> tuple:
    sandbox.add_issue(number, "Leaves a server running")
    sandbox.scenario(builder=[builder])
    f = factory or sandbox.factory()
    job = await f.run_issue(number)
    await settle(f)
    return f, job


async def test_a_finished_run_ends_what_it_left_and_reports_it_without_the_environment(sandbox, caplog):
    secret = f"s3cr3t-{secrets.token_hex(8)}"
    (sandbox.claude_dir / "left-secret").write_text(secret)
    caplog.set_level(logging.DEBUG)
    sandbox.add_issue(1, "Leaves a server running")
    sandbox.scenario(builder=[{"_leave": {"name": "server"}, "_sleep": 0.5}])
    f = sandbox.factory()
    events, _ = f.bus.subscribe()
    job = await f.run_issue(1)
    await settle(f)
    assert job["stage"] == "approved", job.get("error")
    pid = left_pid(sandbox, "server")
    assert not alive(pid)

    run = next(r for r in job["runs"] if r["agent"] == "builder")
    assert len(run["ended_processes"]) == 1
    ended = run["ended_processes"][0]
    assert "python" in ended.lower() and len(ended.split()) <= 5 and len(ended) <= 80
    lines = [a["text"] for a in job["activity"] if a["text"].startswith("ended ")]
    assert lines == [f"ended 1 process the builder left running: {ended}"]
    tracked = run["processes"]
    assert len(tracked["mark"]) == 32 and set(tracked) == {"mark", "seen"}
    assert tracked["seen"] and all(set(s) == {"pid", "started"} for s in tracked["seen"])

    published = []
    while not events.empty():
        published.append(json.dumps(events.get_nowait()))
    stored = (f.job_dir(job) / "job.json").read_text()
    run_log = (f.job_dir(job) / run["log"]).read_text()
    for text in (stored, run_log, caplog.text, *published):
        assert secret not in text
    mark = tracked["mark"]
    assert mark not in run_log and mark not in caplog.text and mark not in json.dumps(job["activity"])
    # The other runs left nothing: nothing else was ended.
    assert all("ended_processes" not in r for r in job["runs"] if r is not run)


async def test_a_failed_run_ends_what_it_left(sandbox):
    f, job = await run_builder(sandbox, 2, {"_leave": {"name": "server"}, "_sleep": 0.3, "_fail": "boom"})
    run = next(r for r in job["runs"] if r["agent"] == "builder")
    assert run["status"] == "error"
    assert not alive(left_pid(sandbox, "server"))
    assert len(run["ended_processes"]) == 1


async def test_a_cancelled_run_ends_what_it_left(sandbox):
    sandbox.add_issue(3, "Slow, leaves a server")
    sandbox.scenario(builder=[{"_leave": {"name": "server"}, "_sleep": 30}])
    f = sandbox.factory()
    job = await f.run_issue(3)
    await until(lambda: (sandbox.claude_dir / "left-server.pid").exists())
    pid = left_pid(sandbox, "server")
    assert alive(pid)
    await f.cancel(job["id"])
    assert job["stage"] == "cancelled"
    assert not alive(pid)
    run = next(r for r in job["runs"] if r["agent"] == "builder")
    assert run["status"] == "cancelled" and len(run["ended_processes"]) == 1


async def test_a_process_that_ignores_sigterm_gets_sigkill(sandbox):
    f, job = await run_builder(sandbox, 4, {"_leave": {"name": "stubborn", "ignore_term": True}, "_sleep": 0.3})
    assert job["stage"] == "approved", job.get("error")
    assert (sandbox.claude_dir / "left-stubborn.term").exists()  # it got SIGTERM and stayed
    assert not alive(left_pid(sandbox, "stubborn"))  # SIGKILL ended it


async def test_parallel_reviewers_each_end_only_their_own(sandbox):
    sandbox.add_issue(5, "Two reviewers")
    sandbox.scenario(intake=[{"surfaces": ["security"]}],
                     **{"reviewer-code": [{"_leave": {"name": "code"}, "_sleep": 0.3}],
                        "reviewer-security": [{"_leave": {"name": "security"}, "_sleep": 4}]})
    f = sandbox.factory()
    job = await f.run_issue(5)

    def run_of(agent: str) -> dict | None:
        return next((r for r in job["runs"] if r["agent"] == agent), None)

    await until(lambda: (run := run_of("reviewer-code")) is not None and run["status"] != "running")
    assert run_of("reviewer-security")["status"] == "running"
    assert not alive(left_pid(sandbox, "code"))
    assert alive(left_pid(sandbox, "security"))
    assert len(run_of("reviewer-code")["ended_processes"]) == 1
    await settle(f)
    assert job["stage"] == "approved", job.get("error")
    assert not alive(left_pid(sandbox, "security"))
    assert len(run_of("reviewer-security")["ended_processes"]) == 1


async def test_a_bystander_in_the_worktree_is_never_ended(sandbox, bystander):
    sandbox.add_issue(6, "Leaves a server, next to the operator's")
    sandbox.scenario(builder=[{"_leave": {"name": "server"}, "_sleep": 1}])
    f = sandbox.factory()
    job = await f.run_issue(6)
    await until(lambda: (sandbox.claude_dir / "left-server.pid").exists())
    mine = bystander(Path(job["worktree"]))
    await settle(f)
    assert job["stage"] == "approved", job.get("error")
    assert not alive(left_pid(sandbox, "server"))
    assert mine.poll() is None and alive(mine.pid)


async def test_startup_ends_what_an_interrupted_run_left(sandbox, bystander, monkeypatch):
    sandbox.add_issue(7, "Crashes while a server runs")
    sandbox.scenario(builder=[{"_leave": {"name": "server"}, "_sleep": 30}])
    f = sandbox.factory()

    async def no_sweep(tracking, outcome) -> None:  # as if the server died: nothing after the run is done
        pass

    monkeypatch.setattr(claude, "_sweep", no_sweep)
    job = await f.run_issue(7)
    await until(lambda: (sandbox.claude_dir / "left-server.pid").exists())
    mine = bystander(Path(job["worktree"]))
    await asyncio.sleep(0.3)  # a sample or two
    await f.cancel(job["id"])
    pid = left_pid(sandbox, "server")
    assert alive(pid)

    path = f.job_dir(job) / "job.json"
    stored = json.loads(path.read_text())
    stored["stage"] = "build"
    run = next(r for r in stored["runs"] if r["agent"] == "builder")
    run["status"] = "running"
    run.pop("ended_processes", None)
    path.write_text(json.dumps(stored))
    monkeypatch.undo()

    g = sandbox.factory()
    again = g.store.get(job["id"])
    run = next(r for r in again["runs"] if r["agent"] == "builder")
    assert run["status"] == "interrupted"
    assert not alive(pid)
    assert len(run["ended_processes"]) == 1 and "python" in run["ended_processes"][0].lower()
    assert any(a["text"].startswith("ended 1 process the builder left running: ") for a in again["activity"])
    assert mine.poll() is None and alive(mine.pid)


async def test_old_runs_without_a_record_are_left_alone(sandbox):
    sandbox.add_issue(8, "Old")
    f = sandbox.factory()
    job = f.store.create({"number": 8, "title": "Old", "url": "u"})
    job["stage"] = "build"
    job["runs"].append({"id": "01-builder", "status": "running", "kind": "agent", "agent": "builder"})
    f.store.save(job)
    again = sandbox.factory().store.get(job["id"])
    assert again["runs"][0]["status"] == "interrupted" and "ended_processes" not in again["runs"][0]


async def test_a_sandbox_with_a_pid_namespace_is_swept_by_its_mark_only(sandbox):
    assert reap.samples(sandboxed=True, pid_namespace=True) is False
    assert reap.samples(sandboxed=False, pid_namespace=True) is True
    assert reap.samples(sandboxed=True, pid_namespace=False) is True
    f = sandbox.factory()  # the default follows the platform: Linux's srt runs bwrap --unshare-pid
    assert Sandbox(f.config).pid_namespace is sys.platform.startswith("linux")

    f.sandbox.pid_namespace = True  # the fake srt has no namespace: only the mark can find what's left
    _, job = await run_builder(sandbox, 9, {"_leave": {"name": "server"}, "_sleep": 0.5}, factory=f)
    assert job["stage"] == "approved", job.get("error")
    run = next(r for r in job["runs"] if r["agent"] == "builder")
    assert len(run["processes"]["mark"]) == 32 and run["processes"]["seen"] == []
    assert not alive(left_pid(sandbox, "server"))
    assert len(run["ended_processes"]) == 1
    lines = [a["text"] for a in job["activity"] if a["text"].startswith("ended ")]
    assert lines == [f"ended 1 process the builder left running: {run['ended_processes'][0]}"]


async def test_startup_ends_what_an_interrupted_mark_only_run_left(sandbox, bystander, monkeypatch):
    sandbox.add_issue(10, "Crashes while a server runs, in a PID namespace")
    sandbox.scenario(builder=[{"_leave": {"name": "server"}, "_sleep": 30}])
    f = sandbox.factory()
    f.sandbox.pid_namespace = True

    async def no_sweep(tracking, outcome) -> None:  # as if the server died: nothing after the run is done
        pass

    monkeypatch.setattr(claude, "_sweep", no_sweep)
    job = await f.run_issue(10)
    await until(lambda: (sandbox.claude_dir / "left-server.pid").exists())
    mine = bystander(Path(job["worktree"]))
    await asyncio.sleep(0.3)
    await f.cancel(job["id"])
    pid = left_pid(sandbox, "server")
    assert alive(pid)

    path = f.job_dir(job) / "job.json"
    stored = json.loads(path.read_text())
    stored["stage"] = "build"
    run = next(r for r in stored["runs"] if r["agent"] == "builder")
    assert run["processes"]["seen"] == []
    run["status"] = "running"
    run.pop("ended_processes", None)
    path.write_text(json.dumps(stored))
    monkeypatch.undo()

    g = sandbox.factory()
    again = g.store.get(job["id"])
    run = next(r for r in again["runs"] if r["agent"] == "builder")
    assert run["status"] == "interrupted"
    assert not alive(pid)
    assert len(run["ended_processes"]) == 1 and "python" in run["ended_processes"][0].lower()
    assert any(a["text"].startswith("ended 1 process the builder left running: ") for a in again["activity"])
    assert mine.poll() is None and alive(mine.pid)


def test_a_reused_pid_is_not_signalled():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"], start_new_session=True)
    try:
        started = reap.start_time(p.pid)
        assert started
        other = reap.Proc(p.pid, 1, p.pid, p.pid, 0, started + "1", "sleep")
        assert reap.end_sync([other], "test", 0.1) == []
        assert p.poll() is None
        same = reap.Proc(p.pid, 1, p.pid, p.pid, 0, started, "sleep")
        assert reap.end_sync([same], "test", 1) == [same]
        assert p.wait(5) is not None
    finally:
        p.kill()
        p.wait()


def test_find_proves_a_process_by_its_mark_or_its_sample_and_takes_its_session():
    mark = reap.new_mark()
    code = ("import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)']);"
            " time.sleep(600)")
    leader = subprocess.Popen([sys.executable, "-c", code], start_new_session=True,
                              env={**os.environ, reap.MARK_VAR: mark})
    try:
        deadline = time.monotonic() + 10
        while len(reap.descendants(reap.list_processes(), [leader.pid])) < 1:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        child = reap.descendants(reap.list_processes(), [leader.pid]).pop()
        assert reap.has_mark(leader.pid, mark) and not reap.has_mark(leader.pid, reap.new_mark())
        by_mark = {p.pid for p in reap.find(mark, [], "test")}
        sample = [{"pid": leader.pid, "started": reap.start_time(leader.pid)}]
        by_sample = {p.pid for p in reap.find(None, sample, "test")}
        assert by_mark == by_sample == {leader.pid, child}
        wrong = [{"pid": leader.pid, "started": "0.000000"}]
        assert reap.find(reap.new_mark(), wrong, "test") == []  # no proof: another mark, another start time
    finally:
        os.killpg(leader.pid, signal.SIGKILL)
        leader.wait()


def test_find_never_matches_the_factory_its_group_or_another_users_process():
    procs = reap.list_processes()
    seen = [{"pid": p.pid, "started": p.started} for p in procs
            if p.pid in (1, os.getpid()) or p.pgid == os.getpgid(0) or p.uid != os.getuid()]
    assert any(s["pid"] == os.getpid() for s in seen)
    assert reap.find(None, seen, "test", procs) == []


def test_describe_cuts_the_command_and_redacts_secrets():
    token = "sk-ant-oat01-abcdef"
    assert reap.describe(f"uv run python scripts/demo_server.py --port 6020 --token {token}", [token]) \
        == "uv run python scripts/demo_server.py --port"
    assert reap.describe(f"curl -H {token} x y z", [token]) == f"curl -H {REDACTED} x y"
    assert len(reap.describe("x" * 200, [])) == 80
    assert reap.summary("reviewer-ui", ["a"]) == "ended 1 process the reviewer-ui left running: a"
    assert reap.summary("builder", list("abcdef")) == "ended 6 processes the builder left running: a; b; c; d; e; …"


def test_failures_are_logged_and_never_raised(monkeypatch, caplog):
    def broken():
        raise PermissionError("no process table")

    monkeypatch.setattr(reap, "list_processes", broken)
    assert reap.find(reap.new_mark(), [], "01-builder") == []
    assert reap.tree(os.getpid(), "01-builder") == []
    assert [r.levelname for r in caplog.records] == ["WARNING", "WARNING"]
    assert all("run 01-builder" in r.getMessage() for r in caplog.records)
    gone = reap.Proc(2 ** 22 + 7, 1, 1, 1, os.getuid(), "1.0")
    assert reap.end_sync([gone], "01-builder", 0.1) == []
