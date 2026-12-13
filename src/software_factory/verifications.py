"""What stands between an agent's change and a merge, and how the PR checks have gone, for the Tests view.

    checks    the [ci] settings and the main checkout's GitHub Actions workflows with their jobs
    paths     protected, forbidden and escalate path patterns
    reviewers which reviewers (and models) each risk level and surface gets
    merge     what happens after approval
    history   one entry per round-N/ci-<k>.md (and per checks.md or merge-checks.md of jobs from when the
              factory ran the checks itself), newest first
    summary   runs, pass rate, median duration and the jobs that failed most
    reviews   per reviewer: reviews written, passed, asked for changes and invalid, sorted by name

Pure functions over the config and the job folders: nothing here writes a file or changes a job.
"""

from __future__ import annotations

import datetime
import re
import statistics
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import ConfigError, _check_patterns

ROUND = re.compile(r"round-(\d+)")
REVIEW = re.compile(r"review-(.+)\.md")
EXIT = re.compile(r"^Exit (-?\d+) in (\d+)s", re.M)
CI_FILE = re.compile(r"ci-(\d+)\.md")
CI_SECONDS = re.compile(r"after (\d+)s")
CI_VERDICTS = ("PASS", "FAIL", "NONE", "TIMEOUT")
GATE_FILES = (("merge-checks", "merge"), ("checks", "build"))  # written before the checks moved to the PR
WORKFLOW_NAME = re.compile(r"^name:\s*(.+?)\s*$", re.M)
WORKFLOW_JOB = re.compile(r"^  ([A-Za-z0-9_-]+):\s*(?:#.*)?$")
MOST_FAILED = 5


def workflow_jobs(text: str) -> list[str]:
    """The job ids under a workflow's top-level `jobs:` (read by indentation; this isn't a YAML parser)."""
    jobs, inside = [], False
    for line in text.splitlines():
        if line and not line[0].isspace() and not line.startswith("#"):
            inside = line.split("#", 1)[0].strip() == "jobs:"
        elif inside and (m := WORKFLOW_JOB.match(line)):
            jobs.append(m.group(1))
    return jobs


def checks_info(config: Any) -> dict:
    """How the repo's checks run: the [ci] settings, and the main checkout's workflows with their jobs."""
    try:
        ci, error = config.ci, None
    except ConfigError as e:
        ci, error = {}, str(e)
    workflows = []
    folder = config.paths.workflows
    try:
        files = sorted(p for p in folder.glob("*.y*ml") if p.is_file()) if folder.is_dir() else []
    except OSError:
        files = []
    for path in files:
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        name = WORKFLOW_NAME.search(text)
        workflows.append({"path": f".github/workflows/{path.name}",
                          "name": name.group(1).strip("\"'") if name else path.name, "jobs": workflow_jobs(text)})
    return {"required": ci.get("required"), "timeout": ci.get("timeout"), "none_after": ci.get("none_after"),
            "error": error, "workflows": workflows}


def _patterns(get: Callable[[], list[str]]) -> dict:
    try:
        return {"patterns": list(get()), "error": None}
    except ConfigError as e:
        return {"patterns": None, "error": str(e)}


def path_rules(config: Any) -> dict:
    """Each path list, or the reason it isn't a valid one."""
    return {
        "protected": _patterns(lambda: _check_patterns("protected_paths", config.data.get("protected_paths", []))),
        "forbidden": _patterns(lambda: config.forbidden_paths),
        "escalate": _patterns(lambda: config.escalate_paths),
    }


def _table(config: Any, name: str) -> dict:
    try:
        table = config.data.get(name, {})
        if not isinstance(table, dict):
            raise TypeError
        entries = []
        for key, reviewers in table.items():
            if not isinstance(key, str) or not isinstance(reviewers, dict) or not all(
                    isinstance(r, str) and isinstance(m, str) for r, m in reviewers.items()):
                raise TypeError
            entries.append({"name": key, "reviewers": [{"reviewer": r, "model": m} for r, m in reviewers.items()]})
        return {"entries": entries, "error": None}
    except (ConfigError, TypeError, AttributeError, KeyError):
        return {"entries": [], "error": f"[{name}] must be a table of tables mapping reviewer names to models"}


def reviewer_table(config: Any) -> dict:
    """The reviewers each risk level ([routing]) and each surface ([surface_reviewers]) gets."""
    return {"risk": _table(config, "routing"), "surface": _table(config, "surface_reviewers")}


def merge_info(config: Any) -> dict:
    """After approval: jobs merge one at a time, each with the latest base merged in and its PR's checks passed."""
    try:
        fixes = config.merge_fix_attempts
    except ConfigError:
        fixes = None
    return {"auto_merge": bool(config.data.get("auto_merge")), "merge_method": config.data.get("merge_method"),
            "fix_attempts": fixes, "merger": config.data.get("models", {}).get("merger")}


def parse_ci(md_text: str) -> tuple[str | None, int | None]:
    """(verdict, seconds waited) from a round's ci-<k>.md; None for anything it doesn't say."""
    lines = md_text.splitlines()
    first = lines[0].strip() if lines else ""
    verdict = first.removeprefix("CI:").strip() if first.startswith("CI:") else None
    m = CI_SECONDS.search(md_text)
    return verdict if verdict in CI_VERDICTS else None, int(m.group(1)) if m else None


