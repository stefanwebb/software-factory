"""What stands between an agent's change and a merge, and how the gate has gone, for the Tests view.

    checks    the main checkout's factory/checks.sh, its commands and checks_timeout
    paths     protected, forbidden and escalate path patterns
    reviewers which reviewers (and models) each risk level and surface gets
    merge     what happens after approval
    history   one entry per round-N/checks.md or merge-checks.md, newest first, with the kept JUnit
              report (checks-report.xml / merge-checks-report.xml) parsed when there is one
    summary   runs, pass rate, median duration and the jobs that failed most
    reviews   per reviewer: reviews written, passed, asked for changes and invalid, sorted by name

Pure functions over the config and the job folders: nothing here writes a file or changes a job.
"""

from __future__ import annotations

import datetime
import re
import statistics
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import ConfigError, _check_patterns
from .gate import REPORT_MAX_BYTES

ROUND = re.compile(r"round-(\d+)")
REVIEW = re.compile(r"review-(.+)\.md")
EXIT = re.compile(r"^Exit (-?\d+) in (\d+)s", re.M)
GATE_FILES = (("merge-checks", "merge"), ("checks", "build"))
MOST_FAILED = 5
MAX_LISTED = 50
MAX_MESSAGE = 300
MAX_NAME = 200
UNSAFE_XML = re.compile(rb"<!(DOCTYPE|ENTITY)", re.I)


def checks_info(config: Any) -> dict:
    """The main checkout's checks.sh: its text, its commands (non-blank, non-comment lines) and the timeout."""
    path = config.paths.checks
    present = path.is_file()
    text = None
    if present:
        try:
            text = path.read_text(errors="replace")
        except OSError:
            text = None
    commands = [s for s in (line.strip() for line in (text or "").splitlines()) if s and not s.startswith("#")]
    return {"path": "factory/checks.sh", "present": present, "text": text, "commands": commands,
            "timeout": config.data.get("checks_timeout")}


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
    """After approval. Merging through the factory always syncs with the base and re-runs the gate."""
    return {"auto_merge": bool(config.data.get("auto_merge")), "merge_method": config.data.get("merge_method"),
            "gate_on_merge": True}


def parse_gate(md_text: str) -> tuple[str | None, int | None, int | None]:
    """(verdict, exit code, seconds) from a gate.py checks.md; None for anything it doesn't say."""
    lines = md_text.splitlines()
    first = lines[0].strip() if lines else ""
    verdict = {"GATE: PASS": "PASS", "GATE: FAIL": "FAIL"}.get(first)
    m = EXIT.search(md_text)
    return verdict, int(m.group(1)) if m else None, int(m.group(2)) if m else None


def _message(el: ET.Element) -> str:
    text = el.get("message") or next((s.strip() for s in (el.text or "").splitlines() if s.strip()), "")
    return text if len(text) <= MAX_MESSAGE else text[:MAX_MESSAGE] + "…"


def parse_junit(data: bytes) -> dict:
    """Counts and the first MAX_LISTED failing tests of a JUnit XML report, or {"unreadable": True}.

    The report comes from the branch's own tests: anything with a DOCTYPE or ENTITY, too big or not JUnit is
    unreadable, and the counts come from the testcases rather than the suites' attributes.
    """
    try:
        # Only UTF-8 (or ASCII): a UTF-16 or UTF-32 document could hide a DOCTYPE from the byte search.
        if len(data) > REPORT_MAX_BYTES or not data.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<") \
                or UNSAFE_XML.search(data):
            return {"unreadable": True}
        root = ET.fromstring(data)
        if root.tag not in ("testsuites", "testsuite"):
            return {"unreadable": True}
        total = failed = errored = skipped = 0
        failures = []
        for case in root.iter("testcase"):
            total += 1
            error, failure = case.find("error"), case.find("failure")
            el = error if error is not None else failure
            if el is None:
                skipped += case.find("skipped") is not None
                continue
            kind = "error" if error is not None else "failure"
            if kind == "error":
                errored += 1
            else:
                failed += 1
            if len(failures) < MAX_LISTED:
                failures.append({"kind": kind, "classname": (case.get("classname") or "")[:MAX_NAME],
                                 "name": (case.get("name") or "")[:MAX_NAME], "message": _message(el)})
        return {"unreadable": False, "total": total, "failed": failed, "errored": errored, "skipped": skipped,
                "failures": failures, "more": failed + errored - len(failures)}
    except Exception:  # noqa: BLE001 - an untrusted report must never break the Tests view
        return {"unreadable": True}


def _report(path: Path) -> dict | None:
    """parse_junit of a kept report, None when there isn't one."""
    try:
        if not path.is_file():
            return None
        with path.open("rb") as f:
            return parse_junit(f.read(REPORT_MAX_BYTES + 1))
    except OSError:
        return {"unreadable": True}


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
    """One entry per gate file in the jobs' round folders, newest first."""
    out = []
    for job in jobs:
        try:
            rounds = [(int(m.group(1)), d) for d in job_dir(job).iterdir()
                      if d.is_dir() and (m := ROUND.fullmatch(d.name))]
        except OSError:
            continue
        for n, d in rounds:
            for name, kind in GATE_FILES:
                md = d / f"{name}.md"
                try:
                    if not md.is_file():
                        continue
                    at = _stamp(md.stat().st_mtime)
                except OSError:
                    continue
                try:
                    verdict, code, seconds = parse_gate(md.read_text(errors="replace"))
                except OSError:
                    verdict, code, seconds = None, None, None
                log = d / f"{name}.log"
                out.append({"job": job.get("id"), "issue": job.get("issue"), "title": job.get("title"), "round": n,
                            "kind": kind, "verdict": verdict, "exit": code, "seconds": seconds, "at": at,
                            "md": f"{d.name}/{name}.md", "log": f"{d.name}/{name}.log" if log.is_file() else None,
                            "report": _report(d / f"{name}-report.xml")})
    out.sort(key=lambda e: (e["at"], str(e["job"]), e["round"], e["kind"] == "merge"), reverse=True)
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
