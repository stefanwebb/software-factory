"""The pipeline as a repository's config sets it up: steps, edges and settings for the UI's Pipeline view.

Everything the view draws is decided here, edge labels included, so the picture follows the
orchestrator's rules (`store.TRANSITIONS`, `factory.MERGE_ATTEMPTS`) and the loaded config.
"""

from __future__ import annotations

from typing import Any

from .config import Config
from .factory import MERGE_ATTEMPTS
from .roles import REVIEWERS
from .store import TRANSITIONS

AGENTS = (("intake", "intake", "Intake", "intake"), ("spec", "spec", "Spec writer", "spec-writer"),
          ("build", "build", "Builder", "builder"))


def known_reviewers(config: Config) -> list[str]:
    """The built-in reviewers, then any other reviewer the config names, in order of first appearance."""
    names = list(REVIEWERS)
    for table in (config["routing"], config["surface_reviewers"]):
        for reviewers in table.values():
            for name in reviewers:
                if name not in names:
                    names.append(name)
    return names


def _reviewer(config: Config, name: str) -> dict[str, Any]:
    by_risk: list[dict[str, Any]] = []
    for risk, reviewers in config["routing"].items():
        if name not in reviewers:
            continue
        entry = next((e for e in by_risk if e["model"] == reviewers[name]), None)
        if entry is None:
            by_risk.append({"risks": [risk], "model": reviewers[name]})
        else:
            entry["risks"].append(risk)
    by_surface = [{"surface": surface, "model": reviewers[name]}
                  for surface, reviewers in config["surface_reviewers"].items() if name in reviewers]
    return {"id": f"reviewer-{name}", "kind": "reviewer", "stage": "review", "label": name, "group": "review",
            "by_risk": by_risk, "by_surface": by_surface, "off": not by_risk and not by_surface}


def describe(config: Config) -> dict[str, Any]:
    """The steps, groups, edges and settings the Pipeline view draws for this config."""
    labels = config.labels
    rounds = config.max_rounds
    auto_merge = bool(config["auto_merge"])
    escalate = bool(config.escalate_paths)
    settings = {"queue_label": labels["queue"], "max_rounds": rounds, "auto_merge": auto_merge,
                "merge_method": config["merge_method"], "escalate_paths": escalate, "merge_attempts": MERGE_ATTEMPTS}

    def step(id: str, kind: str, stage: str | None, label: str, **extra: Any) -> dict[str, Any]:
        return {"id": id, "kind": kind, "stage": stage, "label": label, "group": None, **extra}

    steps = [step("queue", "start", None, "GitHub issue", queue_label=labels["queue"])]
    steps += [step(id, "agent", stage, label, role=role, model=config.model(role)) for id, stage, label, role in AGENTS]
    steps.append(step("gate", "gate", "gate", "Gate", checks="factory/checks.sh",
                      checks_timeout=int(config["checks_timeout"]),
                      protected_paths=len(config["protected_paths"]), forbidden_paths=len(config.forbidden_paths)))
    steps += [_reviewer(config, name) for name in known_reviewers(config)]
    steps.append(step("approve", "agent", "approve", "Approver", role="approver", model=config.model("approver"),
                      escalate_paths=escalate))
    if not auto_merge:
        steps.append(step("approved", "wait", "approved", "Approved", label_name=labels["approved"]))
    steps += [
        step("merging", "end", "merging", "Merging", merge_method=config["merge_method"],
             merge_attempts=MERGE_ATTEMPTS, conflict_rounds=1),
        step("merged", "end", "merged", "Merged"),
        step("needs-info", "wait", "needs-info", "Needs info", label_name=labels["needs_info"]),
        step("needs-human", "wait", "needs-human", "Needs human", label_name=labels["needs_human"]),
        step("rejected", "end", "rejected", "Rejected"),
    ]

    def edge(src: str, dst: str, kind: str, label: str) -> dict[str, str]:
        return {"from": src, "to": dst, "kind": kind, "label": label}

    edges = [
        edge("queue", "intake", "next", f"labelled {labels['queue']}"),
        edge("intake", "spec", "next", "ACCEPT"),
        edge("intake", "needs-info", "exit", "NEEDS-INFO"),
        edge("intake", "rejected", "exit", "REJECT"),
        edge("needs-info", "intake", "loop", "author replied"),
        edge("spec", "build", "next", "spec.md"),
        edge("build", "gate", "next", "committed, pushed"),
        edge("build", "needs-human", "exit", "BLOCKED"),
        edge("gate", "review", "next", "PASS"),
        edge("gate", "build", "loop", f"FAIL, rounds left (max {rounds})"),
        edge("gate", "needs-human", "exit", f"FAIL in round {rounds}"),
        edge("review", "approve", "next", "all PASS"),
        edge("review", "build", "loop", f"CHANGES, rounds left (max {rounds})"),
        edge("review", "needs-human", "exit", f"CHANGES in round {rounds}"),
        edge("approve", "needs-human", "exit", "ESCALATE"),
    ]
    if escalate:
        edges.append(edge("approve", "needs-human", "exit", "branch touches escalate_paths"))
    if auto_merge:
        edges.append(edge("approve", "merging", "next", "APPROVE + auto_merge"))
    else:
        edges += [edge("approve", "approved", "next", "APPROVE: PR ready"),
                  edge("approved", "merging", "next", "you press Merge")]
    edges += [
        edge("merging", "merged", "next", f"synced, gate PASS, merged ({config['merge_method']})"),
        edge("merging", "build", "loop", "conflict (once)"),
        edge("merging", "needs-human", "exit", f"second conflict, gate FAIL or base moved during {MERGE_ATTEMPTS} gates"),
    ]
    groups = [{"id": "review", "label": "Reviewers", "stage": "review"}]

    stages = {s["id"]: s["stage"] for s in steps} | {g["id"]: g["stage"] for g in groups}
    for e in edges:
        a, b = stages[e["from"]], stages[e["to"]]
        assert a is None or b is None or b in TRANSITIONS[a], f"{a} → {b} isn't a legal move"
    return {"steps": steps, "groups": groups, "edges": edges, "settings": settings}
