"""`factory replay`: re-run a past job's issue from the commit it started from, and compare.

A replay is a normal job driven by a `ReplayFactory`, which keeps it apart from
real work by overriding the Factory's hooks rather than by `if replay` checks:
its job folder lives in factory/replays/, its worktree and branch start at the
original's `base_sha`, and nothing is pushed. A `RecordingGitHub` stands in for
GitHub: every would-be write lands in the replay's skipped.jsonl instead, and
any other `gh` call raises.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from . import costs, gitops
from .config import Config
from .factory import Factory, verdict_of
from .github import GitHub
from .proc import Result
from .sandbox import Sandbox
from .store import Refused, Store, blank_job, now

DASH = "–"


def record(path: Path, action: str, **args) -> None:
    """One line of skipped.jsonl: a GitHub write or push the replay didn't make."""
    with path.open("a") as f:
        f.write(json.dumps({"at": now(), "action": action, **args}) + "\n")


class RecordingGitHub(GitHub):
    """Writes go to skipped.jsonl; reads of GitHub are refused; `gh` is never run."""

    def __init__(self, repo: Path, skipped: Path):
        super().__init__(repo)
        self.skipped = skipped
        self.prs: dict[int, dict] = {}

    async def _call(self, args: list[str], input: str | None = None) -> Result:
        raise Refused(f"a replay doesn't call gh ({' '.join(args[:2])})")

    async def check_budget(self) -> None:
        pass

    async def login(self) -> str:
        return "factory-replay"

    async def repo_info(self) -> dict:
        raise Refused("a replay doesn't read GitHub")

    async def list_issues(self, label: str) -> list[dict]:
        raise Refused("a replay doesn't read GitHub")

    async def open_prs(self) -> set[int]:
        raise Refused("a replay doesn't read GitHub")

    async def issue_titles(self, limit: int = 500) -> list[dict]:
        raise Refused("a replay doesn't read GitHub")

    async def issue(self, number: int) -> dict:
        raise Refused("a replay doesn't read GitHub")

    async def commit_checks(self, ref: str) -> dict:
        raise Refused("a replay doesn't read GitHub")

    async def comment_issue(self, number: int, body: str, *, marker: bool = True) -> None:
        record(self.skipped, "comment_issue", number=number, body=body, marker=marker)

    async def edit_issue_body(self, number: int, body: str) -> None:
        record(self.skipped, "edit_issue_body", number=number, body=body)

    async def label_issue(self, number: int, add: list[str] = (), remove: list[str] = ()) -> None:
        record(self.skipped, "label_issue", number=number, add=list(add), remove=list(remove))

    async def close_issue(self, number: int, reason: str = "not planned") -> None:
        record(self.skipped, "close_issue", number=number, reason=reason)

    async def create_label(self, name: str, color: str, description: str) -> None:
        record(self.skipped, "create_label", name=name, color=color, description=description)

    async def create_issue(self, title: str, body: str, label: str) -> dict:
        record(self.skipped, "create_issue", title=title, body=body, label=label)
        return {"number": 0, "url": "replay://issue/0"}

    async def find_pr(self, branch: str) -> dict | None:
        pr = next((p for p in self.prs.values() if p["head"] == branch), None)
        return {"number": pr["number"], "url": pr["url"]} if pr else None

    async def create_pr(self, base: str, head: str, title: str, body: str) -> dict:
        record(self.skipped, "create_pr", base=base, head=head, title=title, body=body)
        self.prs[1] = {"number": 1, "url": "replay://pr/1", "state": "OPEN", "isDraft": True, "body": body,
                       "head": head, "createdAt": now()}
        return {"number": 1, "url": "replay://pr/1"}

    async def pr(self, number: int) -> dict:
        return {k: self.prs[number][k] for k in ("number", "url", "state", "isDraft", "body", "createdAt")}

    async def edit_pr_body(self, number: int, body: str) -> None:
        record(self.skipped, "edit_pr_body", number=number, body=body)
        self.prs[number]["body"] = body

    async def comment_pr(self, number: int, body: str) -> None:
        record(self.skipped, "comment_pr", number=number, body=body)

    async def ready_pr(self, number: int) -> None:
        record(self.skipped, "ready_pr", number=number)
        self.prs[number]["isDraft"] = False

    async def merge_pr(self, number: int, method: str, head_sha: str) -> None:
        record(self.skipped, "merge_pr", number=number, method=method, head_sha=head_sha)

    async def close_pr(self, number: int) -> None:
        record(self.skipped, "close_pr", number=number)


