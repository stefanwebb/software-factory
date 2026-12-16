"""What belongs to the machine rather than to one repository.

There is one factory server per machine, enforced by an OS lock on server.lock. It serves every
repository on a list kept in the machine's factory folder, ~/.software-factory/ (or $FACTORY_HOME):

    repos.json    the list: [{"name": ..., "path": ...}]; `factory add` and `factory remove` edit it
    config.toml   optional: [server] host and port, [notify] native; written by hand or from the page's
                  Settings view, which rewrites the whole file and so drops its comments (save_settings);
                  [server] tailnet_users is edited by hand only (tailnet_users)
    oauth-token   the agents' Claude login token (see sandbox.py)
    server.lock   held with an OS lock by the running `factory serve` (lock_server), and says where it is:
                  {"pid", "host", "port", "url"}. Never deleted, so after a crash what it says is stale:
                  a reader must confirm with /api/ping; `factory stop` only signals the pid while the lock is held
    server.log    the output of a server started with `factory serve --background`; each background start
                  begins a new one (rotate_log)
    server.log.1  the previous background start's log
    menubar.lock  held with an OS lock by the running menu bar icon that `factory serve` starts (lock_menubar),
                  which writes its {"pid"} there once its icon is in the menu bar
    menubar.log   the menu bar icon's output, begun anew on each start
    local-token   proof that a request to the server comes from a program run by this computer's user: `factory
                  queue-pr` sends it, and the server compares it (local_token). Sandboxed agents can't read it.

Each repository keeps its own factory/config.toml and its jobs; nothing about
a repository is stored here except where it is.
"""

from __future__ import annotations

import datetime
import fcntl
import json
import math
import os
import re
import secrets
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


SETTINGS = {"host": "server", "port": "server", "native": "notify"}  # what the page can change, and its table

TAILNET_USERS_ERROR = ('config.toml: [server] tailnet_users must be a list of Tailscale login names, '
                       'e.g. ["alice@example.com"]')


def tailnet_users() -> tuple[str, ...]:
    """The Tailscale logins `[server] tailnet_users` lets use the page under `factory serve --tailnet`,
    trimmed and case-folded; () when it isn't set, meaning no restriction. Edited by hand only."""
    path = home() / "config.toml"
    try:
        user = tomllib.loads(path.read_text()) if path.exists() else {}
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e
    server = user.get("server", {})
    value = server.get("tailnet_users", []) if isinstance(server, dict) else []
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ConfigError(TAILNET_USERS_ERROR)
    return tuple(v.strip().casefold() for v in value)


def save_settings(changes: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Write already-checked settings (keys of SETTINGS) into config.toml, keeping everything else in it.

    The file is parsed and written out again, so its comments and formatting are lost; a file that
    isn't valid TOML is never overwritten.
    """
    path = home() / "config.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e
    for key, value in changes.items():
        table = data.setdefault(SETTINGS[key], {})
        if not isinstance(table, dict):
            raise ConfigError(f"{path}: {SETTINGS[key]} isn't a table")
        table[key] = value
    _save_text("config.toml", _toml(data))
    return settings()


_BARE = re.compile(r"[A-Za-z0-9_-]+")
_ESCAPES = {"\\": "\\\\", '"': '\\"', "\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r"}


def _string(text: str) -> str:
    return '"' + "".join(_ESCAPES.get(c) or (f"\\u{ord(c):04x}" if ord(c) < 0x20 or ord(c) == 0x7F else c)
                         for c in text) + '"'


def _key(key: str) -> str:
    return key if _BARE.fullmatch(key) else _string(key)


def _value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "nan"
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
        return repr(value)
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_key(k)} = {_value(v)}" for k, v in value.items()) + "}"
    raise TypeError(f"can't write {type(value).__name__} as TOML")


def _tables(value: Any) -> bool:
    """Whether a value is an array of tables, written as [[header]] sections."""
    return isinstance(value, list) and bool(value) and all(isinstance(v, dict) for v in value)


def _toml(data: dict, path: tuple[str, ...] = ()) -> str:
    """`data` as TOML that tomllib reads back equal. Comments, key quoting and string styles aren't kept."""
    out = "".join(f"{_key(k)} = {_value(v)}\n" for k, v in data.items() if not isinstance(v, dict) and not _tables(v))
    for k, v in data.items():
        header = ".".join(_key(p) for p in (*path, k))
        if isinstance(v, dict):
            out += f"\n[{header}]\n" + _toml(v, (*path, k))
        elif _tables(v):
            for item in v:
                out += f"\n[[{header}]]\n" + _toml(item, (*path, k))
    return out if path else out.lstrip("\n")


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


def _save_text(name: str, text: str) -> None:
    """Replace a file in the machine folder in one step, so a reader never sees half of it."""
    folder = home()
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)  # it also holds the agents' login token
    tmp = folder / f".{name}.tmp"
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(folder / name)


