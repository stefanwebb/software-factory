"""`factory menubar`: an icon in the macOS menu bar that shows how this machine's factory is doing.

The icon is a separate process and only a client of the server: it finds the server through server.lock,
checks it with /api/ping and follows /api/events (without `notify=1`, so it never counts as a page and never
stops the server's own desktop notifications). `factory serve` starts it, and to the user it is the factory: its
Quit Factory stops the server and then the icon, and `factory stop` ends it too. When the server stops or crashes
the icon says "off" and keeps looking for it. One icon runs per machine, held by an OS lock on menubar.lock.

This module turns the server's state into the icon and its menu, follows the event stream, runs the actions
and works out what About says; it never imports PyObjC, so it can be tested anywhere. menubar_app.py is the thin
AppKit layer, and only the detached child process imports it.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import __version__, machine, notify, revision, selfupdate, updates

PING_TIMEOUT = 3.0
STREAM_TIMEOUT = 15.0  # the server sends a keep-alive every 5 s, so this long a silence means it's gone
POST_TIMEOUT = 30.0
RETRY = 2.0  # seconds between looks for a server while there is none
READY_WAIT = 15.0  # how long `factory menubar` waits for its icon to be up
READY_POLL = 0.25
KILL_WAIT = 5.0
LOG_TAIL = 20
UNREACHABLE = "Couldn't reach the factory server"
INSTALL = "uv tool install --reinstall 'software-factory[menubar] @ git+https://github.com/stefanwebb/software-factory'"


# ---- what the server says, as an icon and a menu -------------------------------------

@dataclass(frozen=True)
class Status:
    """What the icon knows: the hub snapshot while connected (None when off), and how a start from the menu went."""
    snapshot: dict | None = None
    url: str | None = None
    port: int | None = None
    starting: bool = False
    start_error: str | None = None
    server_commit: str | None = None  # the commit the connected server reports in /api/ping
    update: updates.Check | None = None  # the last check for a newer commit that worked
    installable: bool = False  # this install can be updated from the menu
    updating: bool = False  # an update from the menu is running
    installed: str | None = None  # the commit an update from the menu installed


@dataclass(frozen=True)
class Icon:
    off: bool
    count: int  # jobs running
    dot: str | None  # "red", "amber" or None
    text: str  # what shows beside the mark, without the dot: "off", the count, or ""
    label: str  # the whole state in words, for VoiceOver


@dataclass(frozen=True)
class Item:
    title: str
    action: tuple | None = None
    enabled: bool = True
    checked: bool = False
    submenu: list[Item] | None = None


SEPARATOR = Item("-", enabled=False)


def title(text: object, limit: int = 90) -> str:
    """One line of data for a menu: control characters out, cut to `limit` with "…"."""
    return notify.plain(text, limit)


def _repos(snapshot: dict) -> list[dict]:
    return [r for r in snapshot.get("repos") or [] if isinstance(r, dict)]


def _loaded(snapshot: dict) -> list[tuple[str, dict]]:
    return [(r.get("name"), r["state"]) for r in _repos(snapshot) if isinstance(r.get("state"), dict)]


def _jobs(snapshot: dict) -> Iterator[tuple[str, dict]]:
    """Every loaded job, by repository in snapshot order, then by id."""
    for name, state in _loaded(snapshot):
        for job in sorted((j for j in state.get("jobs") or [] if isinstance(j, dict)), key=lambda j: str(j.get("id"))):
            yield name, job


def running_jobs(snapshot: dict) -> list[tuple[str, dict]]:
    """Jobs with a step in progress, as `factory stop` counts them."""
    return [(name, job) for name, job in _jobs(snapshot) if job.get("active") is True]


def needing(snapshot: dict) -> list[tuple[str, dict, str]]:
    """Jobs waiting on a person, with why."""
    return [(name, job, reason) for name, job in _jobs(snapshot) if (reason := notify.needs_you(job))]


def problems(snapshot: dict) -> list[str]:
    """What is broken, in words: a repository that couldn't load, or whose base branch's checks fail."""
    out = []
    for repo in _repos(snapshot):
        name = title(repo.get("name"), 60)
        state = repo.get("state")
        if repo.get("error") is not None:
            out.append(f"{name} couldn't be loaded")
        elif isinstance(state, dict) and (state.get("base_checks") or {}).get("verdict") == "FAIL":
            out.append(f"{name}'s base branch checks fail")
    return out


def queued_count(state: dict) -> int:
    """Issues waiting in the Queue column, by the page's rule (`grouped()`): no job yet, from either side."""
    taken = {j.get("issue") for j in state.get("jobs") or [] if j.get("stage") != "on-hold"}
    return sum(1 for i in state.get("issues") or [] if i.get("job") is None and i.get("number") not in taken)