class ReplayFactory(Factory):
    """A Factory whose jobs live in factory/replays/, start at `base_sha` and never push, merge or touch GitHub."""

    def __init__(self, config: Config, skipped: Path):
        config = Config({**config.data, "auto_merge": False}, config.paths)
        super().__init__(config, RecordingGitHub(config.paths.repo, skipped), watch=0)
        self.store = Store(config, root=config.paths.replays)
        self.skipped = skipped
        self.worktree_created = False

    def base_ref(self, job: dict) -> str:
        return job["base_sha"]

    def base_line(self, job: dict) -> str:
        return f"Base commit: {job['base_sha']} (use it wherever your instructions say origin/<base>)"

    async def _base_news(self, job: dict) -> str:
        return ""  # a replay judges the commit the original started from, and fetches nothing

    async def _update_checkout(self) -> None:
        return None  # nor does it fetch into or move the main checkout

    async def _fetch_base_quietly(self) -> None:
        return None

    async def _sync_base(self, job: dict) -> None:
        return None  # a replay stays on the commit the original started from

    async def _create_worktree(self, job: dict) -> None:
        await gitops.add_worktree_at(self.paths.repo, Path(job["worktree"]), job["branch"], job["base_sha"])
        self.worktree_created = True

    async def _push(self, job: dict) -> None:
        record(self.skipped, "push", branch=job["branch"])

    async def _delete_remote_branch(self, job: dict) -> None:
        record(self.skipped, "delete_remote_branch", branch=job["branch"])

    async def _merge(self, job: dict) -> None:
        raise Refused("a replay never merges")

    async def _existing_issues(self, job: dict, run: dict) -> list[dict] | None:
        return []  # a replay records no follow-ups, so it has nothing to check them against

    def _existing_work(self, issues: list[dict] | None) -> str:
        return ""

    def _record_follow_ups(self, job: dict, run: dict, role: str, items: list, issues: list[dict] | None) -> None:
        pass  # a replay's suggestions would repeat the original's; nothing to file

    async def _cleanup(self, job: dict) -> None:
        if self.worktree_created:
            await super()._cleanup(job)


@dataclass
class ReplayResult:
    folder: Path
    job: dict
    report: str
    exit_code: int


async def check(config: Config, job_id: str) -> dict:
    """The original job, if it can be replayed exactly; else Refused with the reason."""
    folder = config.paths.job_dir(job_id)
    if not (folder / "job.json").is_file():
        raise Refused(f"no job {job_id}")
    original = json.loads((folder / "job.json").read_text())
    sha = original.get("base_sha")
    if not sha:
        raise Refused(f"{job_id} has no base_sha: it predates base_sha recording or never created a worktree, "
                      "so it can't be replayed exactly")
    if not (folder / "issue.md").is_file():
        raise Refused(f"{job_id} has no issue.md to replay")
    if not await gitops.has_commit(config.paths.repo, sha):
        raise Refused(f"commit {sha} isn't in this repository; fetch it first")
    if problems := Sandbox(config).problems():
        raise Refused("agents run sandboxed, but:\n" + "\n".join(f"  - {p}" for p in problems))
    return original


def next_number(replays: Path, job_id: str) -> int:
    pattern = re.compile(re.escape(job_id) + r"-(\d+)")
    taken = [int(m.group(1)) for p in replays.iterdir() if (m := pattern.fullmatch(p.name))] \
        if replays.exists() else []
    return max(taken, default=0) + 1


