"""Every repository the machine's one server looks after.

The hub holds a Factory per repository on the machine's list (machine.py),
one event bus they all publish on, and the notifier. A repository that can't
be loaded (its config is broken, its folder is gone, the sandbox isn't set
up) stays on the hub with the reason, so the page can say why, and the other
repositories carry on.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from pathlib import Path

from . import machine
from .budget import Budget, pause_notice
from .bus import Bus, Event
from .config import Config, ConfigError, load
from .factory import Factory
from .notify import Notifier
from .sandbox import Sandbox

log = logging.getLogger("software_factory")


class UnknownRepo(Exception):
    """No repository by that name is on the list."""


def usable(repo: machine.Repo) -> Config:
    """The repository's config, if the server can run its jobs; otherwise a ConfigError saying why not.

    A repository whose agents couldn't be sandboxed is never loaded, so nothing runs unsandboxed by accident.
    """
    if not repo.path.is_dir():
        raise ConfigError(f"{repo.path} isn't there any more; `factory remove {repo.name}` takes it off the list")
    config = load(repo.path)
    if problems := Sandbox(config).problems():
        raise ConfigError("agents run sandboxed, but " + "; ".join(problems))
    return config


class ScopedBus:
    """One repository's side of the hub's bus: what it publishes carries the repository's name."""

    def __init__(self, bus: Bus, repo: str):
        self.bus, self.repo = bus, repo

    def publish(self, event: Event) -> None:
        self.bus.publish({**event, "repo": self.repo})

    def subscribe(self, accept: Callable[[Event], bool] = lambda e: True, size: int = 2000):
        return self.bus.subscribe(lambda e: e.get("repo") == self.repo and accept(e), size)


class Hub:
    def __init__(self, *, watch: Callable[[Config], int] | None = None, url: str = "http://localhost:8765/",
                 notify: bool = True):
        self.bus = Bus()
        self.budget = Budget()                  # GitHub's API limits: the account's, so every repository shares it
        self.budget.on_pause = self._limit_reached
        self.watch = watch                      # `factory serve --watch`: each repository's auto-refresh override
        self.url = url                          # where a notification's click should lead
        self.factories: dict[str, Factory] = {}
        self.listed: dict[str, Path] = {}       # every repository on the list, loaded or not, in order
        self.errors: dict[str, str] = {}        # why a listed repository isn't loaded
        self.managed = True                     # False when built around given factories (tests, embedding)
        self.started = False
        self.pages = 0                          # connected pages that show their own notifications
        self.notifier = Notifier(self, enabled=notify)
        self.loop: asyncio.AbstractEventLoop | None = None  # the server's loop, between start() and stop()
        self._announcements: list[Event] | None = []  # notices announced before start(), published by it
        self._announcing = threading.Lock()
        # `factory serve --tailnet`: {"state": "pending", "lines": [...]}, {"state": "shared", "url": ...} or
        # {"state": "stopped", "reason": ...} or {"state": "refused", "reason": ...} (Funnel was on once Tailscale
        # listed the port); None without --tailnet
        self.tailnet: dict | None = None

    @classmethod
    def of(cls, factory: Factory, name: str | None = None) -> Hub:
        """A hub around one factory that already exists, instead of the machine's list."""
        hub = cls()
        hub.managed = False
        hub.adopt(name or machine.slug(factory.paths.repo.name), factory)
        return hub

    def adopt(self, name: str, factory: Factory) -> None:
        factory.name = name
        factory.bus = ScopedBus(self.bus, name)
        factory.gh.budget = self.budget
        self.factories[name] = factory
        self.listed[name] = factory.paths.repo
        self.errors.pop(name, None)

    def _limit_reached(self, until: float) -> None:
        """Say once for the whole machine that GitHub's API limit is used up, and show it on every repository."""
        text = pause_notice(until)
        log.warning(text)
        self.bus.publish({"type": "notice", "level": "error", "text": text})
        for factory in self.factories.values():
            factory.publish_auto()

    def get(self, name: str) -> Factory:
        if name in self.factories:
            return self.factories[name]
        if name in self.errors:
            raise ConfigError(f"{name} isn't loaded: {self.errors[name]}")
        raise UnknownRepo(name)

    def _load(self, repo: machine.Repo) -> None:
        try:
            factory = Factory(usable(repo), watch=self.watch(load(repo.path)) if self.watch else None)
        except Exception as e:  # noqa: BLE001 - one broken repository mustn't stop the others
            self.errors[repo.name] = str(e) or type(e).__name__
            log.warning("%s: not loaded: %s", repo.name, self.errors[repo.name])
            return
        self.adopt(repo.name, factory)
        factory.startup()
        if self.started:
            factory.start_watch()

    async def sync(self) -> None:
        """Make what is loaded match the machine's list: load what was added, drop what was removed."""
        if self.managed:
            listed = machine.repos()
            for name in [n for n in self.listed if n not in {r.name for r in listed}]:
                factory = self.factories.get(name)
                if factory and factory.tasks:
                    self.errors[name] = "taken off the list, but it still has jobs running; they finish first"
                    continue
                if factory:
                    await factory.shutdown()
                self.factories.pop(name, None)
                self.errors.pop(name, None)
                del self.listed[name]
            for repo in listed:
                if repo.name not in self.factories:
                    self.listed[repo.name] = repo.path
                    self._load(repo)
        self.bus.publish({"type": "hub", "hub": self.snapshot()})

    async def start(self) -> None:
        await self.sync()
        if not self.managed:
            for factory in self.factories.values():
                factory.startup()
        self.started = True
        for factory in self.factories.values():
            factory.start_watch()
        self.notifier.start()
        with self._announcing:
            self.loop = asyncio.get_running_loop()
            announced, self._announcements = self._announcements or [], None
        for event in announced:
            self.bus.publish(event)

    async def stop(self) -> None:
        with self._announcing:
            self.loop = None
        await self.notifier.stop()
        for factory in self.factories.values():
            await factory.shutdown()
        self.started = False

    def announce(self, text: str, level: str = "info") -> None:
        """Publish a notice for every page, from any thread: held until start(), dropped after stop()."""
        event = {"type": "notice", "level": level, "text": text}
        with self._announcing:
            if self.loop is None:
                if self._announcements is not None:
                    self._announcements.append(event)
                return
            self._soon(self.bus.publish, event)

    def set_tailnet(self, status: dict | None) -> None:
        """Set where `factory serve --tailnet` stands, from any thread; pages read it in the snapshot."""
        with self._announcing:
            self.tailnet = status
            if self.loop is not None:
                self._soon(lambda: self.bus.publish({"type": "hub", "hub": self.snapshot()}))

    def _soon(self, callback: Callable, *args) -> None:
        try:
            self.loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:  # the loop is closed
            pass

    def snapshot(self) -> dict:
        return {"repos": [{"name": name, "path": str(path), "error": self.errors.get(name),
                           "state": self.factories[name].snapshot() if name in self.factories else None}
                          for name, path in self.listed.items()],
                "tailnet": self.tailnet}
