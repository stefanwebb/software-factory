"""Installing a newer commit of the factory from the menu bar icon (no PyObjC: the icon uses it, and its tests run
anywhere).

Two kinds of install can be updated: a `uv tool` install from the factory's GitHub repository with no pinned
revision (`uv tool upgrade software-factory`), and a checkout of `main` that runs from its own `.venv`
(`gitops.update_checkout`, fast-forward only, then `uv sync --extra menubar`). Anything else is "other", and the
menu only says how to update it by hand. The restart of the server lives in menubar.py, with Start and Stop.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from . import gitops, machine, notify, revision, updates

Kind = Literal["uv-tool", "checkout", "other"]
UPDATABLE = ("uv-tool", "checkout")
PIN_KEYS = ("rev", "tag", "branch")


def _uv_tool(direct_url: str | None, receipt: str | None) -> bool:
    """Whether direct_url.json and uv-receipt.toml say: a `uv tool` install of the factory's GitHub repository, not
    pinned to a revision."""
    if direct_url is None or receipt is None:
        return False
    data = json.loads(direct_url)
    if not isinstance(data, dict) or not isinstance(vcs := data.get("vcs_info"), dict):
        return False
    if revision.valid(vcs.get("commit_id")) is None or "requested_revision" in vcs:
        return False
    if revision._github_repo(data.get("url")) != updates.REPO:
        return False
    tool = tomllib.loads(receipt).get("tool")
    requirements = tool.get("requirements") if isinstance(tool, dict) else None
    if not isinstance(requirements, list) or len(requirements) != 1 or not isinstance(requirements[0], dict):
        return False
    req = requirements[0]
    if req.get("name") != "software-factory" or any(key in req for key in PIN_KEYS):
        return False
    git = req.get("git")
    if not isinstance(git, str):
        return False
    url = git.removeprefix("git+")
    parts = urlsplit(url)
    if parts.query or parts.fragment or "?" in url or "#" in url or "@" in parts.path:
        return False
    return revision._github_repo(url) == updates.REPO


def _checkout(prefix: Path, rev: revision.Revision, branch: str | None, origin: str | None) -> bool:
    """Whether the icon runs from a checkout of the factory's `main`, in the checkout's own `.venv`."""
    if rev.checkout is None or branch != "main" or revision._github_repo(origin) != updates.REPO:
        return False
    return prefix.resolve() == (rev.checkout / ".venv").resolve()


def classify(direct_url: str | None, receipt: str | None, prefix: Path, rev: revision.Revision,
             branch: str | None, origin: str | None) -> Kind:
    """The kind of install, from direct_url.json's text, uv-receipt.toml's text (None when there is none),
    `sys.prefix`, the running revision, and the checkout's branch and origin URL. Never raises."""
    try:
        if _uv_tool(direct_url, receipt):
            return "uv-tool"
        if _checkout(prefix, rev, branch, origin):
            return "checkout"
    except Exception:
        pass
    return "other"


def detect() -> Kind:
    """This process's kind of install. Blocks on read-only git calls; never raises."""
    try:
        prefix = Path(sys.prefix)
        receipt_path = prefix / "uv-receipt.toml"
        receipt = receipt_path.read_text(encoding="utf-8") if receipt_path.is_file() else None
        rev = revision.running()
        branch = origin = None
        if rev.checkout is not None:
            branch = revision._git(rev.checkout, "symbolic-ref", "--quiet", "--short", "HEAD")
            origin = revision._git(rev.checkout, "remote", "get-url", "origin")
        return classify(revision._direct_url(), receipt, prefix, rev, branch, origin)
    except Exception:
        return "other"


def uv() -> str:
    """The `uv` command: $FACTORY_UV, else `uv` on PATH."""
    return os.environ.get("FACTORY_UV") or "uv"


@dataclass(frozen=True)
class Installed:
    ok: bool
    commit: str | None = None  # the commit now installed, when ok
    reason: str = ""  # why not, in words, when not ok
    output: str = ""  # every install command's output