async def run_replay(config: Config, job_id: str) -> ReplayResult:
    original = await check(config, job_id)
    original_dir = config.paths.job_dir(job_id)
    replay_id = f"{job_id}-{next_number(config.paths.replays, job_id)}"
    folder = config.paths.replays / replay_id
    folder.mkdir(parents=True)
    shutil.copyfile(original_dir / "issue.md", folder / "issue.md")
    factory = ReplayFactory(config, folder / "skipped.jsonl")
    job = blank_job(factory.config, replay_id, original["number"],
                    {k: original[k] for k in ("issue", "title", "issue_url")},
                    f"factory-replay/{replay_id}", str(config.paths.worktrees / f"replay-{replay_id}"))
    job.update(base=original["base"], base_sha=original["base_sha"], replay_of=job_id)
    factory.save(job)
    factory.note(job, f"replaying {job_id} from {original['base_sha'][:12]}")
    try:
        await factory._drive(replay_id)
    finally:
        await factory._cleanup(job)
        text = report(original, original_dir, job, folder)
        (folder / "report.md").write_text(text)
    return ReplayResult(folder, job, text, 1 if job.get("error") else 0)


# ---- the report --------------------------------------------------------------------


def _first_summary_bullet(decision: str) -> str | None:
    _, _, rest = decision.partition("## Summary\n")
    return next((line[2:].strip() for line in rest.splitlines() if line.startswith("- ")), None)


def outcome(job: dict, folder: Path) -> str:
    decision = folder / "decision.md"
    if job.get("error"):
        return f"error in {job['stage']}: {job['error'].strip().splitlines()[0][:100]}"
    if job["stage"] == "cancelled":
        return f"cancelled during {job.get('resume_stage')}"
    approved = any(r["step"] == "approve" and r["status"] == "ok" for r in job["runs"])
    if approved and decision.exists():
        return decision.read_text().split("\n", 1)[0].strip()
    text = f"stopped at {job['stage']}"
    if decision.exists() and (bullet := _first_summary_bullet(decision.read_text())):
        text += f": {bullet}"
    return text


def _reviews(folder: Path) -> dict[tuple[int, str], str]:
    out = {}
    for path in folder.glob("round-*/review-*.md"):
        r = path.parent.name.removeprefix("round-")
        if r.isdigit():
            out[(int(r), path.stem.removeprefix("review-"))] = verdict_of(path) or DASH
    return out


def _column(job: dict, folder: Path, reviews: list[tuple[int, str]]) -> list[str]:
    intake = job.get("intake") or {}
    agents = [r for r in job["runs"] if r.get("kind") == "agent"]
    turns = [r["turns"] for r in agents if "turns" in r]
    t = costs.totals(job)
    verdicts = _reviews(folder)
    return [
        intake.get("decision") or DASH,
        intake.get("risk") or DASH,
        str(job["round"]) if job.get("round") is not None else DASH,
        *(verdicts.get(key, DASH) for key in reviews),
        outcome(job, folder),
        job.get("stage") or DASH,
        str(len(agents)),
        str(sum(turns)) if turns else DASH,
        f"{sum(t[k] for k in costs.FIELDS):,}",
        costs._usd(t["cost_usd"]),
    ]


def report(original: dict, original_dir: Path, replay: dict, replay_dir: Path) -> str:
    """report.md: the original and the replay side by side. The original's values come from its folder only."""
    reviews = sorted(set(_reviews(original_dir)) | set(_reviews(replay_dir)))
    labels = ["Intake decision", "Risk", "Rounds used",
              *(f"Round {r} review: {name}" for r, name in reviews),
              "Outcome", "Final stage", "Agent runs", "Turns", "Tokens", "Cost"]
    left, right = _column(original, original_dir, reviews), _column(replay, replay_dir, reviews)

    def cell(text: str) -> str:
        return text.replace("|", "\\|")

    rel = replay_dir.relative_to(replay_dir.parents[2])
    lines = [
        f"# Replay of {original['id']}",
        "",
        f"From base commit `{replay['base_sha']}` · folder `{rel}` · outcome: {right[labels.index('Outcome')]}",
        "",
        f"|  | Original ({original['id']}) | Replay ({replay['id']}) |",
        "|---|---|---|",
        *(f"| {label} | {cell(a)} | {cell(b)} |" for label, a, b in zip(labels, left, right)),
    ]
    return "\n".join(lines) + "\n"
