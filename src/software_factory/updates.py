"""Whether GitHub has a newer commit of the factory than the processes that run it (no PyObjC: the menu bar icon
uses it, and its tests run anywhere).

The newest commit is the head of `main` of the factory's repository. It is compared with the commits the icon and
the connected server started from (`revision.running()`, and the server's /api/ping), never with the files on disk:
a checkout that has moved on still runs its old code until it restarts. A commit GitHub doesn't have, or one ahead
of `main` or diverged from it, is local work, not something to update.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from . import machine, notify, revision
from .proc import CommandError

REPO = "stefanwebb/software-factory"
BRANCH = "main"
MANUAL = ("This install can't be updated from the menu. Update it the way it was made, then Quit Factory from the menu "
          "and run `factory serve` again.")


@dataclass(frozen=True)
class Check:
    """What one look at GitHub found: the newest commit, or why the look failed; and which commits were behind it."""
    latest: str | None
    error: str | None
    own: str | None  # the icon's commit
    own_behind: bool
    connected: bool  # whether the icon was connected to a server
    server: str | None  # that server's commit
    server_behind: bool


@dataclass(frozen=True)
class Dialog:
    title: str
    text: str


def _short(commit: str | None) -> str:
    return commit[:7] if commit else "unknown"


def _reason(e: Exception) -> str:
    """Why a check failed, in one line."""
    if isinstance(e, CommandError):
        lines = [line for line in e.output.splitlines() if line.strip()]
        text = lines[-1] if lines else f"gh exited with status {e.code}"
    elif isinstance(e, OSError):
        text = "gh isn't installed"
    else:
        text = str(e) or type(e).__name__
    return notify.plain(text, 200)


async def _behind(gh, latest: str, commit: str) -> bool:
    if commit == latest:
        return False
    return await gh.compare(REPO, latest, commit) == "behind"  # None (not on GitHub), ahead or diverged: local work


async def fetch(gh, own: str | None, server: str | None, connected: bool) -> Check:
    """Look up the newest commit with `gh` (a GitHub) and class `own` and, when `connected`, `server` against it."""
    try:
        latest = revision.valid(await gh.branch_head(REPO, BRANCH))
        if latest is None:
            raise ValueError(f"GitHub didn't give a commit for {BRANCH}")
        own_behind = own is not None and await _behind(gh, latest, own)
        # A server that doesn't say its commit is older than any that does.
        server_behind = connected and (server is None or (await _behind(gh, latest, server) if server != own
                                                          else own_behind))
    except Exception as e:
        return Check(None, _reason(e), own, False, connected, server, False)
    return Check(latest, None, own, own_behind, connected, server, server_behind)


def check(own: str | None, server: str | None, connected: bool) -> Check:
    """`fetch` through `gh`, from the machine folder. Blocks; never raises."""
    try:
        from .github import GitHub
        home = machine.home()
        home.mkdir(parents=True, exist_ok=True)
        return asyncio.run(fetch(GitHub(home), own, server, connected))
    except Exception as e:
        return Check(None, _reason(e), own, False, connected, server, False)


def applies(check: Check | None, connected: bool, server_commit: str | None, installed: str | None = None) -> bool:
    """Whether `check` still shows an update: the icon was behind, or a server was and the icon is still connected
    to one on the same commit; and its newest commit isn't the one an update from the menu `installed`."""
    if check is None or check.error is not None or (installed is not None and check.latest == installed):
        return False
    return check.own_behind or (check.server_behind and connected and server_commit == check.server)


def _commits(check: Check) -> list[str]:
    lines = [f"Menu bar icon: {_short(check.own)}"]
    if check.connected and (check.server is None or check.server != check.own):
        lines.append(f"Server: {_short(check.server)}")
    return lines + [f"Newest on GitHub: {_short(check.latest)}"]


def confirmation(check: Check, connected: bool, running: int, old_lock: bool, host: object, port: object) -> Dialog:
    """The Update / Cancel question before installing `check.latest`. `connected` to a server with `running` jobs;
    `old_lock` when its server.lock has no flags record (it then comes back on `host`:`port`)."""
    from .menubar import stop_prompt
    if connected:
        server = ["The server will be stopped and started again in the background.", stop_prompt(running),
                  "A server started in a terminal comes back in the background."]
        if old_lock:
            server.append(f"This server didn't record how it was started, so it comes back on {host}:{port} "
                          "without a tailnet share or --watch.")
    else:
        server = ["No server is running; none will be started."]
    return Dialog(f"Update the factory to {_short(check.latest)}?", "\n".join([*_commits(check), "", " ".join(server)]))


def dialog(check: Check, connected: bool, server_commit: str | None, installed: str | None = None) -> Dialog:
    """What a check from the menu says when it ends, on an install that can't be updated from the menu, or when
    there is nothing to install. `installed` is the commit an update from the menu installed."""
    if check.error is not None:
        return Dialog("Couldn't check for updates", check.error)
    if installed is not None and check.latest == installed:
        return Dialog("The factory is updated",
                      f"{_short(installed)} is installed; the menu bar icon still runs {_short(check.own)} until you "
                      "Quit Factory from its menu and run `factory serve` again.")
    if applies(check, connected, server_commit):
        return Dialog("A newer commit of the factory is available", "\n".join([*_commits(check), "", MANUAL]))
    if check.own is None:
        return Dialog("The running commit can't be determined",
                      f"The newest on GitHub is {_short(check.latest)}, but this install doesn't record which commit "
                      "it runs.")
    return Dialog("The factory is up to date",
                  f"Running commit {_short(check.own)}; the newest on GitHub is {_short(check.latest)}.")
