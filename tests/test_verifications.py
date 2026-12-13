from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi.testclient import TestClient

from conftest import CHECKS
from software_factory import verifications
from software_factory.server import create_app

COMMANDS = ["set -euo pipefail", "test -f feature.txt", "! grep -q bad feature.txt"]


def write_job(repo: Path, job_id: str, issue: int, title: str) -> Path:
    folder = repo / "factory" / "jobs" / job_id
    folder.mkdir(parents=True)
    (folder / "job.json").write_text(json.dumps({"id": job_id, "issue": issue, "title": title, "stage": "approved",
                                                 "round": 1, "pr": 1, "runs": [], "error": None},
                                                indent=2) + "\n")
    return folder


def write_gate(folder: Path, name: str, verdict: str, code: int, seconds: int, mtime: int, log: bool = True) -> None:
    """A gate file in gate.py's format, with a fixed modification time."""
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
    write_gate(one / "round-1", "checks", "FAIL", 1, 3, 1_700_000_000)
    write_gate(one / "round-2", "checks", "PASS", 0, 5, 1_700_000_100)
    write_review(one / "round-1", "code", "VERDICT: CHANGES")
    write_review(one / "round-2", "code", "VERDICT: PASS")
    two = write_job(sandbox.repo, "002-two", 8, "Second thing")
    write_gate(two / "round-1", "merge-checks", "PASS", 0, 9, 1_700_000_200, log=False)
    (two / "round-x").mkdir()  # not a round folder
    write_gate(two / "round-x", "checks", "FAIL", 1, 1, 1_700_000_300)
    f = sandbox.factory()
    before = {p: p.read_bytes() for p in (sandbox.repo / "factory" / "jobs").rglob("*") if p.is_file()}

    data = get_tests(f)

    assert data["checks"] == {"path": "factory/checks.sh", "present": True, "text": CHECKS, "commands": COMMANDS,
                              "timeout": f.config["checks_timeout"]}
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
    assert data["merge"] == {"auto_merge": False, "merge_method": f.config["merge_method"], "gate_on_merge": True}

    assert data["history"] == [
        {"job": "002-two", "issue": 8, "title": "Second thing", "round": 1, "kind": "merge", "verdict": "PASS",
         "exit": 0, "seconds": 9, "at": "2023-11-14T22:16:40Z", "md": "round-1/merge-checks.md", "log": None,
         "report": None},
        {"job": "001-one", "issue": 7, "title": "First thing", "round": 2, "kind": "build", "verdict": "PASS",
         "exit": 0, "seconds": 5, "at": "2023-11-14T22:15:00Z", "md": "round-2/checks.md",
         "log": "round-2/checks.log", "report": None},
        {"job": "001-one", "issue": 7, "title": "First thing", "round": 1, "kind": "build", "verdict": "FAIL",
         "exit": 1, "seconds": 3, "at": "2023-11-14T22:13:20Z", "md": "round-1/checks.md",
         "log": "round-1/checks.log", "report": None},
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
        write_gate(folder, "checks", "PASS", 0, 1, 1_700_000_000)
    write_gate(one / "round-2", "merge-checks", "PASS", 0, 1, 1_700_000_000)
    history = get_tests(sandbox.factory())["history"]
    assert [(e["job"], e["round"], e["kind"]) for e in history] == [
        ("002-two", 1, "build"), ("001-one", 2, "merge"), ("001-one", 2, "build"), ("001-one", 1, "build")]


def test_tests_endpoint_empty_repo(sandbox):
    data = get_tests(sandbox.factory())
    assert data["checks"]["commands"] == COMMANDS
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
    (job / "round-1" / "checks.md").write_bytes(b"\xff\xfenot a gate file\n")
    (job / "round-2").mkdir()
    (job / "round-2" / "checks.log").write_text("only a log\n")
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

    data = get_tests(f)

    assert data["paths"]["escalate"]["patterns"] is None and "escalate_paths" in data["paths"]["escalate"]["error"]
    assert data["paths"]["protected"]["error"] is None and data["paths"]["forbidden"]["error"] is None
    assert data["reviewers"]["risk"]["entries"] == [] and "[routing]" in data["reviewers"]["risk"]["error"]
    assert data["reviewers"]["surface"]["error"] is None
    assert data["checks"]["present"] is True
    assert [(e["job"], e["round"], e["verdict"], e["exit"], e["seconds"]) for e in data["history"]] == [
        ("001-bad", 1, None, None, None)]
    assert data["summary"]["runs"] == 1 and data["summary"]["pass_rate"] is None
    assert data["summary"]["median_seconds"] is None
    assert data["reviews"] == [{"reviewer": "code", "reviews": 1, "passed": 0, "changes": 0, "invalid": 1}]


def test_tests_endpoint_missing_checks_sh(sandbox):
    f = sandbox.factory()
    f.config.paths.checks.unlink()
    data = get_tests(f)
    assert data["checks"] == {"path": "factory/checks.sh", "present": False, "text": None, "commands": [],
                              "timeout": f.config["checks_timeout"]}


def junit(cases: str, root: str = "testsuite") -> bytes:
    return f'<?xml version="1.0" encoding="utf-8"?><{root}>{cases}</{root}>'.encode()


def test_parse_junit_accepts_a_utf8_bom_and_leading_whitespace():
    for data in (b"\xef\xbb\xbf" + junit('<testcase name="a"/>'), b"\n  <testsuite><testcase name=\"a\"/></testsuite>"):
        r = verifications.parse_junit(data)
        assert r["unreadable"] is False and r["total"] == 1, data


def test_parse_junit_all_pass():
    data = junit('<testcase classname="a" name="one"/><testcase classname="a" name="two"/>'
                 '<testcase name="three"><skipped message="later"/></testcase>')
    assert verifications.parse_junit(data) == {"unreadable": False, "total": 3, "failed": 0, "errored": 0,
                                               "skipped": 1, "failures": [], "more": 0}


def test_parse_junit_failures_and_errors_across_suites():
    data = junit(
        '<testsuite name="s1" tests="99" failures="0">'
        '<testcase classname="tests.a" name="ok"/>'
        '<testcase classname="tests.a" name="bad"><failure message="assert 1 == 2">long trace</failure></testcase>'
        '</testsuite><testsuite name="s2">'
        '<testcase name="boom"><error>\n\n  KeyError: x\nmore\n</error></testcase>'
        '<testcase classname="tests.b" name="both"><failure message="f"/><error message="teardown"/></testcase>'
        '</testsuite>', root="testsuites")
    assert verifications.parse_junit(data) == {
        "unreadable": False, "total": 4, "failed": 1, "errored": 2, "skipped": 0, "more": 0, "failures": [
            {"kind": "failure", "classname": "tests.a", "name": "bad", "message": "assert 1 == 2"},
            {"kind": "error", "classname": "", "name": "boom", "message": "KeyError: x"},
            {"kind": "error", "classname": "tests.b", "name": "both", "message": "teardown"},
        ]}


def test_parse_junit_lists_at_most_fifty():
    data = junit("".join(f'<testcase name="t{i}"><failure message="m"/></testcase>' for i in range(60)))
    r = verifications.parse_junit(data)
    assert r["failed"] == 60 and len(r["failures"]) == verifications.MAX_LISTED == 50 and r["more"] == 10
    assert [f["name"] for f in r["failures"]] == [f"t{i}" for i in range(50)]


def test_parse_junit_truncates_long_messages_and_names():
    data = junit(f'<testcase name="{"n" * 500}"><failure message="{"m" * 1000}"/></testcase>')
    f = verifications.parse_junit(data)["failures"][0]
    assert f["message"] == "m" * verifications.MAX_MESSAGE + "…" and len(f["name"]) == 200


def test_parse_junit_unreadable():
    laughs = (b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
              b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]><testsuite>&lol2;</testsuite>')
    utf16 = '<?xml version="1.0" encoding="utf-16"?><testsuite><testcase name="a"/></testsuite>'.encode("utf-16")
    for bad in (b"", b"<testsuite><testcase>", utf16, b"not xml", laughs, b"<!entity x>", b"<html><testcase/></html>",
                b"x" * (verifications.REPORT_MAX_BYTES + 1)):
        assert verifications.parse_junit(bad) == {"unreadable": True}, bad[:40]


def test_tests_endpoint_includes_kept_reports(sandbox):
    one = write_job(sandbox.repo, "001-one", 7, "First thing")
    write_gate(one / "round-1", "checks", "FAIL", 1, 3, 1_700_000_000)
    (one / "round-1" / "checks-report.xml").write_bytes(junit(
        '<testcase classname="t" name="&lt;b&gt;x&lt;/b&gt;"><failure message="boom"/></testcase><testcase name="ok"/>'))
    write_gate(one / "round-1", "merge-checks", "FAIL", 1, 3, 1_700_000_100)
    (one / "round-1" / "merge-checks-report.xml").write_bytes(b"<testsuite><oops")
    write_gate(one / "round-2", "checks", "PASS", 0, 3, 1_700_000_200)

    history = get_tests(sandbox.factory())["history"]

    assert [(e["md"], e["report"]) for e in history] == [
        ("round-2/checks.md", None),
        ("round-1/merge-checks.md", {"unreadable": True}),
        ("round-1/checks.md", {"unreadable": False, "total": 2, "failed": 1, "errored": 0, "skipped": 0, "more": 0,
                               "failures": [{"kind": "failure", "classname": "t", "name": "<b>x</b>",
                                             "message": "boom"}]}),
    ]
