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

RUNNING = ("intake", "spec", "build", "review", "approve", "merging")
# "on-hold": intake found that the issue builds on another issue's work that isn't merged yet. The job waits,
# and its issue is back in the queue, held by `Depends on #N`, until that work has merged.
# "paused": the user asked to pause the job; its step ended and it waits before `resume_stage` (see `pause`).
WAITING = ("needs-info", "on-hold", "needs-human", "approved", "cancelled", "paused")
TERMINAL = ("merged", "rejected")

TRANSITIONS: dict[str, set[str]] = {
    "intake": {"needs-info", "on-hold", "rejected", "spec", "paused"},
    "needs-info": {"intake", "rejected"},
    "on-hold": {"intake", "rejected"},
    "spec": {"build", "rejected", "paused"},
    "build": {"review", "needs-human", "rejected", "paused"},
    "review": {"approve", "build", "needs-human", "rejected", "paused"},
    "approve": {"merging", "approved", "needs-human", "rejected", "paused"},
    "merging": {"merged", "needs-human", "build", "approved", "rejected"},
    "needs-human": {"build", "rejected", "merging"},
    "approved": {"build", "rejected", "merging"},
    "cancelled": {*RUNNING, "rejected"},
    "paused": {*RUNNING, "rejected"},
}


class Refused(Exception):
    """An illegal move or a precondition that doesn't hold."""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(title: str) -> str:
    return "-".join(re.findall(r"[a-z0-9]+", title.lower())[:4]) or "issue"


class Store:
    def __init__(self, config: Config, root: Path | None = None):
        self.config = config
        self.paths = config.paths
        self.root = root or self.paths.jobs
        self.jobs: dict[str, dict[str, Any]] = {}

    def dir(self, job_id: str) -> Path:
        return self.root / job_id

    def load_all(self) -> None:
        self.jobs = {}
        if not self.root.exists():
            return
        for d in sorted(self.root.iterdir()):
            f = d / "job.json"
            if f.exists():
                self.jobs[d.name] = upgrade(json.loads(f.read_text()))

    def save(self, job: dict) -> None:
        job["updated"] = now()
        path = self.dir(job["id"]) / "job.json"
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
        self.root.mkdir(parents=True, exist_ok=True)
        numbers = [int(p.name.split("-")[0]) for p in self.root.iterdir() if p.name[:3].isdigit()]
        number = max(numbers, default=0) + 1
        job_id = f"{number:03d}-{slugify(issue['title'])}"
        self.dir(job_id).mkdir()
        job = blank_job(self.config, job_id, number,
                        {"issue": issue["number"], "title": issue["title"], "issue_url": issue["url"]},
                        f"factory/{job_id}", str(self.paths.worktree(job_id)))
        self.save(job)
        return job


def blank_job(config: Config, job_id: str, number: int, issue_fields: dict, branch: str, worktree: str) -> dict:
    """A new job at intake; `issue_fields` gives its `issue`, `title` and `issue_url`."""
    return {
        "id": job_id,
        "number": number,
        **issue_fields,
        "pr": None,
        "pr_url": None,
        "pr_title": None,
        "branch": branch,
        "worktree": worktree,
        "base": config.base,
        "base_sha": None,
        "stage": "intake",
        "resume_stage": None,
        "pause_requested": False,  # the user asked to pause once the current step ends (see Factory.pause)
        "round": 0,
        "round_limit": config.max_rounds,
        "intake": None,
        "reviewers": None,
        "ci": None,  # the PR's checks the last time the merge step looked: PASS, FAIL, NONE or TIMEOUT
        "reviews": {},
        "build_reason": None,
        "builder_session": None,
        "merger_session": None,
        "requires": [],  # issues this one declares it depends on; their jobs merge first (see deps.py)
        "label_at": None,  # when the queue label the job was built from was applied, and by whom
        "labelled_by": None,
        "body_edited_at": None,  # the issue body's latest edit at that point
        "runs": [],
        "follow_ups": [],  # what agents suggested doing next (see followups.py)
        "actions": [],  # who ran, answered, merged… the job: {"action", "by" (a Tailscale login or None), "at"}
        "approval": None,  # a person's Approve & merge: {login, by, at, head, cause}; cleared by a new round
        "requests": [],  # each move to needs-info or needs-human, by step and cause (see input_requests.py)
        "error": None,
        "started": now(),
        "ended": None,
        "updated": now(),
    }


def upgrade(job: dict) -> dict:
    """A job written before the gate step was removed: what was waiting for the gate goes to review."""
    if job.get("stage") == "gate":
        job["stage"] = "review"
    if job.get("resume_stage") == "gate":
        job["resume_stage"] = "review"
    return job


def move(job: dict, stage: str, cause: str | None = None) -> None:
    """Move `job` to `stage`. A move to needs-info or needs-human needs a `cause`, and is recorded in
    `job["requests"]` under the stage the job leaves; a job from before that list existed records nothing."""
    old = job["stage"]
    legal = TRANSITIONS.get(old, set())
    # Any unfinished job is done once its PR is merged on GitHub, however that happened.
    if stage not in legal and not (stage == "merged" and old not in TERMINAL):
        raise Refused(f"{job['id']}: {old} → {stage} is not a legal move")
    if stage in ("needs-info", "needs-human"):
        if not cause:
            raise ValueError(f"{job['id']}: a move to {stage} needs a cause")
        if isinstance(job.get("requests"), list):
            job["requests"].append({"at": now(), "step": old, "stage": stage, "round": job["round"], "cause": cause})
    if old in ("cancelled", "paused"):
        job["resume_stage"] = None
    if stage in TERMINAL:
        job["pause_requested"] = False
    job["stage"] = stage
    job["ended"] = now() if stage in TERMINAL or stage in WAITING else None


def cancel(job: dict) -> None:
    if job["stage"] not in RUNNING:
        raise Refused(f"{job['id']} is {job['stage']}, not running")
    old = job["stage"]
    job["stage"], job["resume_stage"], job["ended"] = "cancelled", old, now()


def pause(job: dict, step: str) -> None:
    """Hold `job` before the stage it has just moved to, once the step that ran in `step` has ended. The move
    checked is `step` → paused, so a job that approve sent on to merging can still be held."""
    if job["stage"] not in RUNNING or "paused" not in TRANSITIONS.get(step, set()):
        raise Refused(f"{job['id']}: {step} → {job['stage']} can't be paused")
    job["resume_stage"], job["stage"], job["ended"] = job["stage"], "paused", now()
    job["pause_requested"] = False


def next_round(job: dict) -> None:
    job["round"] += 1
    job["ci"] = None
    job["reviews"] = {}


def job_dir(config: Config, job: dict) -> Path:
    return config.paths.job_dir(job["id"])
