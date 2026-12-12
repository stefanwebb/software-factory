"""A sandbox repo with a local bare `origin`, and fake `claude`, `gh` and `srt` CLIs."""

from __future__ import annotations

import asyncio
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from software_factory import config as config_mod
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

[sandbox]
enabled = true
token_file = "{token_file}"
env = ["FAKE_CLAUDE_DIR"]
"""

TOKEN = "sk-ant-oat01-test-token-0123456789"

CHECKS = """#!/usr/bin/env bash
set -euo pipefail
test -f feature.txt
! grep -q bad feature.txt
"""


def sh(cwd: Path, *cmd: str) -> str:
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout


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

    def add_issue(self, number: int, title: str, labels=("factory",), author="alice", body="Please add it.") -> None:
        state = self.gh()
        state["issues"][str(number)] = {
            "number": number, "title": title, "body": body, "author": {"login": author},
            "labels": list(labels), "state": "OPEN", "url": f"https://github.com/acme/demo/issues/{number}",
            "comments": [],
        }
        self.gh_state.write_text(json.dumps(state))

    def set_offline(self, flag: bool) -> None:
        state = self.gh()
        state["offline"] = flag
        self.gh_state.write_text(json.dumps(state))

    def comment_as(self, number: int, login: str, body: str) -> None:
        state = self.gh()
        state["clock"] = state.get("clock", 0) + 1
        state["issues"][str(number)]["comments"].append(
            {"author": {"login": login}, "body": body, "createdAt": f"2026-01-01T00:00:{state['clock']:02d}Z"})
        self.gh_state.write_text(json.dumps(state))

    def advance_base(self, path: str, text: str) -> str:
        """Commit `path` with `text` on main in the repo and push it to origin; returns the commit."""
        (self.repo / path).write_text(text)
        sh(self.repo, "git", "add", path)
        sh(self.repo, "git", "commit", "-q", "-m", f"base changes {path}")
        sh(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        return sh(self.repo, "git", "rev-parse", "HEAD").strip()

    def factory(self, **overrides) -> Factory:
        cfg = config_mod.load(self.repo)
        for k, v in overrides.items():
            cfg.data[k] = v
        f = Factory(cfg, GitHub(self.repo, str(FAKE_BIN / "gh")))
        f.claude_bin = str(FAKE_BIN / "claude")
        f.sandbox.binary = str(FAKE_BIN / "srt")
        f.startup()
        return f


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch) -> Sandbox:
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    sh(tmp_path, "git", "clone", "-q", str(origin), str(repo))
    for k, v in (("user.email", "factory@example.com"), ("user.name", "Factory Test"), ("commit.gpgsign", "false")):
        sh(repo, "git", "config", k, v)
    (repo / "factory").mkdir()
    (repo / "factory" / "config.toml").write_text(CONFIG.format(auto_merge="false",
                                                                token_file=tmp_path / "no-token-file"))
    (repo / "factory" / "checks.sh").write_text(CHECKS)
    (repo / ".gitignore").write_text("/factory/jobs/\n/factory/replays/\n/.worktrees/\n")
    (repo / "README.md").write_text("demo\n")
    sh(repo, "git", "add", ".")
    sh(repo, "git", "commit", "-q", "-m", "init")
    sh(repo, "git", "push", "-q", "origin", "HEAD:main")
    sh(repo, "git", "remote", "set-head", "origin", "main")

    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    gh_state = tmp_path / "gh.json"
    gh_state.write_text(json.dumps({"login": "operator", "issues": {}, "prs": {}}))
    monkeypatch.setenv("FAKE_CLAUDE_DIR", str(claude_dir))
    monkeypatch.setenv("FAKE_GH_STATE", str(gh_state))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", TOKEN)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Factory Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "factory@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Factory Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "factory@example.com")
    return Sandbox(repo.resolve(), origin, claude_dir, gh_state)


async def settle(factory: Factory, timeout: float = 60) -> None:
    """Wait until no job task or queue refill is running."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while factory.tasks or factory._background:
        if loop.time() > deadline:
            raise TimeoutError(f"still running: {list(factory.tasks)}")
        await asyncio.sleep(0.05)
