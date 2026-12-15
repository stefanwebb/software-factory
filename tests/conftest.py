"""A sandbox repo with a local bare `origin`, and fake `claude`, `gh` and `srt` CLIs."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import signal
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pytest

from software_factory import config as config_mod
from software_factory import reap
from software_factory.factory import Factory
from software_factory.github import GitHub

FAKE_BIN = Path(__file__).parent / "fake_bin"

CONFIG = """
concurrency = 2
max_rounds = 3
base_branch = "main"
auto_merge = {auto_merge}

[models]
intake = "haiku"
spec-writer = "haiku"
builder = "sonnet"
approver = "haiku"
merger = "haiku"

[ci]
poll = 0.02
none_after = 0.2
timeout = 10
settle = 0
reruns = 0

[sandbox]
enabled = true
token_file = "{token_file}"
env = ["FAKE_CLAUDE_DIR"]
"""

TOKEN = "sk-ant-oat01-test-token-0123456789"

def sh(cwd: Path, *cmd: str) -> str:
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout


def write_atomically(path: Path, text: str) -> None:
    """Write `text` to a temporary file next to `path`, then move it into place, so a reader never sees it partly
    written. Callers hold a lock, so the fixed temporary name is never shared."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


@dataclass
class Sandbox:
    repo: Path
    origin: Path
    claude_dir: Path
    gh_state: Path

    def scenario(self, **roles) -> None:
        (self.claude_dir / "scenario.json").write_text(json.dumps(roles))

    def calls(self) -> list[dict]:
        path = self.claude_dir / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def gh(self) -> dict:
        return json.loads(self.gh_state.read_text())

    def gh_calls(self) -> list[list[str]]:
        return self.gh().get("calls", [])

    @contextmanager
    def change_gh(self) -> Iterator[dict]:
        """Change the fake gh's state under its lock (gh.lock, as tests/fake_bin/gh takes it) and replace the file
        atomically; nothing is written if the block raises."""
        with self.gh_state.with_suffix(".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self.gh()
            yield state
            write_atomically(self.gh_state, json.dumps(state))

    def add_issue(self, number: int, title: str, labels=("factory",), author: str | None = "alice",
                  body="Please add it.", label_events=True) -> None:
        """An open issue; each initial label gets a label event by the operator unless `label_events` is off.

        `author=None` is an issue whose author account was deleted."""
        with self.change_gh() as state:
            state["issues"][str(number)] = {
                "number": number, "title": title, "body": body, "author": {"login": author} if author else None,
                "labels": list(labels), "state": "OPEN", "url": f"https://github.com/acme/demo/issues/{number}",
                "comments": [], "edits": [],
                "label_events": [{"label": name, "actor": "operator", "at": self._stamp(state)}
                                 for name in labels] if label_events else [],
            }

    def set_labels(self, number: int, labels) -> None:
        with self.change_gh() as state:
            state["issues"][str(number)]["labels"] = list(labels)

    def close_issue(self, number: int, merged_pr: int | None = None, reason: str = "COMPLETED") -> None:
        """Close an issue with state reason `reason`; with `merged_pr`, as closed by that pull request, merged."""
        with self.change_gh() as state:
            issue = state["issues"][str(number)]
            issue["state"], issue["state_reason"] = "CLOSED", reason
            if merged_pr is not None:
                issue["closed_by_pr"] = merged_pr
                pr = state["prs"].setdefault(str(merged_pr), {
                    "number": merged_pr, "url": f"https://github.com/acme/demo/pull/{merged_pr}", "head": "elsewhere",
                    "base": "main", "title": f"Closes #{number}", "body": f"Closes #{number}", "isDraft": False,
                    "createdAt": "2026-01-01T00:00:00Z", "comments": [], "reviews": [], "review_comments": []})
                pr["state"] = "MERGED"

    def edit_body_as(self, number: int, login: str, body: str) -> str:
        """Edit the issue's body as `login`; returns the edit's time."""
        with self.change_gh() as state:
            issue, at = state["issues"][str(number)], self._stamp(state)
            issue["body"] = body
            issue["edits"].append({"at": at, "editor": login})
        return at

    def relabel(self, number: int, actor: str = "operator", label: str = "factory") -> str:
        """Remove and re-apply `label`: a new label event; returns its time."""
        with self.change_gh() as state:
            issue, at = state["issues"][str(number)], self._stamp(state)
            if label not in issue["labels"]:
                issue["labels"].append(label)
            issue["label_events"].append({"label": label, "actor": actor, "at": at})
        return at

    def set_offline(self, flag: bool) -> None:
        with self.change_gh() as state:
            state["offline"] = flag

    def set_ci(self, mode: str | None = None, **fields) -> None:
        """How the fake gh plays PR checks: `mode` is auto, pass, fail, none, status or flaky; `fields` are
        ci_late, ci_pending, ci_stale, ci_base_moves, ci_log, ci_rerun_stale or ci_rerun_error (see fake_bin/gh)."""
        with self.change_gh() as state:
            if mode is not None:
                state["ci"] = mode
            state.update(fields)

    def set_base_ci(self, plays: dict | None = None, **fields) -> None:
        """How the fake gh plays a base commit's checks: `plays` is base_ci, {"<sha>" or "*": {"<job>": state}};
        `fields` are base_ci_error, base_ci_pending or ci_from_base (see fake_bin/gh)."""
        with self.change_gh() as state:
            if plays is not None:
                state["base_ci"] = plays
            state.update(fields)

    def base_sha(self) -> str:
        """The base branch's commit on origin."""
        return sh(self.origin, "git", "rev-parse", "main").strip()

    def set_issue_list_fails(self, flag: bool) -> None:
        """Make `gh issue list --state all` (the read of every issue) fail, and no other call."""
        with self.change_gh() as state:
            state["issue_list_fails"] = flag

    def set_queue_list_fails(self, flag: bool) -> None:
        """Make `gh issue list --label` (the open queued issues) fail, and no other call."""
        with self.change_gh() as state:
            state["queue_list_fails"] = flag

    def comment_as(self, number: int, login: str | None, body: str) -> None:
        """A comment on an issue; `login=None` is one whose author account was deleted."""
        with self.change_gh() as state:
            state["issues"][str(number)]["comments"].append(
                {"author": {"login": login} if login else None, "body": body, "createdAt": self._stamp(state), "includesCreatedEdit": False})

    def edit_comment_as(self, number: int, index: int, body: str) -> None:
        """Edit the issue's `index`th comment (its author is unchanged); gh then reports it as edited."""
        with self.change_gh() as state:
            state["issues"][str(number)]["comments"][index].update(body=body, includesCreatedEdit=True)

    def set_issue(self, number: int, **fields) -> None:
        with self.change_gh() as state:
            state["issues"][str(number)].update(fields)

    @staticmethod
    def _stamp(state: dict) -> str:
        """The next time on the fake gh's clock, in its format."""
        state["clock"] = state.get("clock", 0) + 1
        return datetime.fromtimestamp(1_700_000_000 + state["clock"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def _id(state: dict) -> int:
        state["next_id"] = state.get("next_id", 0) + 1
        return state["next_id"]

    def pr_comment_as(self, pr: int, login: str, body: str) -> int:
        with self.change_gh() as state:
            cid = self._id(state)
            state["prs"][str(pr)]["comments"].append(
                {"id": cid, "author": {"login": login}, "body": body, "createdAt": self._stamp(state)})
        return cid

    def pr_review_as(self, pr: int, login: str, body: str = "", state: str = "COMMENTED", inline=()) -> int:
        """A review with inline comments [(path, line or None, body)]; PENDING ones have no submitted_at."""
        with self.change_gh() as gh:
            p = gh["prs"][str(pr)]
            rid = self._id(gh)
            for path, line, text in inline:
                p["review_comments"].append({"id": self._id(gh), "user": {"login": login}, "body": text, "path": path,
                                             "line": line, "pull_request_review_id": rid,
                                             "created_at": self._stamp(gh)})
            p["reviews"].append({"id": rid, "user": {"login": login}, "body": body, "state": state,
                                 "submitted_at": None if state == "PENDING" else self._stamp(gh)})
        return rid

    def advance_base(self, path: str, text: str) -> str:
        """Commit `path` with `text` on main in the repo and push it to origin; returns the commit."""
        (self.repo / path).write_text(text)
        sh(self.repo, "git", "add", path)
        sh(self.repo, "git", "commit", "-q", "-m", f"base changes {path}")
        sh(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        return sh(self.repo, "git", "rev-parse", "HEAD").strip()

    def push_from_elsewhere(self, path: str, text: str, subject: str | None = None) -> str:
        """Commit `path` with `text` on main in a second clone of origin and push it, leaving the repo's checkout
        behind; returns the commit."""
        clone = self.repo.parent / "elsewhere"
        if not clone.exists():
            sh(self.repo.parent, "git", "clone", "-q", str(self.origin), str(clone))
            identify(clone)
        sh(clone, "git", "pull", "-q", "--ff-only", "origin", "main")
        (clone / path).parent.mkdir(parents=True, exist_ok=True)
        (clone / path).write_text(text)
        sh(clone, "git", "add", path)
        sh(clone, "git", "commit", "-q", "-m", subject or f"elsewhere changes {path}")
        sh(clone, "git", "push", "-q", "origin", "HEAD:main")
        return sh(clone, "git", "rev-parse", "HEAD").strip()

    def add_outside_pr(self, branch: str, path: str, text: str, *, base: str = "main", **fields) -> int:
        """A pull request made outside the factory: `branch`, cut from origin's `base` in a second clone with
        `path` committed on it, pushed, and opened against `base`. `fields` override the PR's (isDraft, state,
        cross_repository). Returns its number."""
        clone = self.repo.parent / "elsewhere"
        if not clone.exists():
            sh(self.repo.parent, "git", "clone", "-q", str(self.origin), str(clone))
            identify(clone)
        sh(clone, "git", "fetch", "-q", "origin")
        sh(clone, "git", "checkout", "-q", "-B", branch, f"origin/{base}")
        (clone / path).parent.mkdir(parents=True, exist_ok=True)
        (clone / path).write_text(text)
        sh(clone, "git", "add", path)
        sh(clone, "git", "commit", "-q", "-m", f"{branch}: {path}")
        sh(clone, "git", "push", "-q", "-f", "origin", f"HEAD:refs/heads/{branch}")
        with self.change_gh() as state:
            number = state.get("next_pr", 100)
            state["next_pr"] = number + 1
            state["prs"][str(number)] = {
                "number": number, "url": f"https://github.com/acme/demo/pull/{number}", "state": "OPEN",
                "isDraft": False, "head": branch, "base": base, "title": f"Hand-made {branch}", "body": "",
                "createdAt": self._stamp(state), "comments": [], "reviews": [], "review_comments": [],
                "author": "someone", **fields}
        return number

    def factory(self, **overrides) -> Factory:
        cfg = config_mod.load(self.repo)
        for k, v in overrides.items():
            cfg.data[k] = v
        f = Factory(cfg, GitHub(self.repo, str(FAKE_BIN / "gh")))
        f.claude_bin = str(FAKE_BIN / "claude")
        f.sandbox.binary = str(FAKE_BIN / "srt")
        f.sandbox.pid_namespace = False  # the fake srt has no PID namespace: the factory ends what runs leave
        f.reap_grace = 0.5
        f.startup()
        return f


# Which CI job runs each test file (.github/workflows/ci.yml has one job per group, all in parallel). A file
# that isn't listed runs with "units", so a new test file is never left out. Tests marked `extended` are the
# "extended" group whatever their file: slower edge cases that run on main, nightly and on request, not on
# every pull request.
GROUPS = {
    "test_pipeline": "pipeline",
    "test_merge": "merge",
    "test_feedback": "feedback",
    "test_queue": "queue",
    "test_followups": "followups",
    "test_machine": "server",
    "test_hostile": "hostile",
}
ALL_GROUPS = ("units", *dict.fromkeys(GROUPS.values()), "extended")


def group_of(item) -> str:
    if item.get_closest_marker("extended"):
        return "extended"
    return GROUPS.get(Path(str(item.fspath)).stem, "units")


def pytest_addoption(parser) -> None:
    parser.addoption("--group", action="append", choices=ALL_GROUPS, default=[],
                     help="run only this group of tests (repeatable); without it, every test runs")


def pytest_collection_modifyitems(config, items) -> None:
    wanted = set(config.getoption("--group"))
    if not wanted:
        return
    keep = [item for item in items if group_of(item) in wanted]
    config.hook.pytest_deselected(items=[item for item in items if group_of(item) not in wanted])
    items[:] = keep


@pytest.fixture(autouse=True)
def machine_home(tmp_path: Path, monkeypatch) -> Iterator[Path]:
    """Each test gets its own machine folder (the list of repositories lives there), a server port
    nothing listens on, a notifier that only records what it was asked to show, and a stand-in menu bar
    icon (fake_bin/menubar), never a real one; an icon still up afterwards is killed."""
    home = tmp_path / "factory-home"
    home.mkdir()
    (home / "config.toml").write_text("[server]\nport = 1\n")
    monkeypatch.setenv("FACTORY_HOME", str(home))
    monkeypatch.setenv("FACTORY_NOTIFY", str(FAKE_BIN / "notify"))
    monkeypatch.setenv("FAKE_NOTIFY_LOG", str(tmp_path / "notifications.jsonl"))
    monkeypatch.setenv("FACTORY_MENUBAR", str(FAKE_BIN / "menubar"))
    monkeypatch.setenv("FAKE_MENUBAR_LOG", str(tmp_path / "menubar.jsonl"))
    yield home
    lock = home / "menubar.lock"
    if not lock.exists():
        return
    fd = os.open(lock, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:  # an icon still holds it
        with suppress(ValueError, OSError):
            pid = json.loads(lock.read_text()).get("pid")
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 1:
                os.kill(pid, signal.SIGKILL)
    finally:
        os.close(fd)


def identify(repo: Path) -> None:
    """Give a test repository its own git identity. Agents commit with the identity in their repository's
    config and nothing from the environment (`Sandbox._gitconfig`), so every repository a test's agents
    commit in needs this: a clone without it only works where git can guess an identity or the developer
    has a global one, which CI's runners can't and don't. `useConfigOnly` stops the guessing everywhere."""
    for k, v in (("user.email", "factory@example.com"), ("user.name", "Factory Test"), ("user.useConfigOnly", "true"),
                 ("commit.gpgsign", "false")):
        sh(repo, "git", "config", k, v)


def build_sandbox(tmp_path: Path, setenv) -> Sandbox:
    """A scratch repository with a bare `origin`, set up for the fake CLIs; `setenv(name, value)` sets the
    environment they read. The `sandbox` fixture uses it, and so does scripts/demo_server.py."""
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    sh(tmp_path, "git", "clone", "-q", str(origin), str(repo))
    identify(repo)
    (repo / "factory").mkdir()
    (repo / "factory" / "config.toml").write_text(CONFIG.format(auto_merge="false",
                                                                token_file=tmp_path / "no-token-file"))
    (repo / ".gitignore").write_text("/factory/jobs/\n/factory/replays/\n/factory/queue-order.json\n/factory/auto-refresh.json\n/.worktrees/\n")
    (repo / "README.md").write_text("demo\n")
    sh(repo, "git", "add", ".")
    sh(repo, "git", "commit", "-q", "-m", "init")
    sh(repo, "git", "push", "-q", "origin", "HEAD:main")
    sh(repo, "git", "remote", "set-head", "origin", "main")

    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    gh_state = tmp_path / "gh.json"
    gh_state.write_text(json.dumps({"login": "operator", "issues": {}, "prs": {}}))
    setenv("FAKE_CLAUDE_DIR", str(claude_dir))
    setenv("FAKE_GH_STATE", str(gh_state))
    setenv("CLAUDE_CODE_OAUTH_TOKEN", TOKEN)
    setenv("GIT_AUTHOR_NAME", "Factory Test")
    setenv("GIT_AUTHOR_EMAIL", "factory@example.com")
    setenv("GIT_COMMITTER_NAME", "Factory Test")
    setenv("GIT_COMMITTER_EMAIL", "factory@example.com")
    return Sandbox(repo.resolve(), origin, claude_dir, gh_state)


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch) -> Iterator[Sandbox]:
    box = build_sandbox(tmp_path, monkeypatch.setenv)
    yield box
    kill_left(box.claude_dir)


def kill_left(claude_dir: Path) -> None:
    """Kill what the fake claude's `_leave` started and the factory didn't end (each writes left-<name>.pid)."""
    for pid_file in claude_dir.glob("left-*.pid"):
        with suppress(ValueError, OSError):
            pid = int(pid_file.read_text())
            if str(pid_file) in reap.command(pid):  # still that process, not a reused pid
                os.kill(pid, signal.SIGKILL)


async def settle(factory: Factory, timeout: float = 60) -> None:
    """Wait until no job task or queue refill is running."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while factory.tasks or factory._background:
        if loop.time() > deadline:
            raise TimeoutError(f"still running: {list(factory.tasks)}")
        await asyncio.sleep(0.05)
