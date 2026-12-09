"""In-process pub/sub that feeds the browser's Server-Sent Events streams."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

Event = dict[str, Any]


class Bus:
    def __init__(self) -> None:
        self._subs: set[tuple[asyncio.Queue, Callable[[Event], bool]]] = set()

    def publish(self, event: Event) -> None:
        for queue, accept in list(self._subs):
            if accept(event):
                try:
                    queue.put_nowait(event)
                except asyncio.QueueFull:
                    pass  # a stalled browser tab misses events; it re-syncs on reconnect

    def subscribe(self, accept: Callable[[Event], bool] = lambda e: True, size: int = 2000):
        queue: asyncio.Queue = asyncio.Queue(size)
        entry = (queue, accept)
        self._subs.add(entry)
        return queue, lambda: self._subs.discard(entry)
