"""Requests for input: how often each pipeline step stopped a job for a person, and why.

`store.move` records each move to needs-info or needs-human in the job's `requests` list, under the
stage the job left and with one of the `CAUSES` keys below. A job created before that list existed
has no `requests` key; it is counted as left out, never partly.

Pure functions: nothing here writes job.json.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Iterable

from . import pipeline, store
from .config import Config

ASKING = ("needs-info", "needs-human")

CAUSES = {
    "needs-info": "intake asked the author",
    "wait-repeated": "intake kept waiting",
    "builder-blocked": "builder blocked",
    "rounds-used-up": "review rounds used up",
    "approver-escalate": "approver escalated",
    "escalate-paths": "escalate_paths forced it",
    "no-checks": "PR has no checks",
    "checks-timeout": "checks timed out",
    "base-moving": "base branch kept moving",
    "merge-unfixed": "merge problem not fixed",
    "merger-blocked": "merger blocked",
    "merger-unpushable": "merger's work can't be pushed",
    "approved-commit-gone": "branch lost the approved commit",
}


def steps() -> list[str]:
    """The running stages that can move a job to needs-info or needs-human, in pipeline order."""
    return [s for s in store.RUNNING if store.TRANSITIONS.get(s, set()) & set(ASKING)]


def stage_labels(config: Config) -> dict[str, str]:
    """Each stage's label as the Pipeline view shows it: a group's label, else its first step's."""
    described = pipeline.describe(config)
    labels = {g["stage"]: g["label"] for g in described["groups"]}
    for s in described["steps"]:
        if s["stage"] and s["stage"] not in labels:
            labels[s["stage"]] = s["label"] or s["stage"]
    return labels


def report(jobs: Iterable[dict[str, Any]], labels: dict[str, str]) -> dict[str, Any]:
    """Every covered job's requests for input, counted by step and cause."""
    rows = steps()
    counts: dict[str, int] = dict.fromkeys(rows, 0)
    ids: dict[str, set[str]] = {s: set() for s in rows}
    causes: dict[str, Counter] = {s: Counter() for s in rows}
    covered = left_out = 0
    for job in jobs:
        requests = job.get("requests")
        if not isinstance(requests, list):
            left_out += 1
            continue
        covered += 1
        for entry in requests:
            if not isinstance(entry, dict) or entry.get("step") not in counts:
                continue
            step = entry["step"]
            counts[step] += 1
            ids[step].add(job.get("id"))
            causes[step][str(entry.get("cause"))] += 1
    return {
        "total": sum(counts.values()),
        "jobs": covered,
        "left_out": left_out,
        "steps": [{"step": s, "label": labels.get(s, s), "requests": counts[s], "jobs": len(ids[s]),
                   "causes": [{"cause": c, "label": CAUSES.get(c, c), "count": n}
                              for c, n in sorted(causes[s].items(), key=lambda kv: (-kv[1], kv[0]))]}
                  for s in rows],
    }
