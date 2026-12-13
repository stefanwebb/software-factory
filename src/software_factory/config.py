"""Configuration and paths.

The package's templates/config.toml is the source of the defaults; a project's
factory/config.toml overrides any of its keys.
"""

from __future__ import annotations

import subprocess
import tomllib
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

FIXED_ROLES = ("intake", "spec-writer", "builder", "approver", "merger")
MIN_WATCH_INTERVAL = 30


class ConfigError(Exception):
    pass


def check_watch_interval(value: object) -> int:
    """A watch interval is 0 (off) or a whole number of seconds, at least MIN_WATCH_INTERVAL."""
    if isinstance(value, bool) or not isinstance(value, int) or (value != 0 and value < MIN_WATCH_INTERVAL):
        raise ConfigError(f"[watch] interval must be 0 (off) or at least {MIN_WATCH_INTERVAL} seconds, got {value}")
    return value


def _check_patterns(name: str, value: object) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(p, str) for p in value):
        raise ConfigError(f"{name} must be a list of strings, got {value!r}")
    return value


def check_escalate_paths(value: object) -> list[str]:
    """escalate_paths is a list of fnmatch patterns (strings); [] turns it off."""
    return _check_patterns("escalate_paths", value)


def check_forbidden_paths(value: object) -> list[str]:
    """forbidden_paths is a list of fnmatch patterns (strings); [] turns it off."""
    return _check_patterns("forbidden_paths", value)


def check_claude_extra_args(value: object) -> list[str]:
    """[claude] extra_args is a list of strings that may not set --setting-sources (the factory always does)."""
    if not isinstance(value, list) or not all(isinstance(a, str) for a in value):
        raise ConfigError(f"[claude] extra_args must be a list of strings, got {value!r}")
    for arg in value:
        if arg == "--setting-sources" or arg.startswith("--setting-sources="):
            raise ConfigError(f"[claude] extra_args may not contain {arg!r}: the factory always passes "
                              "--setting-sources user")
    return value


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def default_config() -> dict[str, Any]:
    text = resources.files("software_factory").joinpath("templates/config.toml").read_text()
    return tomllib.loads(text)


@dataclass(frozen=True)
class Paths:
    repo: Path

    @property
    def factory(self) -> Path:
        return self.repo / "factory"

    @property
    def config(self) -> Path:
        return self.factory / "config.toml"

    @property
    def workflows(self) -> Path:
        return self.repo / ".github" / "workflows"

    @property
    def agents(self) -> Path:
        return self.factory / "agents"

    @property
    def jobs(self) -> Path:
        return self.factory / "jobs"

    @property
    def replays(self) -> Path:
        return self.factory / "replays"

    @property
    def queue_order(self) -> Path:
        return self.factory / "queue-order.json"

    @property
    def auto_refresh(self) -> Path:
        return self.factory / "auto-refresh.json"

    @property
    def worktrees(self) -> Path:
        return self.repo / ".worktrees"

    def job_dir(self, job_id: str) -> Path:
        return self.jobs / job_id

    def worktree(self, job_id: str) -> Path:
        return self.worktrees / job_id


@dataclass(frozen=True)
class Config:
    data: dict[str, Any]
    paths: Paths

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    @property
    def concurrency(self) -> int:
        return int(self.data["concurrency"])

    @property
    def max_rounds(self) -> int:
        return int(self.data["max_rounds"])

    @property
    def watch_interval(self) -> int:
        return check_watch_interval(self.data.get("watch", {}).get("interval", 0))

    @property
    def escalate_paths(self) -> list[str]:
        return check_escalate_paths(self.data.get("escalate_paths", []))

    @property
    def forbidden_paths(self) -> list[str]:
        return check_forbidden_paths(self.data.get("forbidden_paths", []))

    @property
    def claude_extra_args(self) -> list[str]:
        return check_claude_extra_args(self.data.get("claude", {}).get("extra_args", []))

    @property
    def ci(self) -> dict[str, Any]:
        """[ci]: whether the PR's checks must pass before a merge, and how long to wait for them."""
        ci = self.data.get("ci", {})
        out = {"required": ci.get("required", True)}
        if not isinstance(out["required"], bool):
            raise ConfigError(f"[ci] required must be true or false, got {out['required']!r}")
        for key, default in (("poll", 15), ("timeout", 1800), ("none_after", 120), ("settle", 30)):
            value = ci.get(key, default)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ConfigError(f"[ci] {key} must be a number of seconds, got {value!r}")
            out[key] = value
        out["wait_for"] = ci.get("wait_for", [])
        if not isinstance(out["wait_for"], list) or not all(isinstance(n, str) and n for n in out["wait_for"]):
            raise ConfigError(f"[ci] wait_for must be a list of check names, got {out['wait_for']!r}")
        out["reruns"] = ci.get("reruns", 1)
        if isinstance(out["reruns"], bool) or not isinstance(out["reruns"], int) or out["reruns"] < 0:
            raise ConfigError(f"[ci] reruns must be a whole number, 0 or more, got {out['reruns']!r}")
        return out

    @property
    def merge_fix_attempts(self) -> int:
        value = self.data.get("merge", {}).get("fix_attempts", 2)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ConfigError(f"[merge] fix_attempts must be a whole number, 0 or more, got {value!r}")
        return value

    @property
    def base(self) -> str:
        return self.data["base_branch"]

    @property
    def sync_checkout(self) -> bool:
        """Whether the orchestrator fast-forwards the main checkout's base branch to origin's."""
        value = self.data.get("sync_checkout", True)
        if not isinstance(value, bool):
            raise ConfigError(f"sync_checkout must be true or false, got {value!r}")
        return value

    @property
    def labels(self) -> dict[str, str]:
        return self.data["labels"]

    def model(self, role: str) -> str:
        return self.data["models"][role]

    def budget(self, role: str) -> float | None:
        value = self.data.get("budget", {}).get(role)
        return float(value) if value is not None else None

    def reviewers_for(self, risk: str, surfaces: list[str]) -> dict[str, str]:
        routing = self.data["routing"]
        if risk not in routing:
            raise ConfigError(f"risk {risk!r} isn't in [routing] ({', '.join(routing)})")
        reviewers = dict(routing[risk])
        for surface in surfaces:
            extra = self.data["surface_reviewers"].get(surface)
            if extra is None:
                raise ConfigError(f"surface {surface!r} isn't in [surface_reviewers]")
            reviewers.update(extra)
        return reviewers

    def port(self, job_number: int, offset: int) -> int:
        ports = self.data["ports"]
        return int(ports["base"]) + int(ports["step"]) * job_number + offset


def find_repo(start: Path | None = None) -> Path:
    """The git top-level containing `start` (default: the working directory)."""
    start = (start or Path.cwd()).resolve()
    res = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=start,
                         capture_output=True, text=True)
    if res.returncode != 0:
        raise ConfigError(f"{start} isn't inside a git repository")
    return Path(res.stdout.strip()).resolve()


def load(repo: Path) -> Config:
    paths = Paths(repo.resolve())
    if not paths.config.exists():
        raise ConfigError(f"no {paths.config}; run `factory init` in the repository first")
    try:
        user = tomllib.loads(paths.config.read_text())
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{paths.config}: {e}") from e
    data = _merge(default_config(), user)
    missing = [r for r in FIXED_ROLES if r not in data["models"]]
    if missing:
        raise ConfigError(f"[models] is missing: {', '.join(missing)}")
    return Config(data, paths)
