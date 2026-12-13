from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi.testclient import TestClient

from software_factory import roles, verifications
from software_factory.server import create_app

WORKFLOW = """# The checks.
name: "CI"
on:
  pull_request:
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: ruff check .
  tests-core:  # the fast ones
    runs-on: ubuntu-latest
    steps:
      - run: pytest -q
env:
  not-a-job:
    x: 1
"""


def write_job(repo: Path, job_id: str, issue: int, title: str) -> Path:
    folder = repo / "factory" / "jobs" / job_id
    folder.mkdir(parents=True)
    (folder / "job.json").write_text(json.dumps({"id": job_id, "issue": issue, "title": title, "stage": "approved",
                                                 "round": 1, "pr": 1, "runs": [], "error": None},
                                                indent=2) + "\n")
    return folder


def write_ci(folder: Path, k: int, verdict: str, seconds: int, mtime: int, log: bool = False) -> None:
    """A round's ci-<k>.md as the merge step writes it, with a fixed modification time."""
    folder.mkdir(parents=True, exist_ok=True)
    state = "fail" if verdict == "FAIL" else "pending" if verdict == "TIMEOUT" else "pass"
    checks = [] if verdict == "NONE" else [{"name": "CI / tests", "state": state, "url": "https://x/actions/runs/1/job/2"}]
    md = folder / f"ci-{k}.md"
    md.write_text(roles.ci_md(verdict, "abc1234def", checks, seconds, f"ci-{k}-failed.log" if log else None))
    os.utime(md, (mtime, mtime))
    if log:
        (folder / f"ci-{k}-failed.log").write_text("boom\n")


def write_gate(folder: Path, name: str, verdict: str, code: int, seconds: int, mtime: int, log: bool = True) -> None:
    """A gate file as the factory wrote them when it ran the checks itself, with a fixed modification time."""
    folder.mkdir(parents=True, exist_ok=True)
    md = folder / f"{name}.md"
    md.write_text(f"GATE: {verdict}\nCOMMIT: abc1234\n\n## Summary\n- checks.sh ran\n\n## checks.sh\n"
                  f"Exit {code} in {seconds}s. Last 80 lines of {name}.log:\n\n```\nok\n```\n")
    os.utime(md, (mtime, mtime))
    if log:
        (folder / f"{name}.log").write_text("ok\n")