LOCK = "server.lock"
MENUBAR_LOCK = "menubar.lock"


def lock_path() -> Path:
    return home() / LOCK


def _lock(name: str) -> int | None:
    """Take an OS lock on a file in the machine folder: its descriptor, or None when another process holds it."""
    folder = home()
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    fd = os.open(folder / name, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    os.set_inheritable(fd, False)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def _write_lock(fd: int, info: dict) -> None:
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, (json.dumps(info) + "\n").encode())
    os.fsync(fd)


def _read_lock(name: str) -> dict | None:
    try:
        data = json.loads((home() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def lock_server() -> int | None:
    """Take the machine's server lock: its file descriptor, or None when another process holds it.

    The descriptor is close-on-exec and not inheritable, so no child process (an agent, tailscale) keeps
    the lock after the server ends. Closing it (unlock_server), or the process ending, releases it."""
    return _lock(LOCK)


def write_server(fd: int, info: dict) -> None:
    """Write where the server holding the lock is into the lock file."""
    _write_lock(fd, info)


def read_server() -> dict | None:
    """What the lock file says about its server; None when it's missing, empty or not valid. May be stale."""
    return _read_lock(LOCK)


def lock_menubar() -> int | None:
    """Take the machine's menu bar icon lock, as lock_server does; None when another icon holds it."""
    return _lock(MENUBAR_LOCK)


def write_menubar(fd: int, info: dict) -> None:
    _write_lock(fd, info)


def read_menubar() -> dict | None:
    """What menubar.lock says ({"pid"} once an icon is up); None when it's missing or not valid. May be stale."""
    return _read_lock(MENUBAR_LOCK)


def menubar_log_path() -> Path:
    return home() / "menubar.log"


def unlock_server(fd: int) -> None:
    os.close(fd)


LOG = "server.log"


def log_path() -> Path:
    return home() / LOG


def rotate_log() -> Path:
    """Move the last background server's log to server.log.1 (replacing an older one); the log's path.
    Only the holder of the server lock calls this, so a running server's log is never moved."""
    folder = home()
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    path = log_path()
    if path.exists():
        os.replace(path, folder / f"{LOG}.1")
    return path


LOCAL_TOKEN_HEADER = "X-Factory-Local-Token"  # how `factory queue-pr` sends local_token() to the server


def local_token() -> str:
    """The machine's local token, made on first use: a random secret in a file only this user can read. Whoever
    can read it can run programs as this user here, so it is how a request proves it comes from this computer
    even while the page is shared on the tailnet, when the server can't tell by the request's address."""
    path = home() / "local-token"
    try:
        token = path.read_text().strip()
    except FileNotFoundError:
        token = ""
    if token:
        return token
    folder = home()
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    token = secrets.token_urlsafe(32)
    tmp = folder / f".local-token.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    try:
        os.link(tmp, path)  # never replaces a token another process wrote first
    except FileExistsError:
        token = path.read_text().strip()
    finally:
        tmp.unlink(missing_ok=True)
    return token


def _write(listed: list[Repo]) -> None:
    _save_text("repos.json", json.dumps({"repos": [{"name": r.name, "path": str(r.path)} for r in listed]}, indent=2) + "\n")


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
