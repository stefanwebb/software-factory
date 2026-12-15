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
MANUAL = ("Updating from the menu isn't available yet. Update the install the way it was made, then restart the "
          "server and the menu bar icon.")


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


def applies(check: Check | None, connected: bool, server_commit: str | None) -> bool:
    """Whether `check` still shows an update: the icon was behind, or a server was and the icon is still connected
    to one on the same commit."""
    if check is None or check.error is not None:
        return False
    return check.own_behind or (check.server_behind and connected and server_commit == check.server)


def dialog(check: Check, connected: bool, server_commit: str | None) -> Dialog:
    """What a check from the menu says when it ends."""
    if check.error is not None:
        return Dialog("Couldn't check for updates", check.error)
    if applies(check, connected, server_commit):
        lines = [f"Menu bar icon: {_short(check.own)}"]
        if check.connected and (check.server is None or check.server != check.own):
            lines.append(f"Server: {_short(check.server)}")
        lines += [f"Newest on GitHub: {_short(check.latest)}", "", MANUAL]
        return Dialog("A newer commit of the factory is available", "\n".join(lines))
    if check.own is None:
        return Dialog("The running commit can't be determined",
                      f"The newest on GitHub is {_short(check.latest)}, but this install doesn't record which commit "
                      "it runs.")
    return Dialog("The factory is up to date",
                  f"Running commit {_short(check.own)}; the newest on GitHub is {_short(check.latest)}.")
