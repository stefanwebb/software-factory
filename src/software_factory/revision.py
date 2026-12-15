"""Which commit of the factory is running, worked out once per process (no PyObjC: the server and the icon use it).

A git install (`uv tool install … @ git+https://…`) records its commit in the distribution's direct_url.json. A
checkout of this repository (`uv sync`, editable) has none there, so its work tree's HEAD is the answer. Anything
else, such as a wheel or a copy, is unknown. The answer is taken at start, so a checkout that moves on while the
process runs still reports the commit it started from.
"""

from __future__ import annotations

import asyncio
import functools
import importlib.metadata
import json
import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import machine

GIT_TIMEOUT = 5.0
HASH = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
SEGMENT = re.compile(r"[A-Za-z0-9_.-]+")
SCP = re.compile(r"git@github\.com:(\S*)")  # only ever with fullmatch, so a trailing newline can't slip through


@dataclass(frozen=True)
class Revision:
    commit: str | None = None  # the full lowercase hex hash
    checkout: Path | None = None  # the work tree's root, when running from a checkout of this repository
    github: str | None = None  # "owner/name", for a git install from github.com


def valid(value: object) -> str | None:
    """`value` when it is a full commit hash (SHA-1 or SHA-256, lowercase hex), else None."""
    return value if isinstance(value, str) and HASH.fullmatch(value) else None


def _github_repo(url: object) -> str | None:
    """"owner/name" for an https or ssh URL, or the scp-like git@github.com:owner/name(.git) form, of a repository
    on github.com, else None."""
    if not isinstance(url, str):
        return None
    if scp := SCP.fullmatch(url):
        segments = scp.group(1).removesuffix("/").removesuffix(".git").split("/")
        if len(segments) != 2 or not all(SEGMENT.fullmatch(s) for s in segments):
            return None
        return "/".join(segments)
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in ("https", "ssh") or host != "github.com":
        return None
    path = parts.path.strip("/").removesuffix(".git").strip("/")
    segments = path.split("/")
    if len(segments) != 2 or not all(SEGMENT.fullmatch(s) for s in segments):
        return None
    return "/".join(segments)


def _git(cwd: Path, *args: str) -> str | None:
    """A read-only git command's output, stripped; None when it fails."""
    try:
        result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=GIT_TIMEOUT,
                                stdin=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _from_direct_url(direct_url: str | None) -> Revision | None:
    if direct_url is None:
        return None
    try:
        data = json.loads(direct_url)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("vcs_info"), dict):
        return None
    commit = valid(data["vcs_info"].get("commit_id"))
    return Revision(commit, None, _github_repo(data.get("url"))) if commit else None


def _from_checkout(package_dir: Path) -> Revision | None:
    """HEAD of the checkout of this repository that `package_dir` is the package of; None when it isn't one."""
    root = _git(package_dir, "rev-parse", "--show-toplevel")
    if not root:
        return None
    try:
        top = Path(root).resolve()
        if package_dir.resolve() != (top / "src" / "software_factory").resolve():
            return None
        project = tomllib.loads((top / "pyproject.toml").read_text(encoding="utf-8")).get("project")
    except (OSError, ValueError):
        return None
    if not isinstance(project, dict) or project.get("name") != "software-factory":
        return None
    commit = valid(_git(top, "rev-parse", "HEAD"))
    return Revision(commit, top, None) if commit else None


def detect(direct_url: str | None, package_dir: Path) -> Revision:
    """The running commit: from direct_url.json's vcs_info, else a checkout's HEAD, else unknown. Never raises."""
    try:
        return _from_direct_url(direct_url) or _from_checkout(package_dir) or Revision()
    except Exception:
        return Revision()


def _direct_url() -> str | None:
    try:
        return importlib.metadata.distribution("software-factory").read_text("direct_url.json")
    except (importlib.metadata.PackageNotFoundError, OSError, ValueError):
        return None


def _package_dir() -> Path:
    return Path(__file__).parent


@functools.cache
def running() -> Revision:
    """This process's commit, worked out at the first call and kept for the life of the process."""
    return detect(_direct_url(), _package_dir())


def commit_time(rev: Revision) -> int | None:
    """When `rev`'s commit was committed, as a Unix timestamp; None when that can't be found. Blocks; never raises."""
    if rev.commit is None:
        return None
    try:
        if rev.checkout is not None:
            out = _git(rev.checkout, "show", "-s", "--format=%ct", rev.commit)
            return int(out) if out else None
        if rev.github is not None:
            from .github import GitHub
            home = machine.home()
            home.mkdir(parents=True, exist_ok=True)
            return asyncio.run(GitHub(home).commit_time(rev.github, rev.commit))
    except Exception:
        return None
    return None
