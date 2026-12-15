"""What is left of GitHub's API limits for the account `gh` is logged in to.

The limits belong to the account, not to a repository: every repository the server looks after, and every
other program using the account, spends from the same ones. So the hub gives all its repositories one
`Budget`. REST ("core") and GraphQL ("graphql") each have their own, usually 5,000 an hour.

It learns what is left from the `X-RateLimit-*` headers of GitHub's answers. It doesn't use `gh api
rate_limit`, which has been seen to disagree with them.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime

from .proc import CommandError

LOW = 0.1  # below this share of a limit, polling slows down and leaves the rest for jobs and people
LOW_INTERVAL = 300  # seconds between full checks while the budget is low
LOW_POLL = 4  # how many times longer the waits between looks at a PR's checks are while the budget is low
READING_AGE = 300.0  # seconds before what is left of the GraphQL limit is asked again
MARGIN = 5.0  # seconds waited past GitHub's reset time
BACKOFF = 60.0  # the first pause when GitHub doesn't say how long; doubled each time it refuses again
MAX_BACKOFF = 900.0
WAKE = 30.0  # longest single sleep of a pause: a Mac's monotonic clock stops while it sleeps

LIMITED = re.compile(r"rate limit (already )?exceeded|secondary rate limit|RATE_LIMITED|HTTP 429", re.IGNORECASE)

# Whether a call refused for the rate limit waits for the limit to reset and is made again. A job's own steps
# wait: they have nothing better to do. A person's click, and the checks that hold the factory's lock, don't.
patient: ContextVar[bool] = ContextVar("patient", default=False)


class RateLimited(CommandError):
    """GitHub refused a call because the account's API limit is used up."""

    def __init__(self, error: CommandError, until: float):
        super().__init__(error.cmd, error.code, error.output)
        self.until = until

    def __str__(self) -> str:
        return f"GitHub's API limit is used up until {clock_time(self.until)}; try again then"


@dataclass(frozen=True)
class Reading:
    limit: int
    remaining: int
    reset: float  # epoch seconds
    at: float


def clock_time(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%H:%M:%S")


def pause_notice(until: float) -> str:
    return ("GitHub's API limit for this account is used up. Checks and steps that need GitHub wait until "
            f"{clock_time(until)}, then go on by themselves.")


class Budget:
    def __init__(self, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], object] = asyncio.sleep):
        self.clock, self.sleep = clock, sleep
        self.on_pause: Callable[[float], None] = lambda until: None  # told once when a pause starts
        self.readings: dict[str, Reading] = {}
        self.until = 0.0  # the pause's end, epoch seconds; in the past when there is none
        self._asked = float("-inf")  # when the GraphQL limit was last asked for, whether or not it answered
        self._refusals = 0  # in a row, without a time from GitHub
        self._paused = 0.0  # seconds of every pause so far, up to its end

    def seen(self, headers: Mapping[str, str]) -> Reading | None:
        """Note what an answer's headers (names in lower case) say is left."""
        try:
            reading = Reading(int(headers["x-ratelimit-limit"]), int(headers["x-ratelimit-remaining"]),
                              float(headers["x-ratelimit-reset"]), self.clock())
        except (KeyError, ValueError):
            return None
        self.readings[headers.get("x-ratelimit-resource", "core")] = reading
        return reading

    def low(self) -> bool:
        """Whether less than `LOW` of a limit is left, as far as the last answers say."""
        now = self.clock()
        return any(r.remaining < LOW * r.limit for r in self.readings.values() if r.reset > now)

    def ask_due(self) -> bool:
        """Whether to ask what is left of the GraphQL limit now; True at most once per `READING_AGE`."""
        if self.clock() - self._asked < READING_AGE:
            return False
        self._asked = self.clock()
        return True

    def left(self) -> float:
        """Seconds until the pause ends; 0 when there is none."""
        return max(0.0, self.until - self.clock())

    def paused(self) -> float:
        """Seconds spent paused so far. Subtracted from a clock, it keeps pauses out of a timeout."""
        return self._paused - self.left()

    def ok(self) -> None:
        self._refusals = 0

    def refused(self, headers: Mapping[str, str] | None = None) -> float:
        """GitHub refused a call for the limit: pause until it says to go on, or for a growing while when it
        doesn't say. Returns when the pause ends."""
        now, until = self.clock(), 0.0
        headers = headers or {}
        reading = self.seen(headers)
        if reading and reading.remaining == 0:
            until = reading.reset + MARGIN
        elif headers.get("retry-after", "").isdigit():
            until = now + int(headers["retry-after"]) + MARGIN
        if until <= now:
            if self.left():
                return self.until  # several calls refused at once: one pause, not one step of the backoff each
            until = now + min(BACKOFF * 2 ** min(self._refusals, 10), MAX_BACKOFF)
            self._refusals += 1
        if until > self.until:
            new = not self.left()
            self._paused += until - max(now, self.until)
            self.until = until
            if new:
                self.on_pause(until)
        return self.until

    async def wait(self) -> None:
        """Return once no pause is on."""
        while left := self.left():
            await self.sleep(min(left, WAKE))