def board_url(url: str, repo: str) -> str:
    return f"{url}#/r/{quote(repo, safe='')}"


def job_url(url: str, repo: str, job_id: str) -> str:
    return f"{board_url(url, repo)}/job/{quote(job_id, safe='')}"


def icon(status: Status) -> Icon:
    snapshot = status.snapshot
    if snapshot is None:
        return Icon(off=True, count=0, dot=None, text="off", label="Software factory: off")
    count, waiting, broken = len(running_jobs(snapshot)), len(needing(snapshot)), problems(snapshot)
    dot = "red" if broken else "amber" if waiting else None
    parts = [f"{count} running"] if count else []
    parts += [f"{waiting} needs you"] if waiting else []
    parts += [f"problem: {', '.join(broken)}"] if broken else []
    return Icon(off=False, count=count, dot=dot, text=str(count) if count else "",
                label=f"Software factory: {', '.join(parts) or 'idle'}")


def stop_prompt(running: int) -> str:
    """The Quit Factory confirmation's informative text."""
    if running:
        return f"{running} job(s) are running; stopping cancels their steps, and you can resume them later."
    return "No jobs are running."


@dataclass(frozen=True)
class Row:
    """One line of the About panel: `label: text`, or the label and `timestamp` in the Mac's date format."""
    label: str
    text: str
    timestamp: int | None = None


@dataclass(frozen=True)
class About:
    rows: tuple[Row, ...]
    name: str = "Software Factory"
    version: str = __version__
    link: str = "https://stefanwebb.me"


def _short(commit: str | None) -> str:
    return commit[:7] if commit else "unknown"


def about(own: str | None, server: str | None, date: int | None, looking: bool) -> About:
    """What the About panel says: the icon's commit (`own`) and its date, and the server's commit when it differs."""
    both = server is not None and server != own
    rows = [Row("Commit (menu bar icon)" if both else "Commit", _short(own))]
    if own is not None:
        rows.append(Row("Date", "", timestamp=date) if date is not None
                    else Row("Date", "looking it up…" if looking else "unavailable"))
    if both:
        rows.append(Row("Commit (server)", _short(server)))
    return About(rows=(*rows, Row("Author", "Stefan Webb")))


def _job_title(job: dict, tail: object) -> str:
    return title(f"#{job.get('issue')} {title(job.get('title'), 50)} · {tail}")


def _grouped(rows: list[tuple], several: bool, item: Callable[..., Item]) -> list[Item]:
    out: list[Item] = []
    last = None
    for row in rows:
        if several and row[0] != last:
            out.append(Item(title(row[0]), enabled=False))
            last = row[0]
        out.append(item(*row))
    return out


def update_item(status: Status) -> Item:
    """Updating… while an update runs; Update to <commit>… while the last check's update still applies and this
    install can be updated from the menu, else Check for updates…; both check again."""
    if status.updating:
        return Item("Updating…", enabled=False)
    check = status.update
    if status.installable and check is not None and updates.applies(check, status.snapshot is not None,
                                                                     status.server_commit, status.installed):
        return Item(f"Update to {check.latest[:7]}…", ("check_updates",))
    return Item("Check for updates…", ("check_updates",))


