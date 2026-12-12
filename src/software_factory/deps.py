"""Dependencies between queued issues, declared as `Depends on #N` or `Blocked by #N` lines in their bodies.

Pure functions: parsing the declarations, finding cycles among queued issues, and the order to start them in.
"""

from __future__ import annotations

import heapq
import re

DECLARATION = re.compile(r"^\s*(?:[-*+]\s+)?(?:depends\s+on|blocked\s+by)\b\s*:?", re.IGNORECASE)
REFERENCE = re.compile(r"[\s,]*(?:and[\s,]+)?#(\d+)(?=[\s,.;:)]|$)", re.IGNORECASE)
FENCE = re.compile(r"^\s*(```|~~~)")


def parse_requires(number: int, body: str) -> list[int]:
    """The issues `number` requires, from the declaration lines in its body (fenced code ignored)."""
    found: list[int] = []
    fence = None
    for line in (body or "").splitlines():
        m = FENCE.match(line)
        if m:
            if fence is None:
                fence = m.group(1)
            elif m.group(1) == fence:
                fence = None
            continue
        if fence is not None:
            continue
        m = DECLARATION.match(line)
        if not m:
            continue
        pos = m.end()
        while ref := REFERENCE.match(line, pos):
            n = int(ref.group(1))
            if n != number and n not in found:
                found.append(n)
            pos = ref.end()
    return found


def cycles(edges: set[tuple[int, int]], queued: set[int]) -> list[list[int]]:
    """Each set of queued issues that require each other in a cycle, sorted, from `(issue, requires)` edges."""
    graph: dict[int, set[int]] = {n: set() for n in queued}
    for a, b in edges:
        if a in queued and b in queued:
            graph[a].add(b)

    def reach(start: int) -> set[int]:
        seen, stack = set(), [start]
        while stack:
            for nxt in graph[stack.pop()]:
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return seen

    reachable = {n: reach(n) for n in graph}
    found, placed = [], set()
    for n in sorted(graph):
        if n in placed or n not in reachable[n]:
            continue
        component = sorted(m for m in reachable[n] if n in reachable[m])
        placed.update(component)
        if len(component) > 1:
            found.append(component)
    return found


def start_order(numbers: list[int], edges: set[tuple[int, int]]) -> list[int]:
    """`numbers` with each prerequisite before its dependents, lowest number first when there is a choice."""
    present = set(numbers)
    waiting = {n: 0 for n in present}
    dependents: dict[int, list[int]] = {n: [] for n in present}
    for a, b in edges:
        if a in present and b in present and a != b:
            waiting[a] += 1
            dependents[b].append(a)
    heap = [n for n, count in waiting.items() if count == 0]
    heapq.heapify(heap)
    order = []
    while heap:
        n = heapq.heappop(heap)
        order.append(n)
        for d in dependents[n]:
            waiting[d] -= 1
            if waiting[d] == 0:
                heapq.heappush(heap, d)
    return order + sorted(present - set(order))  # a leftover cycle falls back to number order