def _uv(run: Callable[..., subprocess.CompletedProcess], args: list[str], cwd: Path) -> tuple[bool, str, str]:
    """Run `uv <args>` in `cwd`: whether it worked, why not in one line, and its output. Logged to stderr."""
    argv = [uv(), *args]
    try:
        result = run(argv, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    except OSError as e:
        reason = f"{argv[0]} couldn't be run: {e.strerror or e}"
        print(f"menubar: $ {' '.join(argv)}\n{reason}", file=sys.stderr, flush=True)
        return False, notify.plain(reason, 300), reason
    output = (result.stdout or "") + (result.stderr or "")
    print(f"menubar: $ {' '.join(argv)} (in {cwd}, exit {result.returncode})\n{output}", file=sys.stderr, flush=True)
    if result.returncode == 0:
        return True, "", output
    lines = [line for line in output.splitlines() if line.strip()]
    return False, notify.plain(lines[-1] if lines else f"exited with status {result.returncode}", 300), output


def _last_line(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    return notify.plain(lines[-1], 300) if lines else "git gave no reason"


def _checkout_reason(update: gitops.CheckoutUpdate) -> str:
    if update.outcome == "files-in-way":
        return (f"Git can't fast-forward main: these files would be overwritten: {', '.join(update.files)}. "
                "Nothing was changed.")
    if update.outcome == "local-commits":
        return "main has commits that aren't on GitHub"
    if update.outcome == "busy":
        return "a merge, rebase, cherry-pick or bisect is under way in the checkout"
    if update.outcome == "offline":
        return f"couldn't fetch from origin: {_last_line(update.detail)}"
    return _last_line(update.detail)


def install(kind: Kind, checkout: Path | None, latest: str | None,
            run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> Installed:
    """Install the newest commit into this install of kind `kind` (`latest` is what the check found). Never
    stashes, resets, switches or overwrites anything in a checkout. Blocks; never raises."""
    try:
        if kind == "uv-tool":
            folder = machine.home()
            folder.mkdir(parents=True, exist_ok=True)
            ok, reason, output = _uv(run, ["tool", "upgrade", "software-factory"], folder)
            if not ok:
                return Installed(False, reason=reason, output=output)
            importlib.invalidate_caches()
            found = revision._from_direct_url(revision._direct_url())
            return Installed(True, (found and found.commit) or latest, output=output)
        if kind == "checkout" and checkout is not None:
            update = asyncio.run(gitops.update_checkout(checkout, "main"))
            print(f"menubar: updating {checkout}: {update.outcome}", file=sys.stderr, flush=True)
            if update.outcome not in ("updated", "current"):
                return Installed(False, reason=_checkout_reason(update), output=update.detail)
            ok, reason, output = _uv(run, ["sync", "--extra", "menubar"], checkout)
            if not ok:
                return Installed(False, reason=(f"The checkout's files were moved to {update.new[:7]}, but "
                                                f"`uv sync --extra menubar` failed: {reason}"), output=output)
            return Installed(True, update.new, output=output)
        return Installed(False, reason="This install can't be updated from the menu.")
    except Exception as e:
        print(f"menubar: the update failed: {e!r}", file=sys.stderr, flush=True)
        return Installed(False, reason=notify.plain(str(e) or type(e).__name__, 300))


def _flag(value: object, kind: type) -> bool:
    return isinstance(value, kind) and not isinstance(value, bool)


def restart_flags(info: dict | None) -> list[str]:
    """`factory serve --background`'s flags to start the server in server.lock (`info`) again as it was started:
    its `flags` record, or, for a server from before it wrote one, the host and port it ran on."""
    info = info or {}
    flags = info.get("flags")
    out: list[str] = []
    if isinstance(flags, dict):
        if _flag(flags.get("host"), str):
            out += ["--host", flags["host"]]
        if _flag(flags.get("port"), int):
            out += ["--port", str(flags["port"])]
        if _flag(flags.get("watch"), str):
            out.append(f"--watch={flags['watch']}")
        if flags.get("tailnet") is True:
            out.append("--tailnet")
        return out
    if _flag(info.get("host"), str) and info["host"]:
        out += ["--host", info["host"]]
    if _flag(info.get("port"), int):
        out += ["--port", str(info["port"])]
    return out


@dataclass(frozen=True)
class Outcome:
    """How an update from the menu went: the install, and the restart of the server it was connected to."""
    installed: Installed
    connected: bool  # a server was running when Update was chosen
    stop_error: str | None = None  # why `factory stop` failed: the server still runs
    start_error: str | None = None  # why `factory serve --background` failed after a stop
    relaunched: bool = False  # the icon handed over to a new icon on the installed commit
    relaunch_error: str | None = None  # why the icon didn't restart on it


def _short(commit: str | None) -> str:
    return commit[:7] if commit else "unknown"


def outcome_dialog(outcome: Outcome, own: str | None) -> updates.Dialog:
    """What the icon says when an update ends."""
    installed = outcome.installed
    if not installed.ok:
        text = [installed.reason]
        if outcome.connected:
            text.append("The server wasn't touched.")
        text.append(f"The full output is in {machine.menubar_log_path()}.")
        return updates.Dialog("The update wasn't installed", "\n\n".join(text))
    commit = _short(installed.commit)
    if outcome.relaunched:
        again = f"The menu bar icon has restarted on {commit}."
    elif outcome.relaunch_error is not None:
        again = (f"The menu bar icon couldn't restart on {commit} ({outcome.relaunch_error}); it still runs "
                 f"{_short(own)}: Quit Factory from its menu, then run `factory serve` to start both on the new "
                 f"commit. Its output is in {machine.menubar_log_path()}.")
    else:
        again = (f"The menu bar icon still runs {_short(own)}: Quit Factory from its menu, then run `factory serve` to "
                 "start both on the new commit.")
    if outcome.stop_error is not None:
        return updates.Dialog("The update is installed, but the server wasn't restarted",
                              f"{commit} is installed, but the server couldn't be stopped: {outcome.stop_error}\n\n"
                              "The server still runs the old commit: restart it with Quit Factory, then run "
                              f"`factory serve`.\n\n{again}")
    if outcome.start_error is not None:
        return updates.Dialog("The update is installed, but the server didn't start again",
                              f"{commit} is installed and the server was stopped, but it didn't start again: "
                              f"{outcome.start_error}. Show log has the rest.\n\n{again}")
    server = ("The server was restarted on it." if outcome.connected
              else "No server was running, so none was started.")
    return updates.Dialog(f"The factory is updated to {commit}", f"{commit} is installed. {server}\n\n{again}")