def menu(status: Status) -> list[Item]:
    snapshot = status.snapshot
    if snapshot is None:
        log = machine.log_path()
        items = [Item(title(f"Couldn't start: {status.start_error}"), enabled=False)] if status.start_error else []
        items.append(Item("Starting server…", enabled=False) if status.starting
                     else Item("Start server", ("start",), enabled=not status.updating))
        return items + [Item("Show log", ("open_file", str(log)), enabled=log.exists()),
                        update_item(status),
                        Item("About Software Factory", ("about",)),
                        Item("Quit Factory", ("quit", None), enabled=not status.updating)]

    url = status.url or f"http://localhost:{status.port}/"
    listed = [str(r.get("name")) for r in _repos(snapshot)]
    several = len(listed) > 1
    loaded = _loaded(snapshot)
    running = running_jobs(snapshot)

    def waiting(repo: str, job: dict, reason: str) -> Item:
        sub = [Item("Open job in browser", ("open", job_url(url, repo, job["id"])))]
        if job.get("pr_url"):
            sub.append(Item("Open PR on GitHub", ("open", job["pr_url"])))
        if job.get("stage") == "approved" and job.get("pr"):
            about = title(f"#{job.get('issue')} {job.get('title')} in {repo}", 200)
            sub.append(Item(f"Merge PR #{job['pr']}…", ("merge", repo, job["id"], job["pr"], about)))
        return Item(_job_title(job, reason), submenu=sub)

    def active(repo: str, job: dict) -> Item:
        return Item(_job_title(job, job.get("stage")), ("open", job_url(url, repo, job["id"])))

    needs = _grouped(needing(snapshot), several, waiting)
    runs = _grouped(running, several, active)
    queued = [Item(title(f"{name}: {n} queued issue(s)" if several else f"{n} queued issue(s)"),
                   ("open", board_url(url, name)))
              for name, state in loaded if (n := queued_count(state))]
    auto = [Item(title(f"Auto-refresh: {name}") if several else "Auto-refresh", ("auto", name, not on), checked=on)
            for name, state in loaded for on in [(state.get("auto") or {}).get("on") is True]]
    sections = [
        [Item("Needs you", enabled=False), *needs] if needs else [],
        [Item("Running", enabled=False), *runs] if runs else [],
        queued,
        auto,
        [Item("Open the board", ("open", board_url(url, listed[0]) if len(listed) == 1 else url)),
         update_item(status),
         Item("About Software Factory", ("about",))],
        [Item("Quit Factory", ("quit", len(running)), enabled=not status.updating)],
    ]
    out: list[Item] = []
    for section in sections:
        if section:
            out += ([SEPARATOR] if out else []) + section
    return out


# ---- following the server ----------------------------------------------------------

def parse_sse(lines: Iterable[str]) -> Iterator[dict]:
    """The JSON events in a server-sent event stream's lines. Comments (": ping") and bad data are skipped."""
    data: list[str] = []
    for line in lines:
        line = line.rstrip("\r\n")
        if not line:
            if data:
                with contextlib.suppress(ValueError):
                    event = json.loads("\n".join(data))
                    if isinstance(event, dict):
                        yield event
            data = []
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))


def apply(snapshot: dict, event: dict) -> dict:
    """The hub snapshot after one event (the shapes of Hub.snapshot() and Factory.snapshot())."""
    kind = event.get("type")
    if kind == "hub":
        return event["hub"] if isinstance(event.get("hub"), dict) else snapshot
    if kind not in ("state", "job", "base_checks", "issues", "auto"):
        return snapshot
    repos = snapshot.get("repos") or []
    at = next((i for i, r in enumerate(repos) if isinstance(r, dict) and r.get("name") == event.get("repo")), None)
    if at is None or not isinstance(repos[at].get("state"), dict):
        return snapshot
    state = repos[at]["state"]
    if kind == "state":
        if not isinstance(event.get("state"), dict):
            return snapshot
        state = event["state"]
    elif kind == "job":
        job = event.get("job")
        if not isinstance(job, dict):
            return snapshot
        jobs = list(state.get("jobs") or [])
        at_job = next((i for i, j in enumerate(jobs) if j.get("id") == job.get("id")), None)
        if at_job is None:
            jobs.append(job)
        else:
            jobs[at_job] = job
        state = state | {"jobs": jobs}
    else:
        state = state | {kind: event.get(kind)}
    return snapshot | {"repos": [*repos[:at], repos[at] | {"state": state}, *repos[at + 1:]]}