def parse_gate(md_text: str) -> tuple[str | None, int | None, int | None]:
    """(verdict, exit code, seconds) from a gate.py checks.md; None for anything it doesn't say."""
    lines = md_text.splitlines()
    first = lines[0].strip() if lines else ""
    verdict = {"GATE: PASS": "PASS", "GATE: FAIL": "FAIL"}.get(first)
    m = EXIT.search(md_text)
    return verdict, int(m.group(1)) if m else None, int(m.group(2)) if m else None


def parse_review(text: str) -> str | None:
    """"PASS" or "CHANGES" from a review's VERDICT: first line; None for anything else."""
    lines = text.splitlines()
    first = lines[0].strip() if lines else ""
    if not first.startswith("VERDICT:"):
        return None
    verdict = first[len("VERDICT:"):].strip()
    return verdict if verdict in ("PASS", "CHANGES") else None


def _stamp(mtime: float) -> str:
    return datetime.datetime.fromtimestamp(mtime, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def gate_history(jobs: Iterable[dict], job_dir: Callable[[dict], Path]) -> list[dict]:
    """One entry per look at a PR's checks (kind "ci") in the jobs' round folders, newest first.

    Jobs from when the factory ran the checks itself add their gate files (kinds "build" and "merge")."""
    out = []
    for job in jobs:
        try:
            rounds = [(int(m.group(1)), d) for d in job_dir(job).iterdir()
                      if d.is_dir() and (m := ROUND.fullmatch(d.name))]
        except OSError:
            continue
        for n, d in rounds:
            try:
                names = [(f"ci-{m.group(1)}", "ci", int(m.group(1))) for p in d.iterdir()
                         if (m := CI_FILE.fullmatch(p.name))]
            except OSError:
                names = []
            for name, kind, k in [*names, *((name, kind, 0) for name, kind in GATE_FILES)]:
                md = d / f"{name}.md"
                try:
                    if not md.is_file():
                        continue
                    at = _stamp(md.stat().st_mtime)
                except OSError:
                    continue
                verdict, code, seconds = None, None, None
                try:
                    text = md.read_text(errors="replace")
                    if kind == "ci":
                        verdict, seconds = parse_ci(text)
                    else:
                        verdict, code, seconds = parse_gate(text)
                except OSError:
                    pass
                log = d / (f"{name}-failed.log" if kind == "ci" else f"{name}.log")
                out.append({"job": job.get("id"), "issue": job.get("issue"), "title": job.get("title"), "round": n,
                            "kind": kind, "k": k, "verdict": verdict, "exit": code, "seconds": seconds, "at": at,
                            "md": f"{d.name}/{name}.md", "log": f"{d.name}/{log.name}" if log.is_file() else None})
    out.sort(key=lambda e: (e["at"], str(e["job"]), e["round"], e["k"], e["kind"] == "merge"), reverse=True)
    return out


def review_history(jobs: Iterable[dict], job_dir: Callable[[dict], Path]) -> list[dict]:
    """Per reviewer, the verdicts of every round-N/review-<reviewer>.md in the jobs' folders, sorted by name."""
    counts: dict[str, dict] = {}
    for job in jobs:
        try:
            rounds = [d for d in job_dir(job).iterdir() if d.is_dir() and ROUND.fullmatch(d.name)]
        except OSError:
            continue
        for d in rounds:
            try:
                files = [(m.group(1), p) for p in d.iterdir() if (m := REVIEW.fullmatch(p.name))]
            except OSError:
                continue
            for reviewer, path in files:
                try:
                    if not path.is_file():
                        continue
                    verdict = parse_review(path.read_text(errors="replace"))
                except OSError:
                    continue
                e = counts.setdefault(reviewer, {"reviewer": reviewer, "reviews": 0, "passed": 0, "changes": 0,
                                                 "invalid": 0})
                e["reviews"] += 1
                e[{"PASS": "passed", "CHANGES": "changes"}.get(verdict, "invalid")] += 1
    return sorted(counts.values(), key=lambda e: e["reviewer"])


def summarise(history: list[dict]) -> dict:
    """Counts, pass rate, median duration and the jobs that failed most."""
    passed = sum(e["verdict"] == "PASS" for e in history)
    failed = sum(e["verdict"] == "FAIL" for e in history)
    seconds = [e["seconds"] for e in history if e["seconds"] is not None]
    jobs: dict[str, dict] = {}
    for e in history:
        if e["verdict"] == "FAIL":
            j = jobs.setdefault(e["job"], {"job": e["job"], "issue": e["issue"], "title": e["title"], "failed": 0})
            j["failed"] += 1
    return {
        "runs": len(history), "passed": passed, "failed": failed,
        "pass_rate": round(passed / (passed + failed), 4) if passed + failed else None,
        "median_seconds": statistics.median(seconds) if seconds else None,
        "most_failed": sorted(jobs.values(), key=lambda j: (-j["failed"], str(j["job"])))[:MOST_FAILED],
    }


def report(config: Any, jobs: Iterable[dict], job_dir: Callable[[dict], Path]) -> dict:
    """Everything the Tests view shows."""
    jobs = list(jobs)
    history = gate_history(jobs, job_dir)
    return {"checks": checks_info(config), "paths": path_rules(config), "reviewers": reviewer_table(config),
            "merge": merge_info(config), "history": history, "summary": summarise(history),
            "reviews": review_history(jobs, job_dir)}
