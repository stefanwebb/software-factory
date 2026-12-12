"""What belongs to the machine rather than to one repository.

There is one factory server per machine. It serves every repository on a list
kept in the machine's factory folder, ~/.software-factory/ (or $FACTORY_HOME):

    repos.json    the list: [{"name": ..., "path": ...}]; `factory add` and `factory remove` edit it
    config.toml   optional and written by hand: [server] host and port, [notify] native
    oauth-token   the agents' Claude login token (see sandbox.py)

Each repository keeps its own factory/config.toml and its jobs; nothing about
a repository is stored here except where it is.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import ConfigError, Paths, find_repo

DEFAULTS: dict[str, dict[str, Any]] = {
    "server": {"host": "127.0.0.1", "port": 8765},
    # Tell the desktop when a job needs a person and no page is open to say so (macOS; see notify.py).
    "notify": {"native": True},
}


def home() -> Path:
    return Path(os.environ.get("FACTORY_HOME") or "~/.software-factory").expanduser()


def settings() -> dict[str, dict[str, Any]]:
    """The machine's settings: DEFAULTS, overridden table by table from config.toml if it exists."""
    path = home() / "config.toml"
    try:
        user = tomllib.loads(path.read_text()) if path.exists() else {}
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e
    return {table: values | user.get(table, {}) for table, values in DEFAULTS.items()}


@dataclass(frozen=True)
class Repo:
    name: str
    path: Path


def _file() -> Path:
    return home() / "repos.json"


def repos() -> list[Repo]:
    """The repositories the server serves, in the order they were added."""
    path = _file()
    if not path.exists():
        return []
    try:
        return [Repo(r["name"], Path(r["path"])) for r in json.loads(path.read_text())["repos"]]
    except (ValueError, KeyError, TypeError) as e:
        raise ConfigError(f"{path} is damaged ({e}); fix or delete it, then `factory add` each repository") from e


def _write(listed: list[Repo]) -> None:
    folder = home()
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)  # it also holds the agents' login token
    tmp = _file().with_suffix(".tmp")
    tmp.write_text(json.dumps({"repos": [{"name": r.name, "path": str(r.path)} for r in listed]}, indent=2) + "\n")
    tmp.replace(_file())


def slug(text: str) -> str:
    """A repository's name in addresses: lower case, and only what is safe in a URL path."""
    return re.sub(r"[^a-z0-9._-]+", "-", text.lower()).strip("-.") or "repo"


def add(path: Path | None = None) -> tuple[Repo, bool]:
    """Put the repository containing `path` on the list. Returns it and whether it was new."""
    root = find_repo(path)
    if not Paths(root).config.exists():
        raise ConfigError(f"no {Paths(root).config}; run `factory init` in the repository first")
    listed = repos()
    for repo in listed:
        if repo.path == root:
            return repo, False
    taken = {r.name for r in listed}
    base = name = slug(root.name)
    n = 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    repo = Repo(name, root)
    _write([*listed, repo])
    return repo, True


def remove(key: str) -> Repo:
    """Take a repository off the list, by its name or its path. Nothing in the repository is touched."""
    listed = repos()
    as_path = Path(key).expanduser().resolve()
    for repo in listed:
        if repo.name == key or repo.path == as_path:
            _write([r for r in listed if r != repo])
            return repo
    raise ConfigError(f"no repository named {key!r} on the list; see `factory repos`")