class Transport:
    """HTTP to the factory server on this machine. Always 127.0.0.1, as `cli._local` does."""

    def ping(self, port: int) -> dict | None:
        """The ping's answer when a factory server answers on `port`, else None."""
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=PING_TIMEOUT) as response:
                data = json.loads(response.read())
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("app") == "software-factory" else None

    def request(self, port: int, path: str, body: Any) -> urllib.request.Request:
        return urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), method="POST",
                                      headers={"Content-Type": "application/json"})

    def post(self, port: int, path: str, body: Any) -> tuple[int, dict | None]:
        """The response's status and JSON object (None when it isn't one). OSError when nothing answers."""
        try:
            with urllib.request.urlopen(self.request(port, path, body), timeout=POST_TIMEOUT) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        return status, data if isinstance(data, dict) else None

    def stream(self, port: int, path: str) -> Iterator[str]:
        """The stream's lines as they come; OSError when the server is gone or silent for STREAM_TIMEOUT."""
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=STREAM_TIMEOUT) as response:
            for raw in response:
                yield raw.decode("utf-8", "replace")


def _port(info: dict | None) -> int | None:
    port = (info or {}).get("port")
    return port if isinstance(port, int) and not isinstance(port, bool) else None


class Client:
    """Finds the server, follows its events and tells `on_change` each new Status (from its own thread).

    With `check` (updates.check), it also checks GitHub for a newer commit than `own` (the icon's) and the server's:
    when asked, and on each connect to a server. With `kind` "uv-tool" or "checkout" (selfupdate.detect), it can
    install that update and restart the server."""

    def __init__(self, on_change: Callable[[Status], None], transport: Transport | None = None,
                 read_server: Callable[[], dict | None] = machine.read_server, sleep: Callable[[float], None] = time.sleep,
                 own: str | None = None, check: Callable[[str | None, str | None, bool], updates.Check] | None = None,
                 kind: selfupdate.Kind = "other", checkout: Path | None = None, lock_fd: int | None = None):
        self.on_change = on_change
        self.transport = transport or Transport()
        self.read_server = read_server
        self.sleep = sleep
        self.own = own
        self.check = check
        self.kind = kind
        self.checkout = checkout
        self.lock_fd = lock_fd  # the icon's locked menubar.lock, handed on to a new icon after an update
        self.installable = kind in selfupdate.UPDATABLE
        self.status = Status(installable=self.installable)
        self._lock = threading.Lock()
        self._checking = False  # an automatic check is running
        self._again = False  # and another was asked for meanwhile
        self._updating = False  # an update from the menu is running

    def _set(self, **changes: Any) -> None:
        with self._lock:
            before, self.status = self.status, replace(self.status, **changes)
            status = self.status
        if status != before:
            self.on_change(status)

    def cycle(self) -> bool:
        """Find the server and follow its events until the stream ends. Whether it connected."""
        info = self.read_server()
        port = _port(info)
        answer = self.transport.ping(port) if port is not None else None
        if answer is None:
            self._set(snapshot=None, url=None, port=None, server_commit=None)
            return False
        url = info.get("url") if isinstance(info.get("url"), str) else f"http://localhost:{port}/"
        connected = False
        try:
            for event in parse_sse(self.transport.stream(port, "/api/events")):
                if event.get("type") == "hub" and isinstance(event.get("hub"), dict):
                    first, connected = not connected, True
                    self._set(snapshot=event["hub"], url=url, port=port, start_error=None,
                              server_commit=revision.valid(answer.get("commit")))
                    if first and self.check is not None:
                        self.request_check()
                elif connected:
                    self._set(snapshot=apply(self.status.snapshot, event))
        except OSError:
            pass
        self._set(snapshot=None, url=None, port=None, server_commit=None)
        return connected

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            if not self.cycle():
                self.sleep(RETRY)

    def check_now(self) -> updates.Check:
        """Check GitHub for a newer commit than the icon's and the connected server's. Blocks. A check that worked
        becomes the status's `update`; one that failed leaves the last one in place."""
        status = self.status
        result = self.check(self.own, status.server_commit, status.snapshot is not None)
        if result.error is None:
            self._set(update=result)
        return result

    def request_check(self) -> None:
        """Check on a thread of its own, one at a time: asked while one runs, exactly one more runs after it."""
        if self.check is None:
            return
        with self._lock:
            if self._checking:
                self._again = True
                return
            self._checking = True
        threading.Thread(target=self._checks, daemon=True, name="menubar-updates").start()

    def _checks(self) -> None:
        while True:
            result = self.check_now()
            if result.error is not None:
                print(f"menubar: couldn't check for updates: {result.error}", file=sys.stderr, flush=True)
            with self._lock:
                if not self._again:
                    self._checking = False
                    return
                self._again = False

    def answer(self, check: updates.Check) -> tuple[updates.Dialog, bool]:
        """What a check from the menu shows: the Update / Cancel confirmation (True) when its update applies and
        this install can be updated from the menu, else a dialog that only informs (False)."""
        status = self.status
        connected = status.snapshot is not None
        if self.installable and updates.applies(check, connected, status.server_commit, status.installed):
            info = self.read_server() or {}
            running = len(running_jobs(status.snapshot)) if connected else 0
            old = not isinstance(info.get("flags"), dict)
            return updates.confirmation(check, connected, running, old, info.get("host"), _port(info)), True
        return updates.dialog(check, connected, status.server_commit, status.installed), False

    def update(self, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> selfupdate.Outcome | None:
        """Install the last check's newest commit and, when a server was connected, restart it with the flags it was
        started with. Then, when it installed and the icon's lock descriptor is known, start a new icon on the new
        code and hand it the lock (`relaunched`: this icon should exit now). Blocks; one at a time (None when another
        is running)."""
        with self._lock:
            if self._updating:
                return None
            self._updating = True
        try:
            self._set(updating=True)
            status = self.status
            connected = status.snapshot is not None
            info = self.read_server() if connected else None  # before anything is stopped
            latest = status.update.latest if status.update is not None else None
            outcome = restart(selfupdate.install(self.kind, self.checkout, latest, run), connected, info, run)
            done = outcome.installed
            print(f"menubar: update: installed={done.ok} commit={done.commit} reason={done.reason!r} "
                  f"connected={outcome.connected} stop_error={outcome.stop_error!r} start_error={outcome.start_error!r}",
                  file=sys.stderr, flush=True)
            if outcome.installed.ok:
                self._set(installed=outcome.installed.commit)
            if outcome.installed.ok and self.lock_fd is not None:
                notice = selfupdate.outcome_dialog(replace(outcome, relaunched=True), self.own)
                error = relaunch(self.lock_fd, notice)
                outcome = replace(outcome, relaunched=error is None, relaunch_error=error)
                if error is None:
                    line = f"the icon restarted as pid {(machine.read_menubar() or {}).get('pid')}"
                else:
                    line = f"the icon didn't restart: {error}"
                print(f"menubar: update: {line}", file=sys.stderr, flush=True)
            return outcome
        finally:
            self._set(updating=False)
            with self._lock:
                self._updating = False

    def _post(self, path: str, body: Any) -> str | None:
        port = self.status.port
        if port is None:
            return UNREACHABLE
        try:
            status, data = self.transport.post(port, path, body)
        except OSError:
            return UNREACHABLE
        if 200 <= status < 300:
            return None
        error = (data or {}).get("error")
        return notify.plain(error, 500) if isinstance(error, str) and error.strip() else f"HTTP {status}"

    def merge(self, repo: str, job_id: str) -> str | None:
        return self._post(f"/api/repos/{quote(repo, safe='')}/jobs/{quote(job_id, safe='')}/merge", {})

    def set_auto(self, repo: str, on: bool) -> str | None:
        return self._post(f"/api/repos/{quote(repo, safe='')}/queue/auto", {"on": on})

    def start(self, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> None:
        self._set(starting=True)
        error = start_server(run)
        self._set(starting=False, start_error=error)


def _factory(*args: str) -> list[str]:
    return [sys.executable, "-m", "software_factory.cli", *args]


def _run(run: Callable[..., subprocess.CompletedProcess], argv: list[str]) -> subprocess.CompletedProcess:
    folder = machine.home()
    folder.mkdir(parents=True, exist_ok=True)
    # From the machine folder, so starting the server never puts a repository on the list.
    return run(argv, cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, text=True)


def start_server(run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                 flags: Iterable[str] = ()) -> str | None:
    """Run `factory serve --background --no-menubar` with `flags` (the server only: this icon is already up); None
    when it started, otherwise why not, in one line."""
    result = _run(run, _factory("serve", "--background", "--no-menubar", *flags))
    if result.returncode == 0:
        return None
    for line in (result.stderr or "").splitlines():
        if line.startswith("factory: "):
            return notify.plain(re.sub(r"; the end of .*:\s*$", "", line.removeprefix("factory: ")), 120)
    return f"exited with status {result.returncode}"


def stop_server(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str | None:
    """Run `factory stop --yes --keep-menubar` (so it doesn't end this icon); None when it stopped, otherwise its last
    word on why not."""
    result = _run(run, _factory("stop", "--yes", "--keep-menubar"))
    if result.returncode == 0:
        return None
    lines = [line for line in (result.stderr or "").splitlines() if line.strip()]
    return notify.plain(lines[-1], 500) if lines else f"exited with status {result.returncode}"


def quit_factory(connected: bool, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str | None:
    """Quit Factory's stop: the server's, when one is connected; None when there is nothing left to stop."""
    return stop_server(run) if connected else None


def restart(installed: selfupdate.Installed, connected: bool, info: dict | None,
            run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> selfupdate.Outcome:
    """After an install: when it worked and a server was `connected`, stop it and start it again in the background
    with the flags in its server.lock (`info`, read before the stop). A server that didn't stop is left running."""
    if not installed.ok or not connected:
        return selfupdate.Outcome(installed, connected)
    if (error := stop_server(run)) is not None:
        return selfupdate.Outcome(installed, connected, stop_error=error)
    return selfupdate.Outcome(installed, connected, start_error=start_server(run, selfupdate.restart_flags(info)))


# ---- the command ---------------------------------------------------------------------

def has_pyobjc() -> bool:
    return importlib.util.find_spec("AppKit") is not None


def unavailable() -> str | None:
    """Why no icon can run here, as the line `factory serve` prints; None when one can (or $FACTORY_MENUBAR is set)."""
    if os.environ.get("FACTORY_MENUBAR"):
        return None
    if sys.platform != "darwin":
        return "No menu bar icon: it's for macOS only."
    if not has_pyobjc():
        return (f"No menu bar icon: it needs the menubar extra; install it with: {INSTALL} "
                "(in a checkout: uv sync --extra menubar)")
    return None


def command() -> int:
    if sys.platform != "darwin" and not os.environ.get("FACTORY_MENUBAR"):
        print("factory: factory menubar is for macOS only", file=sys.stderr)
        return 1
    if unavailable() is not None:
        print(f"factory: factory menubar needs the menubar extra. Install it with:\n  {INSTALL}\n"
              "(in a checkout: uv sync --extra menubar)", file=sys.stderr)
        return 1
    return launch()


def launch() -> int:
    """Start the detached icon and wait for it to be up, unless one is running already. 1 when it didn't start."""
    fd = machine.lock_menubar()
    if fd is None:
        print("The factory's menu bar icon is already running.")
        return 0
    try:
        proc = _spawn(fd)
    finally:
        os.close(fd)  # once the child runs, only it holds the lock
    return _await(proc)


def _child_argv(fd: int, *extra: str) -> list[str]:
    if fake := os.environ.get("FACTORY_MENUBAR"):  # tests: a stand-in icon, as FACTORY_UV is for uv
        return [fake, "--lock-fd", str(fd), *extra]
    return [sys.executable, "-m", "software_factory.menubar", "--lock-fd", str(fd), *extra]


def _spawn(fd: int, *extra: str) -> subprocess.Popen:
    """Start the icon in its own session, writing to a new menubar.log, and hand it the locked descriptor."""
    log = os.open(machine.menubar_log_path(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_APPEND, 0o600)
    try:
        return subprocess.Popen(_child_argv(fd, *extra), stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True, pass_fds=(fd,),
                                start_new_session=True, cwd=machine.home(),
                                env={**os.environ, "PYTHONUNBUFFERED": "1"})
    finally:
        os.close(log)


def _wait_up(proc: subprocess.Popen) -> str | None:
    """Wait for a started icon to write its pid to menubar.lock: None once it has, otherwise (having ended it) why
    it didn't."""
    deadline = time.monotonic() + READY_WAIT
    while True:
        if (machine.read_menubar() or {}).get("pid") == proc.pid:
            return None
        if (code := proc.poll()) is not None:
            reason = f"it exited with status {code}"
            break
        if time.monotonic() >= deadline:
            reason = f"it wasn't up within {READY_WAIT:g} seconds"
            break
        time.sleep(READY_POLL)
    _end(proc)
    return reason


def _await(proc: subprocess.Popen) -> int:
    log = machine.menubar_log_path()
    reason = _wait_up(proc)
    if reason is None:
        print("The factory's menu bar icon is running. Quit Factory in its menu stops it and the server.")
        return 0
    print(f"factory: the menu bar icon didn't start ({reason}); the end of {log}:", file=sys.stderr)
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()[-LOG_TAIL:]
    except OSError:
        lines = []
    for line in lines:
        print(f"  {line}", file=sys.stderr)
    return 1


def _end(proc: subprocess.Popen) -> None:
    """End an icon that didn't start, and its own process group (as cli._end_child does for a server)."""
    if proc.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(KILL_WAIT)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def relaunch(fd: int, notice: updates.Dialog) -> str | None:
    """After an update, start a new icon on the installed code with this icon's locked menubar.lock (`fd`), so the
    lock is never free, and wait until it is up; it shows `notice` once it is. None when it is up and this icon
    should exit; otherwise (having ended the new icon and named this one in menubar.lock again) why not."""
    try:
        proc = _spawn(fd, "--notice-title", notice.title, "--notice-text", notice.text)
    except OSError as e:
        return f"it couldn't be started: {e.strerror or e}"
    reason = _wait_up(proc)
    if reason is not None:
        machine.write_menubar(fd, {"pid": os.getpid()})
    return reason


def main(argv: list[str] | None = None) -> int:
    """The detached child `factory menubar` starts: it holds the lock on `--lock-fd` for as long as it runs. After an
    update the icon before it passes the dialog to show once it is up (`--notice-title`, `--notice-text`)."""
    parser = argparse.ArgumentParser(prog="software_factory.menubar")
    parser.add_argument("--lock-fd", type=int, required=True)
    parser.add_argument("--notice-title")
    parser.add_argument("--notice-text")
    args = parser.parse_args(argv)
    if (args.notice_title is None) != (args.notice_text is None):
        parser.error("--notice-title and --notice-text go together")
    os.set_inheritable(args.lock_fd, False)  # Start and Stop's processes never keep it
    from . import menubar_app
    notice = updates.Dialog(args.notice_title, args.notice_text) if args.notice_title is not None else None
    menubar_app.run(args.lock_fd, notice=notice)
    return 0


if __name__ == "__main__":
    sys.exit(main())
