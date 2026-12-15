"""Tell a person that a job needs them when no page is open to do it.

An open page shows its own notifications with the browser's Notification API
(static/app.js) and says so when it connects. While at least one such page is
connected the server stays quiet; otherwise it sends a desktop notification
itself. On macOS that is `terminal-notifier` when it is installed (clicking
the notification opens the job) and `osascript` otherwise. $FACTORY_NOTIFY
names a command to run instead, as `<command> <title> <body> <url>`, which is
also how another platform can be given one.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING
from urllib.parse import quote

from .store import RUNNING

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger("software_factory")

Send = Callable[[str, str, str], None]


def needs_you(job: dict) -> str | None:
    """Why a job is waiting on a person, in a few words; None when it isn't.

    A cancelled or paused job isn't included: the person who cancelled or paused it already knows. Neither is
    an approved job set aside until another job merges (`merge_after`): it waits for that job, not for a person.
    static/app.js has the same rule (`needsYou`) for the page's own notifications.
    """
    stage = job["stage"]
    if job.get("error") and stage in RUNNING:
        return "Stopped: resume to continue"
    if stage == "approved" and job.get("merge_after") is None:
        return f"Approved: PR #{job['pr']} is ready to merge"
    return {"needs-info": "Intake has a question for the author", "needs-human": "Needs your decision"}.get(stage)


def plain(text: object, limit: int = 180) -> str:
    """One line of text for a notification: control characters out, and not too long."""
    out = re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(text))).strip()
    return out if len(out) <= limit else out[:limit - 1] + "…"


def command(title: str, body: str, url: str) -> list[str] | None:
    """The command that shows a desktop notification here, or None if there isn't one.

    Titles come from GitHub issues, so the text only ever travels as arguments, never inside a script.
    """
    if custom := os.environ.get("FACTORY_NOTIFY"):
        return [custom, title, body, url]
    if sys.platform != "darwin":
        return None
    if notifier := shutil.which("terminal-notifier"):
        return [notifier, "-title", title, "-message", body, "-open", url, "-group", url]
    if script := shutil.which("osascript"):
        return [script, "-e", "on run argv", "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
                "-e", "end run", title, body]
    return None


class Notifier:
    """Watches every repository's jobs and notifies when one starts to need a person."""

    def __init__(self, hub: Hub, send: Send | None = None, enabled: bool = True):
        self.hub = hub
        self.enabled = enabled
        self.send = send or self._spawn
        self.seen: dict[tuple[str, str], str | None] = {}
        self._tasks: set[asyncio.Task] = set()
        self._queue: asyncio.Queue | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self._runner: asyncio.Task | None = None

    def start(self) -> None:
        self.prime()
        self._queue, self._unsubscribe = self.hub.bus.subscribe(lambda e: e["type"] in ("job", "hub"))
        self._runner = asyncio.create_task(self._run(), name="notifier")

    async def stop(self) -> None:
        if self._unsubscribe:
            self._unsubscribe()
        if self._runner:
            self._runner.cancel()
            await asyncio.wait([self._runner])
            self._runner = None

    def prime(self) -> None:
        """Remember how every job stands now, so what was already waiting isn't announced again."""
        for name, factory in self.hub.factories.items():
            for job in factory.store.jobs.values():
                self.seen.setdefault((name, job["id"]), needs_you(job))

    async def _run(self) -> None:
        assert self._queue is not None
        while True:
            event = await self._queue.get()
            try:
                self.handle(event)
            except Exception:  # noqa: BLE001 - a notification must never take the server down
                log.exception("notifier failed on a %s event", event.get("type"))

    def handle(self, event: dict) -> None:
        if event["type"] == "hub":  # a repository was added or dropped
            self.prime()
            return
        repo, job = event["repo"], event["job"]
        reason = needs_you(job)
        before = self.seen.get((repo, job["id"]))
        self.seen[(repo, job["id"])] = reason
        if not reason or reason == before or not self.enabled or self.hub.pages > 0:
            return
        url = f"{self.hub.url}#/r/{quote(repo, safe='')}/job/{quote(job['id'], safe='')}"
        self.send(plain(f"Software factory · {repo}", 80), plain(f"#{job['issue']} {job['title']}: {reason}"), url)

    def _spawn(self, title: str, body: str, url: str) -> None:
        cmd = command(title, body, url)
        if cmd is None:
            return
        task = asyncio.create_task(self._exec(cmd))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _exec(cmd: list[str]) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(proc.wait(), 10)
        except (OSError, asyncio.TimeoutError) as e:
            log.warning("couldn't show a desktop notification: %s", e)
