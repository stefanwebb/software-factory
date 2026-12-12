"""Job state: factory/jobs/<job-id>/job.json and the legal moves between stages.

The orchestrator is the only writer. Every stage change goes through `move`,
which refuses transitions that aren't in TRANSITIONS.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Config

RUNNING = ("intake", "spec", "build", "gate", "review", "approve", "merging")
WAITING = ("needs-info", "needs-human", "approved", "cancelled")
TERMINAL = ("merged", "rejected")

TRANSITIONS: dict[str, set[str]] = {
    "intake": {"needs-info", "rejected", "spec"},
    "needs-info": {"intake", "rejected"},
    "spec": {"build", "rejected"},
    "build": {"gate", "needs-human", "rejected"},
    "gate": {"review", "build", "needs-human", "rejected"},
    "review": {"approve", "build", "needs-human", "rejected"},
    "approve": {"merging", "approved", "needs-human", "rejected"},
    "merging": {"merged", "needs-human", "rejected"},
    "needs-human": {"build", "rejected"},
    "approved": {"build", "rejected", "merging"},
    "cancelled": {*RUNNING, "rejected"},
}


class Refused(Exception):
    """An illegal move or a precondition that doesn't hold."""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(title: str) -> str:
    return "-".join(re.findall(r"[a-z0-9]+", title.lower())[:4]) or "issue"


class Store:
    def __init__(self, config: Config):
        self.config = config
        self.paths = config.paths
        self.jobs: dict[str, dict[str, Any]] = {}

    def load_all(self) -> None:
        self.jobs = {}
        if not self.paths.jobs.exists():
            return
        for d in sorted(self.paths.jobs.iterdir()):
            f = d / "job.json"
            if f.exists():
                self.jobs[d.name] = json.loads(f.read_text())

    def save(self, job: dict) -> None:
        job["updated"] = now()
        path = self.paths.job_dir(job["id"]) / "job.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(job, indent=2) + "\n")
        tmp.replace(path)
        self.jobs[job["id"]] = job

    def get(self, job_id: str) -> dict:
        if job_id not in self.jobs:
            raise Refused(f"no job {job_id}")
        return self.jobs[job_id]

    def by_issue(self, number: int) -> dict | None:
        return next((j for j in self.jobs.values() if j["issue"] == number), None)

    def running(self) -> list[dict]:
        return [j for j in self.jobs.values() if j["stage"] in RUNNING]

    def create(self, issue: dict) -> dict:
        self.paths.jobs.mkdir(parents=True, exist_ok=True)
        numbers = [int(p.name.split("-")[0]) for p in self.paths.jobs.iterdir() if p.name[:3].isdigit()]
        number = max(numbers, default=0) + 1
        job_id = f"{number:03d}-{slugify(issue['title'])}"
        self.paths.job_dir(job_id).mkdir()
        job = {
            "id": job_id,
            "number": number,
            "issue": issue["number"],
            "title": issue["title"],
            "issue_url": issue["url"],
            "pr": None,
            "pr_url": None,
            "pr_title": None,
            "branch": f"factory/{job_id}",
            "worktree": str(self.paths.worktree(job_id)),
            "base": self.config.base,
            "stage": "intake",
            "resume_stage": None,
            "round": 0,
            "round_limit": self.config.max_rounds,
            "intake": None,
            "reviewers": None,
            "gate": None,
            "reviews": {},
            "build_reason": None,
            "builder_session": None,
            "runs": [],
            "error": None,
            "started": now(),
            "ended": None,
            "updated": now(),
        }
        self.save(job)
        return job


def move(job: dict, stage: str) -> None:
    old = job["stage"]
    legal = TRANSITIONS.get(old, set())
    # Any unfinished job is done once its PR is merged on GitHub, however that happened.
    if stage not in legal and not (stage == "merged" and old not in TERMINAL):
        raise Refused(f"{job['id']}: {old} → {stage} is not a legal move")
    if old == "cancelled":
        job["resume_stage"] = None
    job["stage"] = stage
    job["ended"] = now() if stage in TERMINAL or stage in WAITING else None


def cancel(job: dict) -> None:
    if job["stage"] not in RUNNING:
        raise Refused(f"{job['id']} is {job['stage']}, not running")
    old = job["stage"]
    job["stage"], job["resume_stage"], job["ended"] = "cancelled", old, now()


def next_round(job: dict) -> None:
    job["round"] += 1
    job["gate"] = None
    job["reviews"] = {}


def job_dir(config: Config, job: dict) -> Path:
    return config.paths.job_dir(job["id"])