def write_review(folder: Path, reviewer: str, first_line: str) -> None:
    """A review file in roles.review_md's shape, with the given first line."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"review-{reviewer}.md").write_text(f"{first_line}\n\n## Summary\n- looked\n")


def get_tests(f) -> dict:
    with TestClient(create_app(f), base_url="http://localhost:8765") as client:
        r = client.get("/api/repos/repo/tests")
    assert r.status_code == 200
    return r.json()


def test_parse_ci_reads_what_the_merge_step_writes():
    checks = [{"name": "CI / lint", "state": "pass", "url": None},
              {"name": "CI / tests", "state": "fail", "url": "https://github.com/a/b/actions/runs/7/job/2"},
              {"name": "CI / docs", "state": "skip", "url": None}]
    text = roles.ci_md("FAIL", "0123456789abcdef", checks, 93, "ci-2-failed.log")
    assert text.splitlines()[:2] == ["CI: FAIL", "COMMIT: 0123456789abcdef"]
    assert "- 3 checks on 0123456 after 93s: 1 passed, 1 failed, 1 skipped" in text
    # failed checks come first, and the log is named
    assert text.index("- fail: `CI / tests` https://github.com/a/b/actions/runs/7/job/2") < text.index("- pass: `CI / lint`")
    assert "ci-2-failed.log" in text
    assert verifications.parse_ci(text) == ("FAIL", 93)
    none = roles.ci_md("NONE", "0123456789abcdef", [], 120, None)
    assert "No check was reported for 0123456 after 120s" in none and "## Checks\nNone." in none
    assert verifications.parse_ci(none) == ("NONE", 120)
    assert verifications.parse_ci(roles.ci_md("TIMEOUT", "0" * 40, checks[:1], 1800, None)) == ("TIMEOUT", 1800)
    assert verifications.parse_ci("") == (None, None) and verifications.parse_ci("CI: MAYBE\n") == (None, None)
    assert verifications.parse_ci("garbage\nCI: PASS\n") == (None, None)


def test_workflow_jobs_are_read_by_indentation():
    assert verifications.workflow_jobs(WORKFLOW) == ["lint", "tests-core"]
    assert verifications.workflow_jobs("name: x\n") == [] and verifications.workflow_jobs("") == []


def test_parse_gate_reads_gate_py_format():
    text = ("GATE: FAIL\nCOMMIT: 0123456789abcdef\n\n## Summary\n- checks.sh failed with exit 2 in 7s\n\n"
            "## checks.sh\nExit 2 in 7s. Last 80 lines of checks.log:\n\n```\nboom\n```\n")
    assert verifications.parse_gate(text) == ("FAIL", 2, 7)
    assert verifications.parse_gate("GATE: PASS\n\nExit -15 in 1800s.\n") == ("PASS", -15, 1800)
    assert verifications.parse_gate("") == (None, None, None)
    assert verifications.parse_gate("garbage\nGATE: PASS\n") == (None, None, None)


def test_parse_review_reads_verdict_line():
    assert verifications.parse_review("VERDICT: PASS\n\n## Summary\n") == "PASS"
    assert verifications.parse_review("  VERDICT: CHANGES  \nmore\n") == "CHANGES"
    assert verifications.parse_review("VERDICT:PASS") == "PASS"
    assert verifications.parse_review("garbage\n") is None
    assert verifications.parse_review("") is None
    assert verifications.parse_review("VERDICT: MAYBE\n") is None
    assert verifications.parse_review("verdict: pass\n") is None
    assert verifications.parse_review("\nVERDICT: PASS\n") is None


def test_tests_endpoint_reports_review_history(sandbox):
    one = write_job(sandbox.repo, "001-one", 7, "First thing")
    write_review(one / "round-1", "code", "VERDICT: CHANGES")
    write_review(one / "round-1", "ux", "VERDICT: PASS")
    write_review(one / "round-2", "code", "VERDICT: PASS")
    write_review(one / "round-2", "ux", "VERDICT: PASS")
    two = write_job(sandbox.repo, "002-two", 8, "Second thing")
    write_review(two / "round-1", "security", "VERDICT: CHANGES")
    write_review(two / "round-1", "code", "garbage")
    write_review(two / "round-2", "security", "VERDICT: CHANGES")
    write_review(two / "round-2", "code", "VERDICT: MAYBE")
    (two / "round-2" / "review-ux.md").write_text("")

    assert get_tests(sandbox.factory())["reviews"] == [
        {"reviewer": "code", "reviews": 4, "passed": 1, "changes": 1, "invalid": 2},
        {"reviewer": "security", "reviews": 2, "passed": 0, "changes": 2, "invalid": 0},
        {"reviewer": "ux", "reviews": 3, "passed": 2, "changes": 0, "invalid": 1},
    ]


def test_tests_endpoint_reports_setup_and_history(sandbox):
    one = write_job(sandbox.repo, "001-one", 7, "First thing")
    write_ci(one / "round-1", 1, "FAIL", 3, 1_700_000_000, log=True)
    write_ci(one / "round-1", 2, "PASS", 5, 1_700_000_100)
    write_review(one / "round-1", "code", "VERDICT: CHANGES")
    write_review(one / "round-2", "code", "VERDICT: PASS")
    two = write_job(sandbox.repo, "002-two", 8, "Second thing")
    write_gate(two / "round-1", "merge-checks", "PASS", 0, 9, 1_700_000_200, log=False)  # from before the PR checks
    (two / "round-x").mkdir()  # not a round folder
    write_ci(two / "round-x", 1, "FAIL", 1, 1_700_000_300)
    workflows = sandbox.repo / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(WORKFLOW)
    (workflows / "release.yaml").write_text("on: push\njobs:\n  publish:\n    steps: []\n")
    (workflows / "notes.txt").write_text("not a workflow\n")
    f = sandbox.factory()
    before = {p: p.read_bytes() for p in (sandbox.repo / "factory" / "jobs").rglob("*") if p.is_file()}

    data = get_tests(f)

    assert data["checks"] == {"required": True, "timeout": 10, "none_after": 0.2, "error": None, "workflows": [
        {"path": ".github/workflows/ci.yml", "name": "CI", "jobs": ["lint", "tests-core"]},
        {"path": ".github/workflows/release.yaml", "name": "release.yaml", "jobs": ["publish"]}]}
    assert data["paths"] == {
        "protected": {"patterns": f.config["protected_paths"], "error": None},
        "forbidden": {"patterns": f.config.forbidden_paths, "error": None},
        "escalate": {"patterns": f.config.escalate_paths, "error": None},
    }
    assert data["reviewers"]["risk"] == {"error": None, "entries": [
        {"name": "low", "reviewers": [{"reviewer": "code", "model": "haiku"}]},
        {"name": "medium", "reviewers": [{"reviewer": "code", "model": "sonnet"}]},
        {"name": "high", "reviewers": [{"reviewer": "code", "model": "sonnet"}]}]}
    assert data["reviewers"]["surface"]["error"] is None
    assert data["reviewers"]["surface"]["entries"][0] == {
        "name": "ui", "reviewers": [{"reviewer": "ux", "model": "sonnet"}, {"reviewer": "ui", "model": "haiku"}]}
    assert data["merge"] == {"auto_merge": False, "merge_method": f.config["merge_method"], "fix_attempts": 2,
                             "merger": "haiku"}

    assert data["history"] == [
        {"job": "002-two", "issue": 8, "title": "Second thing", "round": 1, "kind": "merge", "k": 0, "verdict": "PASS",
         "exit": 0, "seconds": 9, "at": "2023-11-14T22:16:40Z", "md": "round-1/merge-checks.md", "log": None},
        {"job": "001-one", "issue": 7, "title": "First thing", "round": 1, "kind": "ci", "k": 2, "verdict": "PASS",
         "exit": None, "seconds": 5, "at": "2023-11-14T22:15:00Z", "md": "round-1/ci-2.md", "log": None},
        {"job": "001-one", "issue": 7, "title": "First thing", "round": 1, "kind": "ci", "k": 1, "verdict": "FAIL",
         "exit": None, "seconds": 3, "at": "2023-11-14T22:13:20Z", "md": "round-1/ci-1.md",
         "log": "round-1/ci-1-failed.log"},
    ]
    assert data["summary"] == {"runs": 3, "passed": 2, "failed": 1, "pass_rate": 0.6667, "median_seconds": 5,
                               "most_failed": [{"job": "001-one", "issue": 7, "title": "First thing", "failed": 1}]}
    assert data["reviews"] == [{"reviewer": "code", "reviews": 2, "passed": 1, "changes": 1, "invalid": 0}]
    # Read-only: nothing in the job folders changed.
    assert {p: p.read_bytes() for p in (sandbox.repo / "factory" / "jobs").rglob("*") if p.is_file()} == before


def test_tests_endpoint_orders_ties_by_job_round_and_kind(sandbox):
    one = write_job(sandbox.repo, "001-one", 1, "a")
    two = write_job(sandbox.repo, "002-two", 2, "b")
    for folder in (one / "round-1", one / "round-2", two / "round-1"):
        write_ci(folder, 1, "PASS", 1, 1_700_000_000)
    write_ci(one / "round-2", 2, "NONE", 1, 1_700_000_000)
    write_ci(one / "round-2", 10, "TIMEOUT", 1, 1_700_000_000)
    data = get_tests(sandbox.factory())
    assert [(e["job"], e["round"], e["k"], e["verdict"]) for e in data["history"]] == [
        ("002-two", 1, 1, "PASS"), ("001-one", 2, 10, "TIMEOUT"), ("001-one", 2, 2, "NONE"), ("001-one", 2, 1, "PASS"),
        ("001-one", 1, 1, "PASS")]
    # Looks that ended without a verdict on the code count as runs, but neither as passed nor failed.
    assert (data["summary"]["runs"], data["summary"]["passed"], data["summary"]["failed"]) == (5, 3, 0)
    assert data["summary"]["pass_rate"] == 1.0


def test_tests_endpoint_empty_repo(sandbox):
    data = get_tests(sandbox.factory())
    assert data["checks"] == {"required": True, "timeout": 10, "none_after": 0.2, "error": None, "workflows": []}
    assert data["history"] == []
    assert data["summary"] == {"runs": 0, "passed": 0, "failed": 0, "pass_rate": None, "median_seconds": None,
                               "most_failed": []}
    assert data["reviews"] == []
    assert set(data) == {"checks", "paths", "reviewers", "merge", "history", "summary", "reviews"}


def test_tests_endpoint_unknown_repo_is_404(sandbox):
    with TestClient(create_app(sandbox.factory()), base_url="http://localhost:8765") as client:
        assert client.get("/api/repos/nope/tests").status_code == 404


def test_tests_endpoint_tolerates_bad_files_and_config(sandbox):
    job = write_job(sandbox.repo, "001-bad", 3, "Bad files")
    (job / "round-1").mkdir()
    (job / "round-1" / "ci-1.md").write_bytes(b"\xff\xfenot a ci file\n")
    (job / "round-1" / "ci-x.md").write_text("CI: PASS\n")
    (job / "round-1" / "ci-2.md").mkdir()
    (job / "round-2").mkdir()
    (job / "round-2" / "ci-1-failed.log").write_text("only a log\n")
    (job / "round-3").write_text("a file, not a folder\n")
    (job / "round-1" / "review-code.md").write_bytes(b"\xff\xfeVERDICT: PASS\n")
    (job / "round-1" / "review-code.log").write_text("VERDICT: PASS\n")
    (job / "round-1" / "review-.md").write_text("VERDICT: PASS\n")
    (job / "round-1" / "review-ux.md").mkdir()
    (job / "round-x").mkdir()
    write_review(job / "round-x", "code", "VERDICT: PASS")
    f = sandbox.factory()
    gone = write_job(sandbox.repo, "002-gone", 4, "Folder removed")
    f.store.jobs["002-gone"] = json.loads((gone / "job.json").read_text())
    (gone / "job.json").unlink()
    gone.rmdir()
    f.config.data["escalate_paths"] = "oops"
    f.config.data["routing"] = {"low": "x"}
    f.config.data["ci"] = {"timeout": "soon"}
    f.config.data["merge"] = {"fix_attempts": -1}
    (sandbox.repo / ".github" / "workflows" / "broken.yml").mkdir(parents=True)

    data = get_tests(f)

    assert data["paths"]["escalate"]["patterns"] is None and "escalate_paths" in data["paths"]["escalate"]["error"]
    assert data["paths"]["protected"]["error"] is None and data["paths"]["forbidden"]["error"] is None
    assert data["reviewers"]["risk"]["entries"] == [] and "[routing]" in data["reviewers"]["risk"]["error"]
    assert data["reviewers"]["surface"]["error"] is None
    assert data["checks"]["workflows"] == [] and "[ci] timeout" in data["checks"]["error"]
    assert data["checks"]["required"] is None and data["merge"]["fix_attempts"] is None
    assert [(e["job"], e["round"], e["verdict"], e["exit"], e["seconds"]) for e in data["history"]] == [
        ("001-bad", 1, None, None, None)]
    assert data["summary"]["runs"] == 1 and data["summary"]["pass_rate"] is None
    assert data["summary"]["median_seconds"] is None
    assert data["reviews"] == [{"reviewer": "code", "reviews": 1, "passed": 0, "changes": 0, "invalid": 1}]
