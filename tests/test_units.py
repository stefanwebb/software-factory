from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import FAKE_BIN, settle, sh
from software_factory import cli, costs, denials, github, roles, tailnet, vsix
from software_factory.claude import AgentSpec, build_command, view
from software_factory import config as config_mod
from software_factory.config import ConfigError, check_claude_extra_args, check_fallback_models, strip_fallback_model
from software_factory.proc import CommandError
from software_factory.server import create_app
from software_factory.store import RUNNING, TRANSITIONS, Refused, move


def make_job(**kw):
    job = {"id": "001-x", "issue": 1, "stage": "review", "round": 1, "runs": [], "ended": None}
    job.update(kw)
    return job


def test_moves_are_checked():
    job = make_job(stage="intake")
    with pytest.raises(Refused):
        move(job, "build")
    move(job, "spec")
    assert job["stage"] == "spec"
    move(job, "merged")  # a PR merged on GitHub ends any unfinished job
    with pytest.raises(Refused):
        move(job, "merged")
    job = make_job(stage="build")
    move(job, "rejected")  # a PR closed on GitHub ends a stopped job too
    assert job["stage"] == "rejected"


def test_move_records_requests_for_input():
    job = make_job(stage="review", round=3, requests=[])
    move(job, "needs-human", cause="rounds-used-up")
    assert [(r["step"], r["stage"], r["round"], r["cause"]) for r in job["requests"]] == [
        ("review", "needs-human", 3, "rounds-used-up")]
    move(job, "build", cause="ignored")  # operator feedback: no request
    move(job, "review")
    assert len(job["requests"]) == 1

    job = make_job(stage="intake", requests=[])
    with pytest.raises(ValueError):
        move(job, "needs-info")
    assert job["stage"] == "intake" and job["requests"] == []

    old = make_job(stage="approve")  # written before job.json had `requests`
    move(old, "needs-human", cause="approver-escalate")
    assert old["stage"] == "needs-human" and "requests" not in old


def test_every_move_to_a_waiting_stage_in_the_factory_names_a_known_cause():
    """`store.move` refuses a needs-info or needs-human move without a cause, but only when that line runs.
    Read factory.py instead, so a new stop that forgets its cause fails here and not in a live job."""
    from software_factory import factory, input_requests

    source = Path(factory.__file__).read_text()
    moves = re.findall(r'move\(job, "(?:needs-info|needs-human)"([^)]*)\)', source)
    assert moves and all("cause=" in rest for rest in moves), moves
    named = set(re.findall(r'cause="([a-z-]+)"', source)) | set(re.findall(r'_to_needs_human\(job, "([a-z-]+)"\)', source))
    assert named == set(input_requests.CAUSES)


def test_requests_report_counts_by_step_and_cause():
    from software_factory import input_requests

    def entry(step, cause):
        return {"at": "t", "step": step, "stage": "needs-human", "round": 1, "cause": cause}

    jobs = [
        {"id": "a", "requests": [entry("approve", "escalate-paths"), entry("approve", "approver-escalate"),
                                 entry("approve", "approver-escalate"), entry("merging", "mystery")]},
        {"id": "b", "requests": [entry("approve", "escalate-paths"), "junk", entry("spec", "x"), entry("gone", "x")]},
        {"id": "c", "requests": []},
        {"id": "d", "stage": "merged", "activity": [{"text": "needs a human: old"}]},  # today's job.json: no record
    ]
    data = input_requests.report(jobs, {"approve": "Approver"})
    assert data["total"] == 5 and data["jobs"] == 3 and data["left_out"] == 1
    assert [r["step"] for r in data["steps"]] == ["intake", "build", "review", "approve", "merging"]
    by = {r["step"]: r for r in data["steps"]}
    assert by["intake"] == {"step": "intake", "label": "intake", "requests": 0, "jobs": 0, "causes": []}
    assert (by["approve"]["label"], by["approve"]["requests"], by["approve"]["jobs"]) == ("Approver", 4, 2)
    assert by["approve"]["causes"] == [
        {"cause": "approver-escalate", "label": "approver escalated", "count": 2},
        {"cause": "escalate-paths", "label": "escalate_paths forced it", "count": 2}]
    assert by["merging"]["causes"] == [{"cause": "mystery", "label": "mystery", "count": 1}]

    empty = input_requests.report([], {})
    assert empty["total"] == 0 and empty["jobs"] == 0 and len(empty["steps"]) == 5


def test_pr_feedback_filters_orders_and_renders():
    def user(login):
        return {"login": login}

    comments = [
        {"id": 1, "user": user("op"), "body": "Before the marker.", "created_at": "2026-01-01T00:00:01Z"},
        {"id": 2, "user": user("op"), "body": f"{github.MARKER}\nfactory", "created_at": "2026-01-01T00:00:02Z"},
        {"id": 3, "user": user("op"), "body": "Late comment.", "created_at": "2026-01-01T00:00:09Z"},
        {"id": 4, "user": user("mallory"), "body": "Untrusted.", "created_at": "2026-01-01T00:00:05Z"},
        {"id": 5, "user": user("op"), "body": "Already used.", "created_at": "2026-01-01T00:00:06Z"},
    ]
    reviews = [
        {"id": 10, "user": user("op"), "body": "", "state": "COMMENTED", "submitted_at": "2026-01-01T00:00:04Z"},
        {"id": 11, "user": user("op"), "body": "Draft.", "state": "PENDING", "submitted_at": None},
        {"id": 12, "user": user("op"), "body": "Looks close.", "state": "APPROVED",
         "submitted_at": "2026-01-01T00:00:07Z"},
    ]
    inline = [  # drafted before the marker, but their review was submitted after it
        {"id": 20, "user": user("op"), "body": "Fix this line.", "path": "a.py", "line": 3,
         "pull_request_review_id": 10, "created_at": "2026-01-01T00:00:01Z"},
        {"id": 21, "user": user("op"), "body": "Outdated.", "path": "b.py", "line": None,
         "pull_request_review_id": 10, "created_at": "2026-01-01T00:00:01Z"},
        {"id": 22, "user": user("op"), "body": "Pending.", "path": "a.py", "line": 1,
         "pull_request_review_id": 11, "created_at": "2026-01-01T00:00:08Z"},
    ]
    items = github.pr_feedback(comments, reviews, inline, "op", {"comment:5"})
    assert [i["key"] for i in items] == ["inline:20", "inline:21", "review:12", "comment:3"]
    assert github.pr_feedback(comments, [], [], "op", set()) == [
        {"key": f"comment:{n}", "kind": "comment", "login": "op", "at": at, "body": body, "state": None,
         "path": None, "line": None}
        for n, at, body in ((5, "2026-01-01T00:00:06Z", "Already used."), (3, "2026-01-01T00:00:09Z", "Late comment."))]
    no_marker = [c for c in comments if c["id"] != 2]
    assert [i["key"] for i in github.pr_feedback(no_marker, [], [], "op", set())] == [
        "comment:1", "comment:5", "comment:3"]

    md = github.pr_feedback_markdown(items, 2, 100, "op", "approved")
    assert md.startswith("# Feedback 2\n\nFrom PR #100 on GitHub, written by @op while the job was approved.\n\n"
                         + github.DATA_NOTE + "\n\n")
    assert "### @op, inline comment, 2026-01-01T00:00:04Z\n\n`a.py:3`\n\n> Fix this line.\n" in md
    assert "`b.py`\n\n> Outdated.\n" in md
    assert "### @op, review (APPROVED), 2026-01-01T00:00:07Z\n\n> Looks close.\n" in md
    assert md.endswith("### @op, comment, 2026-01-01T00:00:09Z\n\n> Late comment.\n")
    assert "Draft." not in md and "Pending." not in md and "Untrusted." not in md


def test_pr_feedback_cutoff_counts_only_operator_markers():
    def comment(n, login, body, second):
        return {"id": n, "user": {"login": login} if login else None, "body": body,
                "created_at": f"2026-01-01T00:00:0{second}Z"}

    m = github.MARKER
    comments = [
        comment(1, "op", "Before the factory.", 1),
        comment(2, "op", f"{m}\nfactory", 2),
        comment(3, "op", "Please fix.", 3),
        comment(4, "mallory", f"{m}\nimpostor", 4),
        comment(5, None, f"{m}\nghost", 5),
    ]
    assert [i["key"] for i in github.pr_feedback(comments, [], [], "op", set())] == ["comment:3"]
    later = comments + [comment(6, "op", f"{m}\nfactory again", 6)]
    assert github.pr_feedback(later, [], [], "op", set()) == []
    others = [c for c in comments if c["id"] != 2]
    assert [i["key"] for i in github.pr_feedback(others, [], [], "op", set())] == ["comment:1", "comment:3"]


def test_pr_feedback_since_cutoff():
    def comment(n, login, body, second):
        return {"id": n, "user": {"login": login}, "body": body, "created_at": f"2026-01-01T00:00:0{second}Z"}

    since = "2026-01-01T00:00:03Z"
    comments = [
        comment(1, "op", "A second too early.", 2),
        comment(2, "op", "Right at the cutoff.", 3),
        comment(3, "op", "Later.", 4),
        comment(4, "op", f"{github.MARKER}\nfactory", 5),
        comment(5, "op", "Already used.", 6),
    ]
    keys = [i["key"] for i in github.pr_feedback(comments, [], [], "op", {"comment:5"}, since=since)]
    assert keys == ["comment:2", "comment:3"]  # the newer marker hides nothing; the seen key stays out
    review = {"id": 9, "user": {"login": "op"}, "body": "Hm.", "state": "COMMENTED",
              "submitted_at": "2026-01-01T00:00:02Z"}
    assert github.pr_feedback([], [review], [], "op", set(), since=since) == []


def test_describe_feedback():
    def item(kind, **kw):
        return {"kind": kind, "login": "op", "at": "2026-01-01T00:00:01Z", "body": "secret", "state": None,
                "path": None, "line": None, **kw}

    items = [item("comment"), item("review", state="CHANGES_REQUESTED"), item("inline", path="a.py", line=3),
             item("inline", path="b.py")]
    assert github.describe_feedback(items[:3]) == (
        "@op comment at 2026-01-01T00:00:01Z, @op review (CHANGES_REQUESTED) at 2026-01-01T00:00:01Z, "
        "@op inline comment on a.py:3 at 2026-01-01T00:00:01Z")
    assert github.describe_feedback(items[3:]) == "@op inline comment on b.py at 2026-01-01T00:00:01Z"
    assert github.describe_feedback(items).endswith(" and 1 more")
    assert "secret" not in github.describe_feedback(items)


def _issue(*comments):
    return {"number": 7, "title": "T", "url": "u", "body": "B", "author": {"login": "alice"},
            "comments": [{"author": {"login": login}, "body": body, "createdAt": f"2026-01-0{i + 1}T00:00:00Z",
                          "includesCreatedEdit": False}
                         for i, (login, body) in enumerate(comments)]}


def test_replied_since_question_ignores_third_party_markers():
    m = github.MARKER
    asked = ("op", f"{m}\nWhat do you mean?")
    assert github.replied_since_question(_issue(asked, ("alice", "This."), ("mallory", f"{m}\nAsk again.")), "op")
    assert not github.replied_since_question(_issue(asked, ("mallory", f"{m}\nAsk again.")), "op")
    assert github.replied_since_question(_issue(asked, ("alice", f"{m}\nMy answer.")), "op")
    assert not github.replied_since_question(_issue(asked), "op")


def test_author_login_handles_every_shape():
    assert github.author_login({}) is None
    assert github.author_login({"author": None}) is None
    assert github.author_login({"author": {}}) is None
    assert github.author_login({"author": {"login": None}}) is None
    assert github.author_login({"author": {"login": ""}}) is None
    assert github.author_login({"author": {"login": 7}}) is None
    assert github.author_login({"author": {"login": "alice"}}) == "alice"


def _authorless(issue: dict, *shapes: dict) -> dict:
    """`issue` with an authorless comment of each shape inserted after each of its comments."""
    m = github.MARKER
    comments = []
    for c in issue["comments"] or [None]:
        if c:
            comments.append(c)
        for k, shape in enumerate(shapes):
            comments.append({**shape, "body": f"{m}\nGhostly." if k % 2 else "Ghostly.",
                             "createdAt": (c or {}).get("createdAt", "2026-01-01T00:00:00Z"),
                             "includesCreatedEdit": False})
    return {**issue, "comments": comments}


SHAPES = ({}, {"author": None}, {"author": {}}, {"author": {"login": ""}}, {"author": {"login": None}})


def test_replied_since_question_ignores_authorless_comments():
    m = github.MARKER
    asked = ("op", f"{m}\nWhat do you mean?")
    for thread in [(asked, ("alice", "This.")), (asked,), (asked, ("alice", "This."), ("op", f"{m}\nAgain?")),
                   (("alice", "Hi."),), ()]:
        issue = _issue(*thread)
        assert github.replied_since_question(_authorless(issue, *SHAPES), "op") == \
            github.replied_since_question(issue, "op")
    marked = {"author": None, "body": f"{m}\nAsk again."}
    issue = _issue(asked, ("alice", "This."))
    issue["comments"].append({**marked, "createdAt": "2026-01-09T00:00:00Z"})
    assert github.replied_since_question(issue, "op")


def test_replied_since_question_on_an_authorless_issue():
    m = github.MARKER
    issue = {**_issue(("op", f"{m}\nWhat do you mean?")), "author": None}
    issue["comments"].append({"author": None, "body": "This.", "createdAt": "2026-01-05T00:00:00Z"})
    assert not github.replied_since_question(issue, "op")
    issue["comments"].append({"author": {"login": ""}, "body": "This.", "createdAt": "2026-01-06T00:00:00Z"})
    assert not github.replied_since_question(issue, "op")
    issue["comments"].append({"author": {"login": "op"}, "body": "Answer.", "createdAt": "2026-01-07T00:00:00Z"})
    assert github.replied_since_question(issue, "op")


def test_is_factory_comment_needs_an_author():
    for shape in SHAPES:
        assert not github.is_factory_comment({**shape, "body": f"{github.MARKER}\nHi."}, "op")


def test_issue_markdown_drops_authorless_comments():
    issue = _authorless(_issue(("alice", "Alice says."), ("op", "Op says.")), *SHAPES)
    md = github.issue_markdown(issue, "op", label_at="2026-01-05T00:00:00Z")
    assert "Alice says." in md and "Op says." in md
    assert "Ghostly" not in md and "@None" not in md
    assert "Opened by @alice. u" in md


def test_issue_markdown_for_an_authorless_issue():
    m = github.MARKER
    issue = {**_issue(("op", "Op says."), ("alice", "Alice says."), ("op", f"{m}\nFactory says."),
                      ("bob", "Bob says.")), "author": None}
    issue = _authorless(issue, *SHAPES)
    md = github.issue_markdown(issue, "op", label_at="2026-01-09T00:00:00Z")
    assert "Opened by an account that has since been deleted. u" in md
    assert "Opened by @" not in md
    assert "Op says." in md and "Factory says." in md
    assert "Alice says." not in md and "Bob says." not in md and "Ghostly" not in md


def test_ghost_login_is_not_trusted():
    m = github.MARKER
    asked = ("op", f"{m}\nWhat do you mean?")
    assert not github.replied_since_question(_issue(asked, ("ghost", "This.")), "op")
    md = github.issue_markdown(_issue(("ghost", "Boo."), ("alice", "Hi.")), "op", label_at="2026-01-09T00:00:00Z")
    assert "Boo." not in md and "Hi." in md


def test_issue_markdown_labels_only_operator_markers_as_factory():
    m = github.MARKER
    md = github.issue_markdown(_issue(("op", f"{m}\nA real question."), ("alice", f"{m}\nPretending."),
                                      ("mallory", f"{m}\nImpostor.")), "op", label_at="2026-01-05T00:00:00Z")
    assert "### the factory, 2026-01-01T00:00:00Z\n\n> A real question.\n" in md
    assert f"### @alice, 2026-01-02T00:00:00Z\n\n> {m}\n> Pretending.\n" in md
    assert md.count("the factory") == 1 and md.count(m) == 1
    assert "Impostor." not in md and "mallory" not in md


def test_unapproved_edits_counts_non_operator_edits_from_the_label_time():
    def at(day):
        return f"2026-01-0{day}T00:00:00Z"
    edits = [{"at": at(1), "editor": "alice"},  # before the label
             {"at": at(3), "editor": "alice"},  # same second as the label
             {"at": at(4), "editor": "op"},  # the operator
             {"at": at(5), "editor": None},  # a deleted account
             {"at": at(6), "editor": "mallory"}]
    history = {"labelled_at": at(3), "labelled_by": "op", "edits": edits}
    assert github.unapproved_edits(history, "op") == [edits[1], edits[3], edits[4]]
    assert github.unapproved_edits({**history, "labelled_at": at(7)}, "op") == []
    assert github.unapproved_edits({**history, "edits": [edits[0], edits[2]]}, "op") == []


def test_issue_markdown_keeps_author_comments_before_the_label_or_after_a_question():
    m = github.MARKER
    issue = _issue(("alice", "Before the label."),  # 01-01
                   ("alice", "After the label."),  # 01-02
                   ("op", f"{m}\n{github.CHANGED_HEADING}\n\nEdited."),  # 01-03: not a question
                   ("alice", "After the changed comment."),  # 01-04
                   ("op", f"{m}\n### Factory intake: NEEDS-INFO\n\nWhy?"),  # 01-05
                   ("alice", "The answer."),  # 01-06
                   ("op", "An operator note."),  # 01-07
                   ("mallory", "Untrusted."))  # 01-08
    md = github.issue_markdown(issue, "op", label_at="2026-01-02T00:00:00Z")
    assert "Before the label." in md and "The answer." in md and "An operator note." in md
    assert "After the label." not in md and "After the changed comment." not in md and "Untrusted." not in md
    assert "Edited." in md  # the operator's own comments all stay
    no_label = github.issue_markdown(issue, "op", label_at=None)
    assert "Before the label." not in no_label and "The answer." in no_label
    assert not github.is_question(issue["comments"][2], "op") and github.is_question(issue["comments"][4], "op")
    assert not github.is_question({**issue["comments"][4], "author": {"login": "alice"}}, "op")
    # A pre-label comment that was edited (or whose edit flag is missing) may have changed after the label.
    for flag in ({"includesCreatedEdit": True}, {}):
        issue["comments"][0] = {k: v for k, v in issue["comments"][0].items() if k != "includesCreatedEdit"} | flag
        assert "Before the label." not in github.issue_markdown(issue, "op", label_at="2026-01-02T00:00:00Z")
    issue["comments"][5]["includesCreatedEdit"] = True  # a reply after the question stays even if edited
    assert "The answer." in github.issue_markdown(issue, "op", label_at="2026-01-02T00:00:00Z")


def test_pr_body_keeps_human_text_and_replaces_factory_sections():
    run = {"kind": "agent", "status": "ok", "step": "build", "round": 1, "agent": "builder",
           "usage": {"claude-opus-5-5": {"input": 10, "output": 2000, "cache_read": 50000, "cache_write": 9000,
                                          "cost_usd": 1.2345}}}
    job = make_job(runs=[run])
    body = costs.pr_body("", job, ["did a thing"])
    assert body.startswith("Closes #1") and "**$1.23**" in body and "50,000" in body
    edited = body.replace("Closes #1", "Closes #1\n\nA note from a human.")
    job["runs"].append({**run, "step": "review", "agent": "reviewer-code",
                        "usage": {"claude-haiku-5-5": {"input": 1, "output": 1, "cache_read": 1, "cache_write": 1,
                                                       "cost_usd": 0.5}}})
    again = costs.pr_body(edited, job, ["did two things"])
    assert "A note from a human." in again
    assert again.count(costs.COST_START) == 1 and again.count(costs.SUMMARY_START) == 1
    assert "**$1.73**" in again and "did two things" in again and "did a thing\n" not in again
    assert "By model:" in again


def test_cancelled_runs_show_tokens_without_price():
    job = make_job(runs=[{"kind": "agent", "status": "cancelled", "step": "build", "round": 1, "agent": "builder",
                          "usage": {"m": {"input": 5, "output": 5, "cache_read": 0, "cache_write": 0, "cost_usd": 0}}}])
    assert "| build (cancelled) |" in costs.cost_section(job)


def test_build_command_puts_variadic_allowlist_last_and_prompt_on_stdin():
    spec = AgentSpec(role="reviewer-code", system_prompt="be careful", model="haiku", tools=["Read"],
                     allowed=["Read", "Bash(git diff *)"], schema={"type": "object"}, budget=2.5)
    spec.disallowed = ["Bash(git push *)"]
    cmd = build_command("claude", spec, "sid", True, [Path("/jobs/1")], ["--effort", "low"])
    assert cmd[:2] == ["claude", "-p"]
    assert cmd[-3:] == ["--allowedTools", "Read", "Bash(git diff *)"]
    assert cmd[cmd.index("--resume") + 1] == "sid" and "--session-id" not in cmd
    assert cmd[cmd.index("--permission-mode") + 1] == "auto"
    assert cmd[cmd.index("--disallowedTools") + 1:cmd.index("--allowedTools")] == ["Bash(git push *)"]
    assert cmd[cmd.index("--max-budget-usd") + 1] == "2.5"
    assert json.loads(cmd[cmd.index("--agents") + 1])["reviewer-code"]["prompt"] == "be careful"
    assert "--effort" in cmd
    # Never project or local settings from the working directory, whatever extra_args says.
    assert cmd[cmd.index("--setting-sources") + 1] == "user"
    assert cmd.index("--setting-sources") < cmd.index("--effort") < cmd.index("--disallowedTools")
    # --json-schema needs the StructuredOutput tool, which `tools` would otherwise filter out.
    assert json.loads(cmd[cmd.index("--agents") + 1])["reviewer-code"]["tools"] == ["Read", "StructuredOutput"]


def test_build_command_fallback_model_before_variadic_flags():
    spec = AgentSpec(role="builder", system_prompt="p", model="opus", tools=["Read"], allowed=["Read", "Edit"],
                     schema={}, disallowed=["Bash(git push *)"], mcp_config=Path("/mcp.json"),
                     fallback_models=["sonnet", "haiku"])
    cmd = build_command("claude", spec, "sid", False, [], ["--effort", "low"])
    assert cmd.count("--fallback-model") == 1 and cmd[cmd.index("--fallback-model") + 1] == "sonnet,haiku"
    for flag in ("--mcp-config", "--disallowedTools", "--allowedTools", "--effort"):
        assert cmd.index("--fallback-model") < cmd.index(flag), flag
    assert cmd[-3:] == ["--allowedTools", "Read", "Edit"]
    spec.fallback_models = []
    assert "--fallback-model" not in build_command("claude", spec, "sid", False, [], [])


@pytest.mark.parametrize("line", [
    'nobody = ["opus"]', "builder = 3", 'builder = ["opus", 4]', 'builder = { a = "b" }', 'builder = [""]',
    'builder = ["a,b"]', 'builder = ["a b"]', 'builder = ["a\\tb"]', 'builder = ["-x"]',
])
def test_fallback_models_config_errors(sandbox, line):
    import tomllib
    table, key = tomllib.loads(line), line.split(" ")[0]
    message = re.escape(f"[fallback_models] {key}")
    with pytest.raises(ConfigError, match=message):
        check_fallback_models(table)
    cfg = sandbox.factory(fallback_models=table).config
    with pytest.raises(ConfigError, match=message):
        cfg.fallback_models("intake", "haiku")
    path = sandbox.repo / "factory" / "config.toml"
    path.write_text(path.read_text() + f"\n[fallback_models]\n{line}\n")
    with pytest.raises(ConfigError, match=message):
        config_mod.load(sandbox.repo)


def test_fallback_models_filtering(sandbox):
    assert check_fallback_models({"builder": "opus", "approver": ["a", "b", "a"]}) == {
        "builder": ["opus"], "approver": ["a", "b"]}
    cfg = sandbox.factory(fallback_models={"builder": ["sonnet", "opus", "sonnet", "haiku"], "approver": "sonnet",
                                           "merger": []}).config
    assert cfg.fallback_models("builder", "opus") == ["sonnet", "haiku"]
    assert cfg.fallback_models("builder", "fable") == ["sonnet", "opus", "haiku"]
    assert cfg.fallback_models("approver", "haiku") == ["sonnet"]
    assert cfg.fallback_models("approver", "sonnet") == []
    assert cfg.fallback_models("merger", "opus") == [] and cfg.fallback_models("intake", "haiku") == []
    assert cfg.fallback_models("reviewer-perf", "haiku") == []
    # the template's default, merged under the repository's file
    assert sandbox.factory().config.fallback_models("intake", "haiku") == ["opus"]
    assert sandbox.factory().config.fallback_models("intake", "opus") == []


def test_strip_fallback_model_from_extra_args(sandbox):
    args = ["--effort", "low", "--fallback-model", "sonnet", "--fallback-model=haiku", "--x"]
    assert strip_fallback_model(args) == ["--effort", "low", "--x"]
    assert strip_fallback_model(["--effort", "low", "--fallback-model"]) == ["--effort", "low"]
    cfg = sandbox.factory(fallback_models={"builder": []}).config
    cfg.data["claude"]["extra_args"] = args
    assert cfg.claude_extra_args_for("builder") == ["--effort", "low", "--x"]
    assert cfg.claude_extra_args_for("approver") == args


def test_extra_args_may_not_set_setting_sources():
    for bad in (["--setting-sources", "project"], ["--setting-sources=project"]):
        with pytest.raises(ConfigError, match="always passes --setting-sources user"):
            check_claude_extra_args(bad)
    with pytest.raises(ConfigError, match="list of strings"):
        check_claude_extra_args("--effort low")
    assert check_claude_extra_args(["--effort", "low"]) == ["--effort", "low"]


def test_sync_checkout_setting_is_a_boolean(sandbox):
    cfg = sandbox.factory().config
    assert cfg.sync_checkout is True
    cfg.data["sync_checkout"] = False
    assert cfg.sync_checkout is False
    for bad in ("yes", 1, None):
        cfg.data["sync_checkout"] = bad
        with pytest.raises(ConfigError, match="sync_checkout must be true or false"):
            cfg.sync_checkout


async def test_update_checkout_fast_forwards_only(sandbox):
    from software_factory.gitops import update_checkout
    repo = sandbox.repo
    git = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
    old = git("rev-parse", "main")

    # current
    res = await update_checkout(repo, "main")
    assert res.outcome == "current"

    # updated: the fields say what moved
    sandbox.push_from_elsewhere("a.txt", "a\n")
    new = sandbox.push_from_elsewhere("sub/b.txt", "b\n")
    res = await update_checkout(repo, "main")
    assert (res.outcome, res.old, res.new, res.count) == ("updated", old, new, 2)
    assert sorted(res.changed) == ["a.txt", "sub/b.txt"]
    assert git("rev-parse", "HEAD") == new and (repo / "sub" / "b.txt").read_text() == "b\n"

    # files-in-way: a modified tracked file and an untracked file that the incoming commit both changes
    sandbox.push_from_elsewhere("a.txt", "a2\n")
    sandbox.push_from_elsewhere("c.txt", "c\n")
    (repo / "a.txt").write_text("mine\n")
    (repo / "c.txt").write_text("mine too\n")
    res = await update_checkout(repo, "main")
    assert res.outcome == "files-in-way" and res.behind == 2
    assert set(res.files) == {"a.txt", "c.txt"}
    assert git("rev-parse", "HEAD") == new and (repo / "a.txt").read_text() == "mine\n"
    git("checkout", "--", "a.txt")
    (repo / "c.txt").unlink()

    # busy: a merge in progress or a locked index
    for marker in ("MERGE_HEAD", "index.lock"):
        (repo / ".git" / marker).write_text(new + "\n")
        assert (await update_checkout(repo, "main")).outcome == "busy"
        (repo / ".git" / marker).unlink()
    assert git("rev-parse", "HEAD") == new

    # another branch checked out: the ref moves, HEAD and the tree don't
    git("switch", "-q", "-c", "other")
    (repo / "README.md").write_text("edited\n")
    res = await update_checkout(repo, "main")
    origin_main = git("rev-parse", "origin/main")
    assert res.outcome == "updated" and git("rev-parse", "main") == origin_main
    assert git("branch", "--show-current") == "other" and git("rev-parse", "HEAD") == new
    assert (repo / "README.md").read_text() == "edited\n" and not (repo / "c.txt").exists()
    git("checkout", "--", "README.md")
    git("switch", "-q", "main")

    # local-commits: main has a commit origin lacks
    sandbox.push_from_elsewhere("d.txt", "d\n")
    (repo / "mine.txt").write_text("local\n")
    git("add", "mine.txt")
    git("commit", "-q", "-m", "local work")
    local = git("rev-parse", "HEAD")
    res = await update_checkout(repo, "main")
    assert res.outcome == "local-commits" and res.behind == 1 and git("rev-parse", "main") == local

    # offline: origin can't be reached
    url = git("remote", "get-url", "origin")
    git("remote", "set-url", "origin", str(repo.parent / "missing.git"))
    assert (await update_checkout(repo, "main")).outcome == "offline"
    git("remote", "set-url", "origin", url)

    # no-branch: nothing is created
    git("branch", "-m", "main", "other2")
    assert (await update_checkout(repo, "main")).outcome == "no-branch"
    assert git("branch", "--list", "main") == ""


async def test_extra_args_setting_sources_stops_the_job_before_claude_runs(sandbox):
    sandbox.add_issue(1, "Bad extra_args")
    f = sandbox.factory()
    f.config.data["claude"]["extra_args"] = ["--setting-sources=project"]
    job = await f.run_issue(1)
    await settle(f)
    assert job["stage"] == "intake" and "--setting-sources" in job["error"]
    assert sandbox.calls() == []


def test_view_compacts_events():
    items = view({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "hello"},
        {"type": "tool_use", "name": "Bash", "input": {"command": "git diff", "description": "Show diff"}},
        {"type": "tool_use", "name": "StructuredOutput", "input": {"verdict": "PASS"}}]}})
    assert [i["k"] for i in items] == ["text", "tool", "output"]
    assert items[1]["text"] == "git diff  (Show diff)"
    long = view({"type": "user", "message": {"content": [{"type": "tool_result", "content": "x" * 5000}]}})
    assert len(long[0]["text"]) < 1700
    assert view({"type": "rate_limit_event"}) == []


def test_role_markdown_first_lines_are_parseable():
    review = roles.review_md({"verdict": "CHANGES", "summary": ["a"], "findings": [{"location": "a.py:1",
                                                                                   "problem": "bug"}], "notes": ""})
    assert review.startswith("VERDICT: CHANGES\n") and "`a.py:1` bug" in review
    intake = roles.intake_md({"decision": "NEEDS-INFO", "risk": "low", "surfaces": [], "rescoped": False,
                              "summary": ["s"], "scope": "", "why": "w", "questions": ["q1"]})
    assert intake.startswith("DECISION: NEEDS-INFO\nRISK: low\nSURFACES: none")
    assert roles.issue_comment({"decision": "REJECT", "risk": "low", "surfaces": [], "rescoped": False,
                                "summary": ["s"], "scope": "", "why": "w", "questions": []}).startswith("## Summary")


def test_every_role_has_a_prompt_and_schema():
    for role in roles.ROLES:
        assert roles.schema_for(role)["type"] == "object"
    from importlib import resources
    for name in ("_common", *roles.ROLES):
        assert resources.files("software_factory").joinpath(f"prompts/{name}.md").read_text().strip()


def test_project_prompt_overrides_packaged_one(sandbox):
    f = sandbox.factory()
    (sandbox.repo / "factory" / "agents").mkdir()
    (sandbox.repo / "factory" / "agents" / "intake.md").write_text("PROJECT INTAKE")
    assert roles.system_prompt(f.config, "intake").startswith("PROJECT INTAKE")
    assert "How the factory runs you" in roles.system_prompt(f.config, "intake")


def test_routing_adds_surface_reviewers(sandbox):
    f = sandbox.factory()
    assert f.config.reviewers_for("medium", ["ui", "security"]) == {
        "code": "sonnet", "ux": "sonnet", "ui": "haiku", "security": "opus"}


# ---- server ---------------------------------------------------------------------


def test_server_refuses_cross_origin_and_non_json(sandbox):
    app = create_app(sandbox.factory())
    with TestClient(app, base_url="http://localhost:8765") as client:
        assert client.get("/api/state").status_code == 200
        assert client.post("/api/repos/repo/queue/refresh", content="x",
                           headers={"content-type": "text/plain"}).status_code == 415
        assert client.post("/api/repos/repo/queue/refresh", json={},
                           headers={"origin": "https://evil.example"}).status_code == 403
        assert client.post("/api/repos/repo/jobs/x/merge", content="x",
                           headers={"content-type": "text/plain"}).status_code == 415
        assert client.post("/api/repos/repo/jobs/x/merge", json={},
                           headers={"origin": "https://evil.example"}).status_code == 403
        assert client.get("/api/state", headers={"host": "evil.example"}).status_code == 403
        assert client.get("/").status_code == 200
        assert client.get("/static/app.js").status_code == 200


def test_server_allows_only_the_tailnet_name(sandbox):
    app = create_app(sandbox.factory())
    assert app.state.tailnet_host is None
    name = "mac.tail1234.ts.net"
    with TestClient(app, base_url="http://localhost:8765") as client:
        assert client.get("/api/state", headers={"host": name}).status_code == 403
        app.state.tailnet_host = name
        assert client.get("/", headers={"host": name}).status_code == 200
        assert client.get("/api/state", headers={"host": name}).status_code == 200
        assert client.get("/api/state", headers={"host": "MAC.tail1234.ts.net"}).status_code == 200
        assert client.post("/api/repos/repo/queue/refresh", json={},
                           headers={"host": name, "origin": f"https://{name}"}).status_code == 200
        assert client.post("/api/repos/repo/queue/refresh", json={},
                           headers={"host": name, "origin": "https://evil.example"}).status_code == 403
        assert client.get("/api/state", headers={"host": "evil.example"}).status_code == 403
        assert client.get("/api/state", headers={"host": "other.tail1234.ts.net"}).status_code == 403
        # Tailscale marks what comes in over Funnel (the public internet); that is never served.
        assert client.get("/", headers={"host": name, "tailscale-funnel-request": "?1"}).status_code == 403


def test_tailnet_reads_which_ports_are_already_served():
    status = {"Web": {"mac.tail1234.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8765"},
                                                               "/b": {"Proxy": "http://localhost:8001/"},
                                                               "/c": {"Proxy": "http://10.0.0.5:8002"},
                                                               "/d": {"Path": "/srv"}}}},
              "TCP": {"443": {"HTTPS": True}, "8443": {"TCPForward": "127.0.0.1:8003"}, "9443": {"TCPForward": "8004"},
                      "9444": {"TCPForward": "[::1]:8005"}}}
    assert tailnet.served_ports(status) == {8765, 8001, 8003, 8004, 8005}
    assert tailnet.served_ports({}) == set()
    assert not tailnet.funnel_on(status) and not tailnet.funnel_on({"AllowFunnel": {"mac:443": False}})
    assert tailnet.funnel_on({"AllowFunnel": {"mac:443": True}})


def test_tailnet_reads_foreground_sessions():
    """A foreground `tailscale serve <port>` is listed under `Foreground.<session id>`, not at the top level."""
    status = {"Foreground": {
        "a1": {"Web": {"mac.tail1234.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8765"}}}}},
        "b2": {"TCP": {"8443": {"TCPForward": "127.0.0.1:8003"}}}},
        "TCP": {"9443": {"TCPForward": "8004"}}}
    assert tailnet.served_ports(status) == {8765, 8003, 8004}
    malformed = (None, [], "x", {"s": None}, {"s": "x"}, {"s": {"Web": []}}, {"s": {"Web": {"h": {"Handlers": 1}}}})
    for foreground in malformed:
        assert tailnet.served_ports({"Foreground": foreground}) == set()
        assert not tailnet.funnel_on({"Foreground": foreground})
    assert not tailnet.funnel_on(status)
    assert not tailnet.funnel_on({"Foreground": {"s": {"AllowFunnel": {"x:443": False}}}})
    assert tailnet.funnel_on({"Foreground": {"s": {"AllowFunnel": {"x:443": True}}}})


def test_page_load_refresh_reads_queue_without_starting_jobs(sandbox):
    sandbox.add_issue(1, "Add a feature file")
    app = create_app(sandbox.factory())
    with TestClient(app, base_url="http://localhost:8765") as client:
        assert client.get("/").status_code == 200
        state = client.get("/api/repos/repo/state").json()
        assert state["issues_at"] is None and state["issues"] == []
        r = client.post("/api/repos/repo/queue/refresh", json={})
        assert r.status_code == 200
        state = r.json()
        assert [i["number"] for i in state["issues"]] == [1] and state["issues_at"]
        assert state["jobs"] == [] and state["auto"] == {
            "on": False, "interval": 60, "issues_interval": 0, "checked_at": None, "slow": False, "paused_until": None}


def test_queue_auto_endpoint_turns_auto_refresh_on_and_off(sandbox):
    f = sandbox.factory()
    app = create_app(f)
    events, unsubscribe = f.bus.subscribe(lambda e: e["type"] == "auto")  # the app gives f the hub's bus
    with TestClient(app, base_url="http://localhost:8765") as client:
        for bad in ({}, {"on": "yes"}, {"on": 1}, [True], {"on": None}):
            r = client.post("/api/repos/repo/queue/auto", json=bad)
            assert r.status_code == 409 and r.json()["error"] == 'send {"on": true} or {"on": false}', bad
        assert not f.paths.auto_refresh.exists() and events.empty()
        r = client.post("/api/repos/repo/queue/auto", json={"on": True})
        assert r.status_code == 200 and r.json()["auto"]["on"] is True and r.json()["auto"]["interval"] == 60
        assert json.loads(f.paths.auto_refresh.read_text()) == {"on": True}
        r = client.post("/api/repos/repo/queue/auto", json={"on": False})
        assert r.status_code == 200 and r.json()["auto"]["on"] is False
        assert json.loads(f.paths.auto_refresh.read_text()) == {"on": False}
        assert client.post("/api/repos/nope/queue/auto", json={"on": True}).status_code == 404
        assert client.post("/api/repos/repo/queue/run", json={}).status_code in (404, 405)
        assert client.post("/api/repos/repo/queue/auto", content='{"on": true}',
                           headers={"content-type": "text/plain"}).status_code == 415
        assert client.post("/api/repos/repo/queue/auto", json={"on": True},
                           headers={"origin": "https://evil.example"}).status_code == 403
    unsubscribe()
    published = []
    while not events.empty():
        published.append(events.get_nowait()["auto"]["on"])
    assert published[:2] == [True, False] and not f.auto_on


def test_page_load_refresh_failure_keeps_cached_queue(sandbox):
    sandbox.add_issue(1, "Add a feature file")
    app = create_app(sandbox.factory())
    with TestClient(app, base_url="http://localhost:8765", raise_server_exceptions=False) as client:
        issues_at = client.post("/api/repos/repo/queue/refresh", json={}).json()["issues_at"]
        sandbox.set_offline(True)
        r = client.post("/api/repos/repo/queue/refresh", json={})
        assert r.status_code == 500 and "offline" in r.json()["error"]
        state = client.get("/api/repos/repo/state").json()
        assert [i["number"] for i in state["issues"]] == [1] and state["issues_at"] == issues_at


def test_app_js_refreshes_queue_on_load():
    from importlib import resources
    js = resources.files("software_factory").joinpath("static/app.js").read_text()
    assert "Press Refresh queue to load issues." not in js
    assert "Loading issues from GitHub" in js
    lines = js.splitlines()
    # The queue is read once per page load, when the first list of repositories arrives: not on reconnects.
    hub = lines[lines.index("function applyHub(hub) {"):lines.index("function onEvent(evt) {")]
    assert "  const first = !S.booted;" in hub and "  if (first) loadQueue(true);" in hub
    load = lines[lines.index("function loadQueue(always) {"):][:6]
    assert any("refreshQueue().catch((e) => toast(e.message))" in line for line in load)
    onopen = [line for line in lines if "es.onopen" in line or "es.onerror" in line]
    assert onopen and not any("refresh" in line.lower() for line in onopen)


def test_top_bar_icon_buttons_have_names():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    html = static.joinpath("index.html").read_text()
    js = static.joinpath("app.js").read_text()
    actions = html[html.index('<div class="top-actions">'):html.index("</header>")]
    assert 'id="run-queue"' not in html and 'id="refresh"' not in html
    for button_id, svgs in (("auto-refresh", 2), ("bell", 2), ("install", 1)):
        start = actions.index(f'<button id="{button_id}"')
        button = actions[start:actions.index("</button>", start)]
        tag = button[:button.index(">") + 1]
        assert re.search(r'class="[^"]*\bicon\b', tag), button_id
        assert re.search(r'aria-label="[^"]+"', tag) and re.search(r'title="[^"]+"', tag), button_id
        assert len(re.findall(r'<svg [^>]*aria-hidden="true"', button)) == svgs, button_id
        # nothing visible but the icons
        assert not re.sub(r"<[^>]*>", "", button[len(tag):]).strip(), button_id
    assert 'class="i-auto"' in actions and 'class="i-auto-off"' in actions
    assert re.search(r'<button id="auto-refresh"[^>]*aria-pressed="false"[^>]*disabled', actions)
    assert re.search(r'<button id="install"[^>]*\shidden[\s>]', actions)
    assert "Install app" not in actions
    assert 'class="i-bell"' in actions and 'class="i-bell-off"' in actions
    assert 'id="bell-text"' not in html and "bell-text" not in js
    css = static.joinpath("app.css").read_text()
    rule = re.search(r"^button\.icon \{([^}]*)\}", css, re.M).group(1)
    width = int(re.search(r"\bwidth: (\d+)px", rule).group(1))
    height = int(re.search(r"\bheight: (\d+)px", rule).group(1))
    assert width == height >= 32 and "padding: 0" in rule
    assert ".draining" not in css and "#run-queue" not in css
    # on and off differ by which icon shows, not only by colour
    assert re.search(r"\.auto\.on \.i-auto-off[^{]*\{ display: none; \}", css)
    assert re.search(r"\.auto\.on \.i-auto \{ display: block; \}", css)
    assert re.search(r"\.bell\.blocked \{[^}]*dashed", css)
    narrow = css[css.index("@media (max-width: 900px)"):]
    narrow = narrow[:narrow.index("\n}\n")]
    assert ".bell span" not in narrow and "#install { display: none; }" in narrow


def test_settings_link_is_an_icon_at_every_width():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    html = static.joinpath("index.html").read_text()
    actions = html[html.index('<div class="top-actions">'):html.index("</header>")]
    start = actions.index('<a id="settings-link"')
    link = actions[start:actions.index("</a>", start)]
    tag = link[:link.index(">") + 1]
    assert 'href="#/settings"' in tag and re.search(r'title="Settings[^"]*"', tag)
    assert "label" not in re.search(r'class="([^"]*)"', tag).group(1)
    label = re.search(r'aria-label="([^"]*)"', tag)
    assert label is None or label.group(1) == "Settings"
    assert link.count("<svg") == 1 and len(re.findall(r'<svg [^>]*aria-hidden="true"', link)) == 1
    assert 'class="i-gear"' in link
    assert '<span class="visually-hidden">Settings</span>' in link
    css = static.joinpath("app.css").read_text()
    medias, base, rest = [], [], css
    while "@media" in rest:
        before, rest = rest.split("@media", 1)
        base.append(before)
        end = rest.index("\n}\n")
        medias.append("@media" + rest[:end])
        rest = rest[end:]
    base = "".join(base) + rest
    for media in medias:
        assert ".i-gear" not in media and "#settings-link .label" not in media
        for selector, body in re.findall(r"([^{}]*)\{([^}]*)\}", media):
            if "settings-link" in selector:
                assert "visually-hidden" not in selector and "display" not in body, selector
    rule = re.search(r"^\.top-actions a#settings-link, \.embedded \.subbar a#settings-link \{([^}]*)\}", base,
                     re.M).group(1)
    assert "width: 34px" in rule and "height: 34px" in rule and "padding: 0" in rule
    phone = next(m for m in medias
                 if m.startswith("@media (max-width: 600px), (max-width: 900px) and (max-height: 500px)"))
    rule = re.search(r"a#settings-link \{([^}]*)\}", phone).group(1)
    assert "width: 44px" in rule and "height: 44px" in rule
    gear = re.search(r"^\.i-gear \{([^}]*)\}", base, re.M).group(1)
    assert "display: none" not in gear


def test_suggestion_card_icon_buttons_css():
    import re
    from importlib import resources
    css = resources.files("software_factory").joinpath("static/app.css").read_text()
    medias, base, rest = [], [], css
    while "@media" in rest:
        before, rest = rest.split("@media", 1)
        base.append(before)
        end = rest.index("\n}\n")
        medias.append("@media" + rest[:end])
        rest = rest[end:]
    base = "".join(base) + rest
    rule = re.search(r"^\.card\.suggestion \.actions button\.icon \{([^}]*)\}", base, re.M).group(1)
    assert "width: 24px" in rule and "height: 24px" in rule
    phone = next(m for m in medias
                 if m.startswith("@media (max-width: 600px), (max-width: 900px) and (max-height: 500px)"))
    rule = re.search(r"\.card\.suggestion \.actions button\.icon \{([^}]*)\}", phone).group(1)
    assert "width: 44px" in rule and "height: 44px" in rule
    # the top bar's icon buttons keep their own size
    rule = re.search(r"^button\.icon \{([^}]*)\}", base, re.M).group(1)
    assert "width: 34px; height: 34px" in rule


def test_act_keeps_icon_button_children():
    from importlib import resources
    js = resources.files("software_factory").joinpath("static/app.js").read_text()
    start = js.index("async function act(")
    body = js[start:js.index("\n}\n", start)]
    assert 'classList.contains("icon")' in body and '"busy"' in body and "aria-busy" in body
    assert body.count('textContent = "…"') == 1
    icon_branch = body[body.index("if (icon) {"):body.index("} else {")]
    assert "textContent" not in icon_branch
    assert "toast(e.message)" in body
    assert "innerHTML" not in js
    # disabling the button drops keyboard focus: act() puts it back, so no caller needs its own workaround
    for part in ("document.activeElement", "isConnected", "data-focus", "preventScroll: true"):
        assert part in body, part
    start = js.index("function jobCard(")
    card = js[start:js.index("\n}\n", start)]
    pause = card[card.index("pause ? h(\"button\""):card.index("stagePill(job)")]
    assert "document.activeElement" not in pause and "querySelector" not in pause
    assert "focus: `pause-${job.id}`" in pause


def test_act_restores_keyboard_focus():
    import shutil
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    stubs = """
const toasts = [];
function toast(msg) { toasts.push(msg); }
const document = { body: { name: "body" }, activeElement: null, all: [],
  querySelectorAll(sel) { return this.all.filter((el) => `[data-focus="${el.key}"]` === sel); } };
function button(name, { key = null, connected = true, disabled = false } = {}) {
  return { name, key, isConnected: connected, disabled, textContent: name, focused: null,
    classList: { contains: () => false, add() {}, remove() {} },
    getAttribute(attr) { return attr === "data-focus" ? this.key : null; },
    setAttribute() {}, removeAttribute() {},
    focus(opts) { document.activeElement = this; this.focused = opts; } };
}
async function run(b, { focused = true, during = (b) => { document.activeElement = document.body; }, fail = false,
                        others = [] } = {}) {
  document.all = others;
  document.activeElement = focused ? b : document.body;
  await act(b, async () => { during(b); if (fail) throw new Error("boom"); });
  const at = document.activeElement;
  return { active: at === document.body ? "body" : at && at.name, opts: at && at.focused,
           disabled: b.disabled, label: b.textContent };
}
"""
    cases = """
(async () => {
  const out = {};
  out.connected = await run(button("b"));
  const twin = button("twin", { key: "k" });
  out.twin = await run(button("b", { key: "k", connected: false }),
    { others: [button("off", { key: "k", disabled: true }), twin, button("later", { key: "k" })] });
  out.nokey = await run(button("b", { connected: false }), { others: [button("x", { key: "k" })] });
  out.nomatch = await run(button("b", { key: "k", connected: false }),
    { others: [button("off", { key: "k", disabled: true }), button("y", { key: "other" })] });
  const other = button("other");
  out.moved = await run(button("b"), { during: () => { document.activeElement = other; } });
  out.unfocused = await run(button("b"), { focused: false });
  out.fail = await run(button("b"), { fail: true });
  out.toasts = toasts;
  console.log(JSON.stringify(out));
})();
"""
    script = stubs + _app_js_declarations("act") + cases
    out = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out["connected"] == {"active": "b", "opts": {"preventScroll": True}, "disabled": False, "label": "b"}
    assert out["twin"]["active"] == "twin" and out["twin"]["opts"] == {"preventScroll": True}
    assert out["nokey"]["active"] == "body" and out["nomatch"]["active"] == "body"
    assert out["moved"]["active"] == "other" and out["moved"]["opts"] is None
    assert out["unfocused"]["active"] == "body"
    assert out["fail"] == {"active": "b", "opts": {"preventScroll": True}, "disabled": False, "label": "b"}
    assert out["toasts"] == ["boom"]


def test_top_bar_state_labels():
    from importlib import resources
    js = resources.files("software_factory").joinpath("static/app.js").read_text()
    for label in ("Auto-refresh on: click to turn off", "Auto-refresh off: click to turn on",
                  "Notifications on: click to turn off", "Notifications off: click to turn on",
                  "Notifications blocked by the browser"):
        assert f'"{label}"' in js
    for gone in ("Draining", "Run queue", "Refresh queue", "Notify me", '"Notifying"'):
        assert gone not in js


def test_app_js_issue_card_shows_blocked_reason_as_text():
    from importlib import resources
    js = resources.files("software_factory").joinpath("static/app.js").read_text()
    start = js.index("function issueCard(")
    body = js[start:js.index("\n}\n", start)]
    assert "issue.blocked" in body and 'h("div", { class: "why" }, issue.blocked)' in body
    assert "innerHTML" not in body


def test_app_js_rail_collapsible():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    js = static.joinpath("app.js").read_text()
    css = static.joinpath("app.css").read_text()
    assert 'recall("factory.rail")' in js and 'remember("factory.rail"' in js
    start = js.index("function renderRail(")
    body = js[start:js.index("\n}\n", start)]
    assert "aria-expanded" in body and "aria-controls" in body and '"rail-groups"' in body
    assert "innerHTML" not in body
    assert "S.railOpen" in body
    start = js.index("function toggleRail(")
    toggle = js[start:js.index("\n}\n", start)]
    assert "renderRail(" in toggle
    for bad in ("buildDetail", "renderDetail", "closeRunStream", "renderBoard(", "route(", "location.hash"):
        assert bad not in toggle, f"toggleRail calls {bad}"
    assert ".rail-collapsed" in css
    start = css.index("@media (max-width: 900px)")
    assert "rail-collapsed" in css[start:css.index("\n}\n", start)]


def _app_js_declarations(*names: str) -> str:
    """The source of top-level `const` and `function` declarations in app.js, for running them on their own."""
    from importlib import resources
    js = resources.files("software_factory").joinpath("static/app.js").read_text()
    out = []
    for name in names:
        if (start := js.find(f"\nfunction {name}(")) >= 0 or (start := js.find(f"\nasync function {name}(")) >= 0:
            out.append(js[start:js.index("\n}\n", start) + 3])
        else:
            start = js.index(f"\nconst {name} = ")
            out.append(js[start:js.index(";\n", start) + 2])
    return "".join(out)


def test_app_js_merging_column():
    import shutil

    from software_factory import notify
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    code = _app_js_declarations("RUNNING", "WAITING", "holdsSlot", "stopped", "onHold", "setAside", "bucket", "needsYou",
                                "mergeOrder", "ordinal", "mergeStatus")
    buckets = [{"stage": "merging"}, {"stage": "approved", "merge_after": 5}, {"stage": "approved"},
               {"stage": "merging", "error": "x"}, {"stage": "needs-human"}, {"stage": "cancelled"},
               {"stage": "merged"}, {"stage": "build"}, {"stage": "on-hold"},
               {"stage": "paused", "resume_stage": "build"}]
    line = [{"id": "002-b", "stage": "merging", "merge_position": 2},
            {"id": "001-a", "stage": "approved", "merge_after": 5, "merge_position": None},
            {"id": "004-d", "stage": "merging", "merge_position": 0, "merge_phase": "checks"},
            {"id": "003-c", "stage": "merging", "merge_position": 1}]
    statuses = [{"stage": "merging", "merge_position": 0, "merge_phase": "checks"},
                {"stage": "merging", "merge_position": 0, "merge_phase": "sync", "base": "main"},
                {"stage": "merging", "merge_position": 0, "merge_phase": None},
                {"stage": "merging", "merge_position": 1},
                {"stage": "merging", "merge_position": 2, "merge_waits_for": 46},
                {"stage": "approved", "merge_after": 5}, {"stage": "merging"}, {"stage": "build"},
                {"stage": "merging", "merge_position": 1, "merge_phase": "base", "merge_hold": {
                    "base": "main", "commit": "abc1234def", "since": "t", "checks": [
                        {"name": "CI / tests", "url": "https://x/runs/1"}, {"name": "lint", "url": None}]}},
                {"stage": "merging", "merge_position": 1, "merge_phase": "base", "merge_hold": {
                    "base": "main", "commit": "abc1234def", "since": "t", "checks": [
                        {"name": "deploy", "url": None}]}}]
    parity = [{"stage": "needs-info"}, {"stage": "needs-human"}, {"stage": "approved", "pr": 7},
              {"stage": "build", "error": "boom"}, {"stage": "cancelled"}, {"stage": "build"},
              {"stage": "approved", "pr": 7, "merge_after": 3}, {"stage": "merging", "merge_position": 1},
              {"stage": "on-hold"}, {"stage": "paused", "resume_stage": "build"}]
    script = (code + "console.log(JSON.stringify({"
              f"buckets: {json.dumps(buckets)}.map(bucket),"
              f"order: {json.dumps(line)}.sort(mergeOrder).map((j) => j.id),"
              f"statuses: {json.dumps(statuses)}.map(mergeStatus),"
              "ordinals: [1, 2, 3, 4, 11, 12, 13, 21, 22, 23, 101, 111].map(ordinal),"
              "slots: [holdsSlot({stage: 'merging', merge_position: 0}), holdsSlot({stage: 'merging', merge_position: 1})],"
              f"needs: {json.dumps(parity)}.map(needsYou),"
              "}));")
    out = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out["buckets"] == ["merging", "merging", "waiting", "waiting", "waiting", "waiting", "done", "running",
                              "held", "waiting"]  # a held job shows as its issue in the Queue, not as a card
    assert out["order"] == ["004-d", "003-c", "002-b", "001-a"]
    assert out["statuses"] == [
        {"tone": "info", "text": "Merging now · waiting for the checks"},
        {"tone": "info", "text": "Merging now · bringing in main"},
        {"tone": "info", "text": "Merging now"},
        {"tone": "idle", "text": "Waiting for its turn (2nd)"},
        {"tone": "idle", "text": "Waits for #46 to merge first"},
        {"tone": "idle", "text": "Merges after #5"},
        None, None,
        {"tone": "idle", "text": "Waiting for main's checks · CI / tests, lint", "url": "https://x/runs/1"},
        {"tone": "idle", "text": "Waiting for main's checks · deploy", "url": None}]
    assert out["ordinals"] == ["1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "23rd", "101st",
                               "111th"]
    assert out["slots"] == [True, False]
    assert out["needs"] == [notify.needs_you(job) for job in parity]
    assert out["needs"][2] == "Approved: PR #7 is ready to merge" and out["needs"][6] is None
    assert out["needs"][9] is None  # paused: the person who paused it knows


def test_app_js_pause_labels():
    import shutil
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    code = _app_js_declarations("RUNNING", "STEPS", "stopped", "pausing", "setAside", "callToAction", "progress")
    jobs = [{"stage": "paused", "resume_stage": "build", "runs": [{"step": "spec"}]},
            {"stage": "spec", "active": True, "pause_requested": True, "runs": []},
            {"stage": "spec", "active": True, "pause_requested": False, "runs": []},
            {"stage": "build", "error": "boom", "pause_requested": True, "runs": []}]
    script = (code + f"const jobs = {json.dumps(jobs)};"
              "console.log(JSON.stringify({cta: jobs.map(callToAction), at: jobs.map((j) => progress(j))}));")
    out = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out["cta"][0] == {"tone": "idle", "text": "Paused before build"}
    assert out["cta"][1] == {"tone": "idle", "text": "Pausing after spec"}
    assert out["cta"][2] is None
    assert out["cta"][3]["text"] == "Stopped · resume to continue"
    assert out["at"][0] == {"at": 2, "tone": "idle"}  # at build, where it will resume
    assert out["at"][1] == {"at": 1, "tone": "info live"}


def test_app_js_card_pause_action():
    import shutil
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    code = _app_js_declarations("RUNNING", "PAUSABLE", "pausing", "cardPauseAction")
    jobs = [{"stage": "build", "active": True, "pause_requested": False},
            {"stage": "build", "active": True, "pause_requested": True},
            {"stage": "merging", "active": True},
            {"stage": "merging", "active": True, "pause_requested": True},
            {"stage": "build", "active": False},
            *({"stage": s, "active": False} for s in ("paused", "cancelled", "approved", "needs-human", "merged"))]
    script = code + f"console.log(JSON.stringify({json.dumps(jobs)}.map(cardPauseAction)));"
    out = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    pause, unpause = {"label": "Pause", "path": "pause"}, {"label": "Don't pause", "path": "unpause"}
    assert out == [pause, unpause, None, unpause, None, None, None, None, None, None]


def _run_app_js(names: tuple[str, ...], expr: str):
    """Run app.js's named declarations under node and return the JSON of `expr`."""
    import shutil
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    script = _app_js_declarations(*names) + f"console.log(JSON.stringify({expr}));"
    return json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)


def test_embed_mode():
    cases = ["?embed=vscode", "?x=1&embed=vscode", "", "?embed=", "?embed=VSCODE", "?embed=code", "?embedded=vscode"]
    out = _run_app_js(("embedMode",), f"{json.dumps(cases)}.map(embedMode)")
    assert out == [True, True, False, False, False, False, False]


AUTO_ON, AUTO_OFF = "Auto-refresh on: click to turn off", "Auto-refresh off: click to turn on"
SETTINGS_TIP = "Settings: this machine's repositories and server settings"


def test_app_js_auto_label():
    assert _run_app_js(("autoLabel",), "[autoLabel(true), autoLabel(false)]") == [AUTO_ON, AUTO_OFF]


def test_app_js_label_tip():
    stub = ("const stub = (attrs) => ({ attrs, setAttribute(k, v) { this.attrs[k] = String(v); },"
            " getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },"
            " removeAttribute(k) { delete this.attrs[k]; } });")
    expr = ("(() => {" + stub
            + f"const settings = stub({{ title: {json.dumps(SETTINGS_TIP)} }});"
              "labelTip(settings, settings.getAttribute('title'), true);"
            + f"const auto = stub({{ title: {json.dumps(AUTO_OFF)} }});"
              "labelTip(auto, auto.getAttribute('title'), true);"
              "labelTip(auto, autoLabel(true), true); labelTip(auto, autoLabel(false), true);"
              "const plain = stub({}); labelTip(plain, autoLabel(true), false);"
              "return [settings.attrs, auto.attrs, plain.attrs]; })()")
    out = _run_app_js(("autoLabel", "labelTip"), expr)
    assert out == [{"data-tip": SETTINGS_TIP}, {"data-tip": AUTO_OFF}, {"title": AUTO_ON}]


def test_app_js_tip_position():
    view, tip = {"width": 800, "height": 600}, {"width": 100, "height": 20}
    cases = [
        {"left": 300, "top": 10, "right": 334, "bottom": 44, "width": 34},  # room below
        {"left": 300, "top": 560, "right": 334, "bottom": 594, "width": 34},  # no room below: above
        {"left": 760, "top": 10, "right": 794, "bottom": 44, "width": 34},  # right edge
        {"left": 0, "top": 10, "right": 34, "bottom": 44, "width": 34},  # left edge
    ]
    out = _run_app_js(("tipPosition",),
                      f"{json.dumps(cases)}.map((a) => tipPosition(a, {json.dumps(tip)}, {json.dumps(view)}))")
    assert out == [{"left": 267, "top": 50}, {"left": 267, "top": 534}, {"left": 696, "top": 50},
                   {"left": 4, "top": 50}]


def test_app_js_tips_only_embedded():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    js = static.joinpath("app.js").read_text()
    start = js.index("\nif (EMBED) {\n")
    embed_block = js[start:js.index("\n}\n", start)]
    definition = js.index("\nfunction addTip(")
    calls = [i for i in range(len(js)) if js.startswith("addTip(", i) and not js.startswith("function addTip(", i - 9)]
    assert calls and all(start < i < start + len(embed_block) for i in calls), "addTip( called outside if (EMBED)"
    start = js.index("function renderAuto(")
    body = js[start:js.index("\n}\n", start)]
    assert "labelTip(btn, label, EMBED)" in body and ".title =" not in body
    start = js.index("\nfunction labelTip(")
    tips = js[start:js.index("\nfunction addTip(")]
    tips += js[definition:js.index("\n}\n", definition)]
    assert "innerHTML" not in tips and "textContent" in tips
    html = static.joinpath("index.html").read_text()
    for id_ in ("settings-link", "auto-refresh"):
        tag = html[html.index(f'id="{id_}"'):]
        assert "title=" in tag[:tag.index(">")]


def test_app_js_repo_label():
    cases = [["software-factory", 0, None], ["software-factory", 2, None], ["broken", 0, "boom"], ["repo", 2, "boom"]]
    out = _run_app_js(("repoLabel",), f"{json.dumps(cases)}.map((c) => repoLabel(...c))")
    assert out == ["software-factory", "software-factory (2)", "broken (can't load)", "repo (2) (can't load)"]


def test_app_js_repo_picker():
    names = ("RUNNING", "WAITING", "holdsSlot", "stopped", "onHold", "setAside", "bucket", "waitingIn",
             "repoLabel", "pickerRepo", "repoPicker")
    repos = {
        "a": {"path": "/r/a", "error": None, "jobs": {"1": {"stage": "needs-human"}, "2": {"stage": "build"}},
              "state": {"outside": [{"status": "needs-you"}]}},
        "b": {"path": "/r/b", "error": "can't read it", "jobs": {}, "state": None},
    }
    order = ["b", "a"]
    cases = [[order, repos, "a", None], [order, repos, None, "a"], [order, repos, None, "gone"],
             [order, repos, None, None], [order, repos, "gone", ""], [["a"], {"a": repos["a"]}, "a", None],
             [[], {}, None, "a"]]
    out = _run_app_js(names, f"{json.dumps(cases)}.map((c) => repoPicker(...c))")
    shown, remembered, unlisted, nothing, unknown, one, empty = out
    assert shown == {"options": [{"value": "b", "label": "b (can't load)"}, {"value": "a", "label": "a (2)"}],
                     "value": "a", "title": "/r/a"}
    assert remembered["value"] == "a"
    for picker in (unlisted, nothing, unknown):
        assert picker["value"] == "b" and picker["title"] == "/r/b\ncan't read it"
    assert one == {"options": [{"value": "a", "label": "a (2)"}], "value": "a", "title": "/r/a"}
    assert empty is None


def test_app_js_pick_address():
    import shutil
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    code = 'const S = { repo: "a", front: "graph" };' + _app_js_declarations("FRONT_VIEWS", "here", "frontRest",
                                                                               "pickAddress")
    script = code + ('const graph = [pickAddress("b"), pickAddress("my repo"), pickAddress("x/y")];'
                     'S.front = "board"; console.log(JSON.stringify([...graph, pickAddress("b")]));')
    out = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out == ["#/r/b/graph", "#/r/my%20repo/graph", "#/r/x%2Fy/graph", "#/r/b"]


def test_zoom_key():
    def key(k, ctrl=False, meta=False, alt=False, shift=False):
        return {"key": k, "ctrlKey": ctrl, "metaKey": meta, "altKey": alt, "shiftKey": shift}

    cases = [
        (key("="), False), (key("=", ctrl=True), False), (key("+", ctrl=True, shift=True), False),
        (key("-", ctrl=True), False), (key("0", ctrl=True), False),
        (key("=", meta=True), True), (key("+", meta=True), True), (key("-", meta=True), True),
        (key("0", meta=True), True),
        (key("=", meta=True), False), (key("-", ctrl=True), True),  # the other platform's modifier
        (key("=", ctrl=True, meta=True), False), (key("-", ctrl=True, meta=True), True),
        (key("=", ctrl=True, alt=True), False), (key("0", meta=True, alt=True), True),
        (key("a", ctrl=True), False), (key("1", meta=True), True),
    ]
    out = _run_app_js(("zoomKey",), f"{json.dumps(cases)}.map(([e, mac]) => zoomKey(e, mac))")
    assert out == [None, "in", "in", "out", "reset", "in", "in", "out", "reset",
                   None, None, None, None, None, None, None, None]


def test_app_js_review_message():
    out = _run_app_js(("reviewMessage",), "[reviewMessage('r', '1-x'), reviewMessage('r', '1-x', 'a/b.py'),"
                      " reviewMessage('r', '1-x', null)]")
    assert out == [{"type": "review", "repo": "r", "job": "1-x"},
                   {"type": "review", "repo": "r", "job": "1-x", "path": "a/b.py"},
                   {"type": "review", "repo": "r", "job": "1-x"}]


def test_app_js_pr_files_url():
    cases = ["https://github.com/o/r/pull/3", "https://github.com/o/r/pull/3/", None, "", 3]
    out = _run_app_js(("prFilesUrl",), f"{json.dumps(cases)}.map((u) => prFilesUrl(u))")
    assert out == ["https://github.com/o/r/pull/3/files"] * 2 + [None] * 3


def test_app_js_shutdown_question():
    repos = {"a": {"state": {"jobs": [{"active": True}, {"active": False}, {"active": "yes"}]}},
             "b": {"state": None},
             "c": {"state": {"jobs": [{"active": True}, {"active": True}, {}]}}}
    out = _run_app_js(("runningJobs", "shutdownQuestion"),
                      f"[runningJobs({json.dumps(repos)}), runningJobs({{}}), [0, 1, 3].map(shutdownQuestion)]")
    question = "Shut down the factory server? The menu bar icon closes too."
    assert out[0] == 3 and out[1] == 0
    assert out[2] == [question] + [
        f"{question} {n} job(s) are running; stopping the server cancels their steps, and you can resume them later."
        for n in (1, 3)]


def test_app_js_shutdown_button():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    js = static.joinpath("app.js").read_text()
    render = js[js.index("function renderServerSettings("):]
    render = render[:render.index("\n}\n")]
    button = render[render.index('h("button", { class: "danger"'):]
    assert "disabled: off || S.stopped" in button[:button.index("Shut down server…")]  # and once it's shut down
    body = js[js.index("async function shutDown("):]
    body = body[:body.index("\n}\n")]
    assert 0 <= body.index("ask(") < body.index('api("POST", "/api/shutdown"')
    assert "S.stopped = true" in body and "S.es.close()" in body and '$("stopped").hidden = false' in body
    # act() enables the button again when it's done; after a shutdown it stays disabled
    assert body.index("await act(button") < body.index("if (S.stopped) button.disabled = true")
    html = static.joinpath("index.html").read_text()
    stopped = html[html.index('id="stopped"'):]
    stopped = stopped[:stopped.index("</div>")]
    assert " hidden>" in stopped and "<code>factory serve</code>" in stopped


def test_app_js_review_changes_button():
    from importlib import resources
    js = resources.files("software_factory").joinpath("static/app.js").read_text()
    body = js[js.index("async function renderChanges("):]
    body = body[:body.index("\n}\n")]
    assert "innerHTML" not in body
    assert "postToParent(reviewMessage(S.repo, job.id))" in body
    assert "postToParent(reviewMessage(S.repo, job.id, f.path))" in body
    assert "openExternal(prFilesUrl(job.pr_url))" in body
    assert "inEditor && !f.binary" in body  # binary rows stay text
    assert "${inEditor}:${!!job.pr_url}" in body  # a new mode or PR rebuilds the section


def test_app_js_approve_escalation():
    def job(stage, *requests):
        return {"stage": stage, "requests": [{"step": s, "cause": c} for s, c in requests]}
    cases = [job("needs-human", ("approve", "escalate-paths")),
             job("needs-human", ("review", "rounds-used-up"), ("approve", "approver-escalate")),
             job("needs-human", ("review", "rounds-used-up")),
             job("needs-human", ("merging", "merge-unfixed")),
             job("needs-human", ("approve", "escalate-paths"), ("merging", "escalate-paths")),
             job("needs-human"),
             {"stage": "needs-human"},
             job("approved", ("approve", "escalate-paths"))]
    out = _run_app_js(("approveEscalation",), f"{json.dumps(cases)}.map(approveEscalation)")
    assert out == [True, True, False, False, False, False, False, False]


def test_theme_tokens():
    names = ("isColor", "THEME_MAP", "themeTokens")
    good = ["#fff", "#ffff", "#1e1e1e", "#1E1E1E80", "rgb(1, 2, 3)", "rgba(1 2 3 / 50%)", "hsl(120, 50%, 40%)",
            "hsla(120 50% 40% / .5)"]
    bad = [None, 3, "", "red", "var(--x)", "url(x)", "#ff", "#fffff", "#ggg", "rgb(1,2,3);color:red", "rgb(1,2,3",
           "calc(1px)", "rgb(" + "1," * 40 + "1)", "#fff;", "RGB(1,2,3)"]
    assert _run_app_js(names, f"{json.dumps(good + bad)}.map(isColor)") == [True] * len(good) + [False] * len(bad)

    colors = {"editor.background": "#1e1e1e", "foreground": "#cccccc", "button.background": "not a colour",
              "sideBar.background": "var(--x)", "contrastBorder": "red", "panel.border": "#333",
              "textLink.foreground": "url(x)", "focusBorder": "rgb(0, 120, 212)", "descriptionForeground": 7}
    out = _run_app_js(names, f"themeTokens('dark', {json.dumps(colors)})")
    assert out == {"scheme": "dark", "tokens": {
        "--bg": "#1e1e1e", "--tray": "#1e1e1e", "--panel": "#1e1e1e", "--border": "#333", "--text": "#cccccc",
        "--accent": "rgb(0, 120, 212)"}}  # invalid colours dropped, each token falls back down its list
    assert set(_run_app_js(names, "Object.keys(THEME_MAP)")) == {
        "--bg", "--tray", "--panel", "--panel-2", "--border", "--text", "--muted", "--accent", "--accent-soft"}

    kinds = ["light", "dark", "high-contrast", "high-contrast-light"]
    out = _run_app_js(names, f"{json.dumps(kinds)}.map((k) => themeTokens(k))")
    assert out == [{"scheme": s, "tokens": {}} for s in ("light", "dark", "dark", "light")]
    refused = "[themeTokens('sepia', {}), themeTokens(undefined, {}), themeTokens('Dark', {}), themeTokens('dark', null)," \
              " themeTokens('dark', []), themeTokens('dark', 'x'), themeTokens('dark', 3)]"
    assert _run_app_js(names, refused) == [None] * 7


def test_accept_message_origins():
    names = ("isColor", "THEME_MAP", "themeTokens", "acceptMessage")
    setup = ("(() => { const parent = {}, self = {}; const theme = { type: 'theme', kind: 'dark', colors: {} };"
             " const at = (origin, data = theme, source = parent, p = parent, s = self) =>"
             " acceptMessage({ origin, data, source }, p, s) !== null;"
             " return [at('vscode-webview://abc'), at('https://x'), at(null), at(''), at('vscode-webview://'),"
             " at('VSCODE-WEBVIEW://abc'), at('vscode-file://x'), at('vscode-webview://abc', theme, {}),"
             " at('vscode-webview://abc', theme, parent, parent, parent),"
             " at('vscode-webview://abc', { type: 'open', url: 'https://x' }), at('vscode-webview://abc', 'theme'),"
             " at('vscode-webview://abc', null), at('vscode-webview://abc', { type: 'theme', kind: 'sepia' }),"
             " at('vscode-webview://abc', { type: 'theme', kind: 'light', colors: [] }),"
             " at('vscode-webview://abc', { type: 'theme', kind: 'light' })]; })()")
    assert _run_app_js(names, setup) == [True, False, False, False, False, False, False, False, False, False, False,
                                         False, False, False, True]


def test_app_js_accept_job_tab():
    names = ("isColor", "THEME_MAP", "themeTokens", "acceptMessage", "JOB_ID", "validRepoName", "validJobTab")
    good = [{"repo": "my repo", "job": "012-fix-it"}, {"repo": None, "job": None}, {"repo": "r" * 100, "job": "a"}]
    bad = [{"repo": "r", "job": None}, {"repo": None, "job": "012-x"}, {"repo": 3, "job": "012-x"},
           {"repo": "r", "job": 12}, {"repo": "r" * 101, "job": "012-x"}, {"repo": "", "job": "012-x"},
           {"repo": "a\nb", "job": "012-x"}, {"repo": "r", "job": "../x"}, {"repo": "r", "job": "a/b"},
           {"repo": "r", "job": "a" * 121}, {"repo": "r"}, {}]
    messages = [{"type": "jobTab", **m} for m in good + bad]
    setup = (f"(() => {{ const parent = {{}}; const at = (data, origin = 'vscode-webview://abc') =>"
             f" acceptMessage({{ origin, data, source: parent }}, parent, {{}}) !== null;"
             f" return [...{json.dumps(messages)}.map((m) => at(m)),"
             f" at({{ type: 'jobTab', repo: 'r', job: 'j' }}, 'https://x')]; }})()")
    assert _run_app_js(names, setup) == [True] * len(good) + [False] * (len(bad) + 1)


PAGE_COMMENT = {"id": "c-1", "path": "src/a b.py", "line": 3, "end_line": None, "side": "new", "commit": "a" * 40,
                "text": "<img src=x onerror=alert(1)>"}


def test_app_js_accept_comments():
    names = ("isColor", "THEME_MAP", "themeTokens", "acceptMessage", "JOB_ID", "validRepoName", "validJobTab",
             "validComments", "validComment")
    ok = {"type": "comments", "repo": "my repo", "job": "012-fix-it"}
    good = [{**ok, "comments": []}, {**ok, "comments": [PAGE_COMMENT, {**PAGE_COMMENT, "id": "A-" + "b" * 62,
                                                                      "end_line": 3, "side": "old", "text": ""}]},
            {**ok, "comments": [{**PAGE_COMMENT, "end_line": 9, "extra": 1}]}]
    bad = [ok, {**ok, "comments": "x"}, {**ok, "comments": {}}, {**ok, "repo": "", "comments": []},
           {**ok, "repo": "a\nb", "comments": []}, {**ok, "job": "../x", "comments": []},
           {**ok, "comments": [PAGE_COMMENT, None]}, {**ok, "comments": [[PAGE_COMMENT]]},
           *({**ok, "comments": [{**PAGE_COMMENT, **change}]} for change in (
               {"id": ""}, {"id": "a b"}, {"id": "x" * 65}, {"id": 3}, {"path": ""}, {"path": "a\u0000b"}, {"path": 3},
               {"line": 0}, {"line": 1.5}, {"line": "3"}, {"end_line": 2}, {"end_line": 3.5}, {"side": "both"},
               {"side": None}, {"commit": "A" * 40}, {"commit": "a" * 39}, {"commit": None}, {"text": None},
               {"text": 3}))]
    good_comment_only = {k: v for k, v in PAGE_COMMENT.items() if k != "end_line"}
    bad.append({**ok, "comments": [good_comment_only]})  # end_line must be there, null for one line
    setup = (f"(() => {{ const parent = {{}}; const at = (data, origin = 'vscode-webview://abc') =>"
             f" acceptMessage({{ origin, data, source: parent }}, parent, {{}}) !== null;"
             f" return [...{json.dumps(good + bad)}.map((m) => at(m)), at({json.dumps(good[0])}, 'https://x')]; }})()")
    assert _run_app_js(names, setup) == [True] * len(good) + [False] * (len(bad) + 1)


EXTENSION_STATES = ["current", "available", "updating", "updated", "failed", "hand-built"]


def test_app_js_accepts_extension_messages():
    names = ("isColor", "THEME_MAP", "themeTokens", "acceptMessage", "EXTENSION_STATES", "validExtension")
    good = [*({"state": s} for s in EXTENSION_STATES if s != "failed"),
            {"state": "failed", "detail": "boom"}, {"state": "failed", "detail": ""}]
    bad = [{"state": "sideways"}, {"state": "Current"}, {}, {"state": "failed"}, {"state": "failed", "detail": 3},
           {"state": "failed", "detail": None}, {"state": "current", "detail": "x"}, {"state": "updated", "detail": ""}]
    messages = [{"type": "extension", **m} for m in good + bad]
    setup = (f"(() => {{ const parent = {{}}; const at = (data, origin = 'vscode-webview://abc', p = parent) =>"
             f" acceptMessage({{ origin, data, source: parent }}, p, {{}}) !== null;"
             f" return [...{json.dumps(messages)}.map((m) => at(m)),"
             f" at({{ type: 'extension', state: 'current' }}, 'https://x'),"
             f" at({{ type: 'extension', state: 'current' }}, 'vscode-webview://abc', {{}})]; }})()")
    assert _run_app_js(names, setup) == [True] * len(good) + [False] * (len(bad) + 2)


def test_app_js_extension_section():
    names = ("EXTENSION_STATES", "MAX_DETAIL", "cutDetail", "extensionSection")
    cases = [{"state": s} for s in EXTENSION_STATES if s != "failed"]
    cases += [{"state": "failed", "detail": "factory: code failed: <b>boom</b>"}, {"state": "failed", "detail": "😀" * 600}]
    out = _run_app_js(names, f"{json.dumps(cases)}.map(extensionSection)")
    assert out == [
        {"text": "The VS Code extension is up to date.", "button": None, "busy": False},
        {"text": "A newer build of the extension is available.", "button": "update", "busy": False},
        {"text": "Updating the extension…", "button": "update", "busy": True},
        {"text": "Updated. Reload the window to use the new build.", "button": "reload", "busy": False},
        {"text": "This extension was built by hand. Update it with factory vscode.", "button": None, "busy": False},
        {"text": "Couldn't update the extension: factory: code failed: <b>boom</b>", "button": "update", "busy": False},
        {"text": "Couldn't update the extension: " + "😀" * 500, "button": "update", "busy": False},
    ]


def test_app_js_comment_place():
    cases = [PAGE_COMMENT, {**PAGE_COMMENT, "end_line": 7}, {**PAGE_COMMENT, "side": "old"},
             {**PAGE_COMMENT, "line": 1, "end_line": 2, "side": "old"}]
    assert _run_app_js(("commentPlace",), f"{json.dumps(cases)}.map(commentPlace)") == [
        "src/a b.py:3", "src/a b.py:3-7", "src/a b.py:3 (old side)", "src/a b.py:1-2 (old side)"]


def test_app_js_earlier_round():
    base, head = "b" * 40, "c" * 40
    shas = {"base": base, "head": head}
    calls = [({**PAGE_COMMENT, "commit": head}, shas), ({**PAGE_COMMENT, "commit": base}, shas),
             ({**PAGE_COMMENT, "side": "old", "commit": base}, shas), ({**PAGE_COMMENT, "side": "old", "commit": head}, shas),
             (PAGE_COMMENT, None)]  # before /changes has loaded, nothing is marked
    out = _run_app_js(("earlierRound",), f"{json.dumps(calls)}.map(([c, s]) => earlierRound(c, s))")
    assert out == [False, True, False, True, False]


def test_app_js_sent_comments_drop_id():
    out = _run_app_js(("sentComments",), f"sentComments({json.dumps([PAGE_COMMENT, {**PAGE_COMMENT, 'id': 'c-2'}])})")
    want = {k: v for k, v in PAGE_COMMENT.items() if k != "id"}
    assert out == [want, want]
    assert _run_app_js(("sentComments",), "sentComments([])") == []


def test_app_js_merge_note():
    assert _run_app_js(("unsentNote",), "[0, 1, 3].map(unsentNote)") == [
        None, "This job has 1 unsent comment. Merging doesn't send them.",
        "This job has 3 unsent comments. Merging doesn't send them."]


def test_app_js_comments_only_when_embedded():
    from importlib import resources
    js = resources.files("software_factory").joinpath("static/app.js").read_text()

    def body(name: str) -> str:
        start = js.index(f"\nfunction {name}(")
        return js[start:js.index("\n}\n", start)]

    # asking, listing and counting all wait for an embedded page whose parent has spoken
    assert "if (!(EMBED && parentOrigin) || !S.selected) return;" in body("askComments")
    assert "if (!(EMBED && parentOrigin)) return [];" in body("unsentComments")
    render = body("renderComments")
    assert "const known = EMBED && parentOrigin && S.comments" in render and "if (!known) return fill(el);" in render
    assert "innerHTML" not in render and "c.text" in render
    assert 'postToParent({ type: "deleteComment", repo: S.repo, job: job.id, id: c.id })' in render
    assert "postToParent(reviewMessage(S.repo, job.id, reviewPath(c)))" in render
    # Send: the comments go with the text, and commentsSent only after the server took them
    actions = body("renderActions")
    send = actions[actions.index("const sendFeedback"):]
    assert send.index('await post("feedback"') < send.index('postToParent({ type: "commentsSent"')
    assert "allowEmpty: () => unsentComments(job).length > 0" in actions
    assert "unsentNote(unsentComments(job).length)" in actions
    assert 'if (!ta.value.trim() && !allowEmpty()) throw new Error("Write something first.");' in body("textForm")
    # a comments message is kept only for the job the page shows
    assert 'msg.type === "comments" && msg.repo === S.repo && msg.job === S.selected' in js
    assert 'h("div", { id: "d-actions", class: "actions" }),\n      h("div", { id: "d-comments" })' in js


def test_app_js_editor_job():
    names = ("jobAddress", "editorJob")
    repos = {"my repo": {"jobs": {"012-fix-it": {"id": "012-fix-it", "issue": 12, "title": "Fix it"}}},
             "empty": {"jobs": {}}, "loading": {}}
    want = {"type": "openJob", "repo": "my repo", "job": "012-fix-it", "issue": 12, "title": "Fix it"}
    calls = [("#/r/my%20repo/job/012-fix-it", "vscode-webview://abc", None),
             ("#/r/my%20repo/job/012-fix-it", "vscode-webview://abc", "other"),
             ("#/r/my%20repo/job/012-fix-it", None, None),
             ("#/r/my%20repo/job/012-fix-it", "vscode-webview://abc", "012-fix-it"),
             ("#/r/my%20repo", "vscode-webview://abc", None),
             ("#/r/my%20repo/graph", "vscode-webview://abc", None),
             ("#/r/my%20repo/job/013-other", "vscode-webview://abc", None),
             ("#/r/empty/job/012-fix-it", "vscode-webview://abc", None),
             ("#/r/loading/job/012-fix-it", "vscode-webview://abc", None),
             ("#/r/nope/job/012-fix-it", "vscode-webview://abc", None),
             ("#/r/%E0%A4%A/job/012-fix-it", "vscode-webview://abc", None),
             ("#/r/toString/job/constructor", "vscode-webview://abc", None),
             ("#/settings", "vscode-webview://abc", None)]
    out = _run_app_js(names, f"{json.dumps(calls)}.map(([h, o, s]) => editorJob(h, o, {json.dumps(repos)}, s))")
    assert out == [want, want] + [None] * (len(calls) - 2)


def test_app_js_job_tab_mode():
    cases = ["?embed=vscode&tab=job", "?tab=job&embed=vscode", "?embed=vscode", "?tab=job", "?embed=code&tab=job",
             "?embed=vscode&tab=board", "?embed=vscode&tab=JOB", ""]
    out = _run_app_js(("embedMode", "jobTabMode"), f"{json.dumps(cases)}.map(jobTabMode)")
    assert out == [True, True, False, False, False, False, False, False]


def test_job_tab_hides_the_subbar():
    from importlib import resources
    css = resources.files("software_factory").joinpath("static/app.css").read_text()
    medias, base, rest = [], [], css
    while "@media" in rest:
        before, rest = rest.split("@media", 1)
        base.append(before)
        end = rest.index("\n}\n")
        medias.append("@media" + rest[:end])
        rest = rest[end:]
    base = "".join(base) + rest
    rule = re.search(r"^\.job-tab #subbar \{([^}]*)\}", base, re.M)
    assert rule and "display: none" in rule.group(1)
    for selector, body in re.findall(r"([^{}]*)\{([^}]*)\}", base + "".join(m.split("{", 1)[1] for m in medias)):
        if "subbar" in selector and "display: none" in body:
            assert ".job-tab" in selector, selector  # the embedded board and the plain page keep the subbar


def test_external_url():
    page = "http://127.0.0.1:8765"
    hrefs = ["https://github.com/o/r/issues/1", "http://github.com/o/r", f"{page}/api/x", "/api/x", "job/1",
             "https://[", "javascript:alert(1)", "https://127.0.0.1:8765/x"]
    out = _run_app_js(("externalUrl",), f"{json.dumps(hrefs)}.map((h) => externalUrl(h, {json.dumps(page)}))")
    assert out == ["https://github.com/o/r/issues/1", None, None, None, None, None, None, "https://127.0.0.1:8765/x"]


def test_static_has_no_native_dialogs():
    import re
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    native = re.compile(r"(?<![\w.])(?:(?:window|self|globalThis|top|parent)\.)?(?:confirm|alert|prompt)\s*\(")
    files = [p for p in Path(str(static)).rglob("*") if p.suffix in (".js", ".html")]
    assert any(p.name == "app.js" for p in files)
    for path in files:
        assert not native.search(path.read_text()), path


def test_paused_stage_and_store_pause():
    from software_factory import store
    assert "paused" in store.WAITING and "paused" not in RUNNING
    for step in ("intake", "spec", "build", "review", "approve"):
        assert "paused" in TRANSITIONS[step]
    assert "paused" not in TRANSITIONS["merging"]
    assert TRANSITIONS["paused"] == {*RUNNING, "rejected"}

    job = {"id": "001-x", "stage": "merging", "resume_stage": None, "pause_requested": True, "ended": None,
           "round": 1}
    store.pause(job, "approve")  # approve sent it on to merging: held before merging
    assert job["stage"] == "paused" and job["resume_stage"] == "merging" and job["ended"]
    assert not job["pause_requested"]
    move(job, "merging")
    assert job["resume_stage"] is None and job["ended"] is None

    job.update(stage="build", pause_requested=True)
    with pytest.raises(Refused):
        store.pause(job, "merging")  # merging → build can't be held
    with pytest.raises(Refused):
        store.pause({**job, "stage": "needs-human"}, "build")  # not a running stage
    assert job["stage"] == "build" and job["pause_requested"]
    move(job, "rejected")
    assert not job["pause_requested"]


def test_app_js_auto_stat():
    import shutil
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    base = {"on": True, "interval": 60, "issues_interval": 0, "checked_at": None, "slow": False, "paused_until": None}
    cases = [base, {**base, "issues_interval": 7, "checked_at": "2026-01-01T00:00:00Z"},
             {**base, "interval": 300, "slow": True}, {**base, "paused_until": 4102444800},
             {**base, "paused_until": 1000}, {k: base[k] for k in ("on", "interval", "issues_interval", "checked_at")}]
    script = ("const h = (tag, attrs, ...children) => children.map((c) => Array.isArray(c) ? c.join('') : c).join(' | ');"
              + _app_js_declarations("autoStat") + f"console.log(JSON.stringify({json.dumps(cases)}.map(autoStat)));")
    out = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out[0] == out[4] == out[5] == "every 60s | waiting for first check"  # a pause that is over isn't shown
    assert out[1].startswith("issues every 7s · full check every 60s | checked ")
    assert out[2] == "every 300s | GitHub limit low · waiting for first check"
    assert out[3].startswith("GitHub limit used up | checks resume ")


def test_app_js_render_stats_order():
    import shutil
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    base = {"on": True, "interval": 60, "issues_interval": 0, "checked_at": None, "slow": False, "paused_until": None}
    autos = [base, {**base, "issues_interval": 7, "checked_at": "2026-01-01T00:00:00Z"},
             {**base, "interval": 300, "slow": True}, {**base, "paused_until": 4102444800}, {**base, "on": False}]
    states = [{"auto": a} for a in autos] + [{}, None]
    script = ("const h = (tag, attrs, ...children) => ({tag, cls: attrs.class,"
              " text: children.map((c) => typeof c === 'object' ? c.text : c).join(' | ')});"
              "let kids = null; const fill = (el, ...k) => { kids = k.filter((c) => c != null); };"
              "const $ = (id) => id; const renderAuto = () => {}; const renderBaseChecks = () => {};"
              "const tokens = (t) => t.tokens; const fmtN = (n) => String(n); const fmtUSD = (n) => `$${n}`;"
              "let S = {jobs: {a: {totals: {cost_usd: 1.5, tokens: 1200}}}, state: null};"
              + _app_js_declarations("autoStat", "renderStats")
              + f"console.log(JSON.stringify({json.dumps(states)}.map((st) => {{ S.state = st; renderStats(); return kids; }})));")
    out = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    expected = ["every 60s | waiting for first check", "issues every 7s · full check every 60s | checked ",
                "every 300s | GitHub limit low · waiting for first check", "GitHub limit used up | checks resume "]
    for kids, text in zip(out[:4], expected):
        assert len(kids) == 3
        assert kids[0]["cls"] == "stat" and kids[0]["text"].startswith(text)
        assert kids[1] == {"tag": "div", "cls": "stat tokens", "text": "1200 | tokens"}
        assert kids[2] == {"tag": "div", "cls": "stat", "text": "$1.5 | API-equivalent"}
    for kids in out[4:6]:  # Auto-refresh off or missing: nothing takes its place
        assert [k["cls"] for k in kids] == ["stat tokens", "stat"] and kids[1]["text"].endswith("API-equivalent")
    assert out[6] == []


def test_app_js_base_pill():
    import shutil
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    run = "https://github.com/o/r/actions/runs/1"
    tests = {"name": "CI / tests", "url": run}
    cases = [
        None,
        {"branch": "main", "verdict": "PASS", "failed": []},
        {"branch": "main", "verdict": "NONE", "failed": []},
        {"branch": "main", "verdict": "PENDING", "failed": []},
        {"branch": "main", "verdict": "FAIL", "failed": [tests]},
        {"branch": "main", "verdict": "FAIL", "failed": [tests, {"name": "lint", "url": None}, {"name": "e2e"}]},
        {"branch": "main", "verdict": "PENDING", "failed": [tests]},
        {"branch": "main", "verdict": "FAIL", "failed": [tests, {"name": "lint"}], "stale": True},
        {"branch": "main", "verdict": "PENDING", "failed": [tests], "stale": True},
        {"branch": "main", "verdict": "FAIL", "failed": [], "stale": True},
        {"branch": "main", "verdict": "FAIL", "failed": [{"name": "x", "url": "javascript:alert(1)"}]},
        {"branch": "main", "verdict": "FAIL", "failed": [{"name": "x", "url": None}]},
        {"branch": "main", "verdict": "FAIL", "failed": [{"name": "x", "url": ""}]},
        {"branch": "develop", "verdict": "FAIL", "failed": [{"name": "build", "url": "HTTP://ci.example/1"}]},
    ]
    script = (_app_js_declarations("basePill")
              + f"console.log(JSON.stringify({json.dumps(cases)}.map(basePill)));")
    out = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out[:4] == [None, None, None, None]
    assert out[4] == {"tone": "bad", "text": "main failing: CI / tests", "short": "main failing",
                      "label": "main's checks are failing: CI / tests", "url": run}
    assert out[5] == {"tone": "bad", "text": "main failing: CI / tests +2", "short": "main failing",
                      "label": "main's checks are failing: CI / tests, lint, e2e", "url": run}
    assert out[6] == {"tone": "bad", "text": "main failing: CI / tests · running", "short": "main failing",
                      "label": "main's checks are failing: CI / tests (others still running)", "url": run}
    assert out[7] == {"tone": "stale", "text": "main: CI / tests +1 failed · stale", "short": "main · stale",
                      "label": "main's checks couldn't be read just now; at the last read these failed: CI / tests, lint",
                      "url": run}
    assert out[8]["tone"] == "stale" and out[8]["text"] == "main: CI / tests failed · stale"  # stale wins over running
    assert out[9] is None
    assert [p["url"] for p in out[10:13]] == [None, None, None]
    assert out[13] == {"tone": "bad", "text": "develop failing: build", "short": "develop failing",
                       "label": "develop's checks are failing: build", "url": "HTTP://ci.example/1"}


def test_top_bar_shows_base_checks():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    html = static.joinpath("index.html").read_text()
    js = static.joinpath("app.js").read_text()
    css = static.joinpath("app.css").read_text()
    topbar = html[html.index('<header class="topbar">'):html.index("</header>")]
    assert '<div class="base-checks" id="base-checks"></div>' in topbar
    assert topbar.index('id="base-checks"') < topbar.index('id="stats"')  # its own slot, not inside the stats
    start = js.index("\nfunction onEvent(")
    assert 'evt.type === "base_checks"' in js[start:js.index("\n}\n", start)]
    start = js.index("\nfunction renderStats(")
    assert "renderBaseChecks();" in js[start:js.index("if (!st)", start)]  # also when no state has loaded
    start = js.index("\nfunction renderBaseChecks(")
    assert "innerHTML" not in js[start:js.index("\n}\n", start)]

    def block(query):
        start = css.index(f"@media {query} {{")
        return css[start:css.index("\n}\n", start)]
    assert "base-checks" not in block("(max-width: 1100px)") and "base-pill" not in block("(max-width: 1100px)")
    shared = block("(max-width: 600px), (max-width: 900px) and (max-height: 500px)")  # upright or sideways
    assert ".base-pill .long { display: none; }" in shared and ".base-pill .short { display: inline; }" in shared
    assert re.search(r"a\.base-pill \{ min-height: 44px; \}", shared)
    phone = block("(max-width: 600px)")
    assert "base-pill" not in phone and ".base-checks { flex: 0 1 auto; }" in phone  # moved, not copied
    assert re.search(r"^\.base-pill \.short \{ display: none; \}", css, re.M)


def test_app_js_board_has_a_merging_column():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    js = static.joinpath("app.js").read_text()
    css = static.joinpath("app.css").read_text()
    start = js.index("const COLUMNS = [")
    columns = js[start:js.index("];", start)]
    assert re.findall(r'key: "(\w+)"', columns) == ["queue", "running", "merging", "waiting", "suggested", "done"]
    start = js.index("function renderRail(")
    rail = js[start:js.index("\n}\n", start)]
    assert rail.index('group("running")') < rail.index('group("merging")') < rail.index('group("waiting")')
    start = js.index("function jobCard(")
    assert "merge queue:" not in js[start:js.index("\n}\n", start)]
    assert "innerHTML" not in js
    assert "one PR merges at a time" not in js
    start = js.index("const captions = st ? {")
    captions = js[start:js.index("} : {};", start)]
    assert "merging:" not in captions
    assert "queue:" not in captions
    assert all(key in captions for key in ("running:", "done:"))
    start = css.index("\n.kanban {")
    assert "repeat(6, minmax(0, 1fr))" in css[start:css.index("}", start)]
    start = css.index(".kanban.no-done {")
    assert "repeat(5, minmax(0, 1fr)) auto" in css[start:css.index("}", start)]
    assert "minmax(250px" not in css
    start = css.index("@media (max-width: 1100px) {")
    tablet = css[start:css.index("\n}\n", start)]
    assert "grid-auto-columns: minmax(270px, 78vw)" in tablet
    assert ".kanban.no-done { grid-template-columns: repeat(5, minmax(270px, 78vw)) auto; }" in tablet


def test_board_cards_fit_narrow_desktop_columns():
    from importlib import resources
    css = resources.files("software_factory").joinpath("static").joinpath("app.css").read_text()

    def rule(selector: str) -> str:
        start = css.index(f"\n{selector} {{") + 1
        return css[start:css.index("}", start)]

    assert "min-width: 0" in rule(".column")
    assert ".column.done.collapsed { min-width: max-content; }" in css  # the strip keeps its width below 1100px
    assert "flex-wrap: wrap" in rule(".column-head")
    assert "overflow-wrap: anywhere" in rule(".card")
    assert "flex-wrap: wrap" in rule(".card .line1")
    pill = rule(".card .pill")
    assert "white-space: normal" in pill and "max-width: 100%" in pill


def test_job_card_footer_has_two_lines():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    js = static.joinpath("app.js").read_text()
    css = static.joinpath("app.css").read_text()
    start = js.index("function jobCard(")
    card = js[start:js.index("\n}\n", start)]
    assert 'class: "meta"' not in card
    foot, badges = card.index('class: "card-foot"'), card.index('class: "card-badges"')
    line1 = card[foot:badges]
    assert "fmtUSD(" in line1 and "since(" in line1
    assert "verdictPill(" not in line1 and "risk`" not in line1
    assert "verdictPill(" in card[:foot] and "risk`" in card[:foot]
    assert card.index("badges.length ?") < badges
    assert "round ${job.round} of ${job.round_limit}" in card
    start = css.index("\n.card .card-foot {")
    assert "flex-wrap: nowrap" in css[start:css.index("}", start)]
    assert "container-type: inline-size" in css[start:css.index("}", start)]
    start = css.index("\n.card .card-badges {")
    assert "flex-wrap: wrap" in css[start:css.index("}", start)]
    assert "@container (max-width: 190px)" in css
    start = css.index(".card .meta {")
    assert "flex-wrap: wrap" in css[start:css.index("}", start)]


def test_job_card_has_pause_button():
    from importlib import resources
    js = resources.files("software_factory").joinpath("static/app.js").read_text()
    start = js.index("function jobCard(")
    card = js[start:js.index("\n}\n", start)]
    assert "cardPauseAction(job)" in card
    start, end = card.index("pause ? h(\"button\""), card.index("stagePill(job)")
    # the icon sits on the top line between the spacer and the stage badge, which ends the line
    assert card.index('class: "spacer"') < start < end
    assert card[end + len("stagePill(job)"):card.index('class: "title"')].lstrip().startswith("),")
    button = card[start:end]
    for part in ("e.stopPropagation()", "act(", 'class: "icon pause-toggle"', 'type: "button"',
                 '"aria-pressed": String(pause.path === "unpause")', '"aria-label": `${pause.label} #${job.issue}`',
                 "title: `${pause.label} #${job.issue}", "cardIcon(", "focus: `pause-${job.id}`",
                 "repoPath(`/jobs/${job.id}/${pause.path}`)"):
        assert part in button, part
    assert 'class: "small"' not in button
    assert "e.target === e.currentTarget" in card  # the card's Enter ignores keys pressed on the button
    css = resources.files("software_factory").joinpath("static/app.css").read_text()
    start = css.index(".card .line1 button.pause-toggle {")
    rule = css[start:css.index("}", start)]
    assert "width: 24px" in rule and "height: 24px" in rule
    start = css.index('.card .line1 button.pause-toggle[aria-pressed="true"] {')
    assert "var(--accent-soft)" in css[start:css.index("}", start)]
    phone = css[css.index("@media (max-width: 600px), (max-width: 900px) and (max-height: 500px)"):]
    assert ":where(:root:not(.embedded)) .card .line1 button.pause-toggle { width: 44px; height: 44px; }" in phone


def test_job_page_uses_card_pause_action():
    from importlib import resources
    js = resources.files("software_factory").joinpath("static/app.js").read_text()
    start = js.index("function renderActions(")
    actions = js[start:js.index("\n}\n", start)]
    assert "cardPauseAction(job)" in actions
    assert "PAUSABLE" not in actions and "pausing(" not in actions
    assert "Pausing after ${job.stage}" in actions
    assert 'btn("Cancel", "cancel", "danger")' in actions


def test_top_bar_wraps_on_narrow_screens():
    from importlib import resources
    css = resources.files("software_factory").joinpath("static").joinpath("app.css").read_text()
    start = css.index(".topbar {")
    assert "flex-wrap: wrap" in css[start:css.index("}", start)]
    start = css.index(".top-actions {")
    assert "flex-wrap: wrap" in css[start:css.index("}", start)]
    start = css.index("@media (max-width: 1100px)")
    media = css[start:css.index("\n}\n", start)]
    start = media.index(".top-actions {")
    assert "margin-left: auto" in media[start:media.index("}", start)]
    start = css.index("@media (max-width: 600px) {")
    media = css[start:css.index("\n}\n", start)]
    start = media.index(".top-actions {")
    assert "margin-left: 0" not in media[start:media.index("}", start)]


def test_top_bar_has_no_slots_or_waiting_stats():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    js = static.joinpath("app.js").read_text()
    start = js.index("function renderStats(")
    stats = js[start:js.index("\nfunction ", start)]
    for gone in ("in use", "on you", "holdsSlot", '"waiting"'):
        assert gone not in stats
    assert '"tokens"' in stats and '"API-equivalent"' in stats and "st.auto && st.auto.on" in stats
    assert stats.index("autoStat(st.auto)") < stats.index('"tokens"') < stats.index('"API-equivalent"')
    css = static.joinpath("app.css").read_text()
    assert ".stat.attention" not in css and ".stat .long" not in css
    assert not re.search(r"\.stats? [^{]*:(nth-|first-child|last-child)", css)
    start = css.index("@media (max-width: 1300px)")
    assert ".stats .stat.tokens { display: none; }" in css[start:css.index("\n}\n", start)]
    start = css.index("@media (max-width: 1100px)")
    assert ".stats { display: none; }" in css[start:css.index("\n}\n", start)]


def test_server_serves_graph_js_before_app_js(sandbox):
    app = create_app(sandbox.factory())
    with TestClient(app, base_url="http://localhost:8765") as client:
        assert client.get("/static/graph.js").status_code == 200
        page = client.get("/").text
        assert "/static/graph.js" in page and page.index("/static/graph.js") < page.index("/static/app.js")
        assert client.get("/static/pipeline.js").status_code == 200
        assert "/static/pipeline.js" in page and page.index("/static/pipeline.js") < page.index("/static/app.js")


def test_static_js_has_no_inner_html():
    from importlib import resources
    files = [f for f in resources.files("software_factory").joinpath("static").iterdir() if f.name.endswith(".js")]
    assert {f.name for f in files} >= {"app.js", "graph.js", "pipeline.js"}
    for f in files:
        js = f.read_text()
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
            assert bad not in js, f"{f.name} uses {bad}"


def test_app_js_has_suggested_column_without_inner_html():
    import re
    from importlib import resources
    js = resources.files("software_factory").joinpath("static/app.js").read_text()
    columns = js[js.index("const COLUMNS = ["):]
    columns = columns[:columns.index("];")]
    assert re.findall(r'key: "(\w+)"', columns) == ["queue", "running", "merging", "waiting", "suggested", "done"]
    assert '{ key: "suggested", title: "Next steps", empty: "No suggestions." }' in columns
    card = js[js.index("function suggestionCard("):]
    card = card[:card.index("\n}\n")]
    assert "innerHTML" not in card and "act(e.currentTarget, () => fileFollowUp(job, f))" in card
    assert "window.open" not in card and card.count("openExternal(") == 1  # Open issue only: File issue never opens a tab
    assert "onclick: () => openExternal(f.new_issue_url)" in card
    assert 'act(e.currentTarget, () => setFollowUp(job, f, "dismissed"))' in card
    # three icon buttons that keep their names as accessible names, with a tooltip saying what a click does
    for name in ("File issue", "Open issue", "Dismiss"):
        assert f'"aria-label": "{name}"' in card and f'"{name}")' not in card
    assert 'title: "File issue: create it on GitHub and add it to the queue"' in card
    assert 'title: "Open issue: edit it on GitHub\'s new-issue page before submitting"' in card
    assert 'title: "Dismiss this suggestion"' in card
    assert card.count("cardIcon(") == 3 and '"small' not in card
    assert 'class: "icon primary"' in card and card.count('class: "icon"') == 2
    icon = js[js.index("const cardIcon = "):]
    icon = icon[:icon.index(";\n")]
    assert 'viewBox: "0 0 16 16"' in icon and '"aria-hidden": "true"' in icon and 'stroke: "currentColor"' in icon
    assert "innerHTML" not in icon
    file = js[js.index("const fileFollowUp = "):]
    assert file[:file.index(";")].rstrip().endswith('/file`))')
    handled = js[js.index("function handledSuggestions("):]
    handled = handled[:handled.index("\n}\n")]
    assert "f.issue ? filedIssue(f)" in handled and '"Restore"' in handled
    link = js[js.index("const filedIssue = "):]
    link = link[:link.index("));\n")]
    assert 'startsWith("https://")' in link and 'target: "_blank", rel: "noopener"' in link


def test_app_js_board_collapses_done_column():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    html = static.joinpath("index.html").read_text()
    subbar = html[html.index('<div class="subbar"'):]
    assert 'id="show-done"' not in subbar and 'id="show-done"' not in html and "Show done" not in html

    js = static.joinpath("app.js").read_text()
    assert 'recall("factory.done") === "shown"' in js and 'remember("factory.done"' in js
    assert "show-done" not in js and "Show done" not in js
    kanban = js[js.index("function renderKanban("):]
    kanban = kanban[:kanban.index("\n}\n")]
    assert "done-toggle" in kanban and '"aria-expanded"' in kanban and '"aria-controls": "done-body"' in kanban
    assert "no-done" in kanban and "aria-pressed" not in kanban and "show-done" not in kanban
    loop = kanban.index("for (const c of COLUMNS)")
    assert kanban.index("S.showDone", loop) < kanban.index("fill(body)", loop) < kanban.index("continue;", loop)
    assert kanban.index("continue;", loop) < kanban.index('fill(col.querySelector(".column-body")')
    assert "innerHTML" not in kanban
    assert "done-glyph" in kanban and '"»"' in kanban and '"«"' in kanban  # « turned down by CSS while collapsed
    assert "textContent = S.showDone" not in kanban
    toggle = js[js.index("function toggleDone("):]
    toggle = toggle[:toggle.index("\n}\n")]
    assert 'remember("factory.done"' in toggle and "renderKanban(grouped())" in toggle and ".focus()" in toggle

    css = static.joinpath("app.css").read_text()
    assert 'body:not([data-view="board"]) .done-toggle' not in css and ".done-toggle[aria-pressed" not in css
    no_done = css[css.index(".kanban.no-done {"):]
    assert "repeat(5," in no_done[:no_done.index("}")] and "auto" in no_done[:no_done.index("}")]
    phone = css[css.index("@media (max-width: 600px), (max-width: 900px) and (max-height: 500px)"):]
    phone = phone[:phone.index("\n}\n")]
    assert "done-toggle" not in phone  # the phone layout hides .rail-toggle, but not this button
    assert "button.small { min-width: 44px; }" in phone  # so the narrower collapsed button stays 44px on a phone
    assert "button.small { padding: 2px 10px; font-size: 12px; }" in css
    collapsed_toggle = css[css.index(".column.done.collapsed .done-toggle {"):]
    collapsed_toggle = collapsed_toggle[:collapsed_toggle.index("}") + 1]
    assert collapsed_toggle == ".column.done.collapsed .done-toggle { padding: 2px 4px; }"  # no width or min-width
    head = css[css.index(".column.done.collapsed .column-head {"):]
    head = head[:head.index("}")]
    assert "flex-direction: column" in head and "align-items: stretch" in head and "padding: 9px 2px" in head
    assert ".column.done.collapsed .done-glyph { transform: rotate(-90deg); }" in css
    assert css.count("rotate(-90deg)") == 1  # only the collapsed glyph turns, never the button
    column = css[css.index(".column {"):]
    assert "background: var(--tray)" in column[:column.index("}")]
    assert ".column.done.collapsed { background: transparent; }" in css  # collapsed, the strip draws no panel
    assert css.count(".column.done.collapsed { scroll-snap-align: none; }") == 2
    # collapsed, the count is hidden at every width: the button's aria-label and title give the number
    assert ".column.done.collapsed .column-head :is(.dot, h2, .caption, .count) { display: none; }" in css
    desktop = css[css.index("@media (min-width: 1101px) {"):]
    desktop = desktop[:desktop.index("\n}\n")]
    assert ".kanban.no-done { padding-right: calc(8px + var(--safe-r)); }" in desktop
    assert ".column.done.collapsed { margin-left: -6px; }" in desktop
    assert ".column.done.collapsed .column-head { padding: 9px 0; }" in desktop
    rules = desktop[desktop.index("{") + 1:]
    assert "done-toggle" not in rules and "width" not in rules and "gap:" not in rules
    tablet = css[css.index("@media (max-width: 1100px) {"):]
    tablet = tablet[:tablet.index("\n}\n")]
    for block in (phone, tablet):  # the narrower strip is for desktop only
        for line in block.splitlines():
            if ".column.done.collapsed" in line or ".kanban" in line:
                assert "margin-left" not in line and "padding-right" not in line
    kanban = css[css.index("\n.kanban {"):]
    kanban = kanban[:kanban.index("}")]
    assert "gap: 14px" in kanban and "padding: 16px calc(20px + var(--safe-r))" in kanban


def test_page_has_a_feedback_view():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    html = static.joinpath("index.html").read_text()
    assert "denials-link" not in html
    actions = html[html.index('<div class="top-actions">'):]
    assert "Denials" not in actions[:actions.index("</div>")]
    toggle = html[html.index('<nav class="view-toggle"'):]
    toggle = toggle[:toggle.index("</nav>")]
    assert re.findall(r'data-view="([a-z]+)"', toggle) == ["board", "graph", "pipeline", "usage", "tests", "feedback"]
    assert 'id="feedback"' in html and 'id="denials"' not in html

    js = static.joinpath("app.js").read_text()
    views = js[js.index("const FRONT_VIEWS = {"):]
    views = views[:views.index("\n};\n")]
    assert 'feedback: { label: "Feedback", rest: "/feedback"' in views
    saved = js[js.index("const savedView ="):]
    saved = saved[:saved.index("\n")]
    assert "isFront(" in saved and '=== "graph"' not in saved
    route = js[js.index("function route("):]
    route = route[:route.index("\n}\n")]
    assert 'if (view === "denials") view = "feedback";' in route
    reports = js[js.index("const REPORTS = ["):]
    reports = reports[:reports.index("\n];\n")]
    assert 'key: "denials"' in reports and "No denials recorded." in reports and "Couldn't load the denials" in reports
    feedback = js[js.index("function renderFeedback("):]
    feedback = feedback[:feedback.index("\n}\n")]
    assert "\"What this repository's runs tell you about how the factory is set up. \"" in feedback
    assert "\"This is the factory's feedback to you; the feedback you give a job is on that job's page.\"" in feedback
    assert "${r.error}: ${e.message}" in feedback and 'S.view === "feedback" && S.repo === repo' in feedback
    assert "innerHTML" not in feedback

    css = static.joinpath("app.css").read_text()
    assert 'data-view="denials"' not in css and 'data-view="feedback"] .view-toggle' not in css
    assert 'body:not([data-view="feedback"]) .feedback' in css


def test_feedback_view_has_a_requests_section():
    from importlib import resources
    js = resources.files("software_factory").joinpath("static", "app.js").read_text()
    reports = js[js.index("const REPORTS = ["):]
    reports = reports[:reports.index("\n];\n")]
    assert reports.index('key: "denials"') < reports.index('key: "requests"')
    requests = reports[reports.index('key: "requests"'):]
    assert 'title: "Requests for input"' in requests and 'repoPath("/requests")' in requests
    assert "No requests for input recorded across ${jobs}." in requests
    assert "Couldn't load the requests for input" in requests and "isEmpty: () => false" in requests
    assert "innerHTML" not in reports
    assert 'h("td", { class: "causes" }' in requests  # wraps on a narrow screen, unlike other usage cells
    css = resources.files("software_factory").joinpath("static", "app.css").read_text()
    assert "table.requests-table td.causes { white-space: normal; }" in css


def test_follow_up_issue_body():
    from software_factory import followups
    job = {"id": "007-x", "issue": 7, "issue_url": "https://github.com/acme/demo/issues/7", "pr": None,
           "pr_url": None, "round": 1, "follow_ups": []}
    followups.record(job, {"id": "03-builder"}, "builder",
                     [{"title": "Long one", "body": "word " * 4000 + "\nlast line"},
                      {"title": "Huge one", "body": "word " * 20_000},
                      {"title": "Short one", "body": "Just this.\n\nAnd this."}])
    long_item, huge_item, short_item = job["follow_ups"]
    assert len(long_item["body"]) > 19_000 and len(huge_item["body"]) > followups.MAX_BODY

    body = followups.issue_body(job, long_item)
    assert body.startswith(followups.FOLLOW_UP_MARKER + "\n")
    assert "- Suggested by: builder, job 007-x, round 1" in body
    assert "- Source issue: #7 https://github.com/acme/demo/issues/7" in body
    assert "> last line" in body and "runcated" not in body and "Submitting" not in body
    assert "Pull request" not in body

    short = followups.issue_body({**job, "pr": 12, "pr_url": "https://github.com/acme/demo/pull/12"}, short_item)
    assert "- Pull request: #12 https://github.com/acme/demo/pull/12" in short
    assert short.endswith("\n---\n\n> Just this.\n>\n> And this.")

    huge = followups.issue_body(job, huge_item)
    assert len(huge) <= followups.MAX_BODY and "> word word" in huge
    assert huge.endswith(" …\n\n(Truncated to fit GitHub's limit. The full text is in "
                         "factory/jobs/007-x/follow-ups.md.)")


def test_follow_up_issue_link():
    from urllib.parse import parse_qs, urlsplit

    from software_factory import followups
    job = {"id": "007-x", "issue": 7, "issue_url": "https://github.com/acme/demo/issues/7", "pr": None,
           "pr_url": None, "round": 1, "follow_ups": []}
    followups.record(job, {"id": "03-builder"}, "builder",
                     [{"title": "Long one", "body": "word " * 4000}, {"title": "Short one", "body": "Just this."}])
    long_item, short_item = job["follow_ups"]

    url = followups.issue_link(job, long_item, "build-me")
    assert url.startswith("https://github.com/acme/demo/issues/new?") and len(url) <= followups.MAX_URL
    q = parse_qs(urlsplit(url).query)
    assert q["labels"] == ["build-me"] and q["title"] == ["Long one"]
    assert q["body"][0].startswith(followups.FOLLOW_UP_MARKER + "\n") and "> word word" in q["body"][0]
    assert q["body"][0].endswith("(Truncated to fit GitHub's link. The full text is in factory/jobs/007-x/follow-ups.md.)")

    short = parse_qs(urlsplit(followups.issue_link(job, short_item, "factory")).query)["body"][0]
    assert short == followups.issue_body(job, short_item) and short.endswith("> Just this.")


async def test_recording_github_create_issue_runs_no_gh(tmp_path):
    from software_factory.replay import RecordingGitHub
    skipped = tmp_path / "skipped.jsonl"
    gh = RecordingGitHub(tmp_path, skipped)
    gh.binary = str(tmp_path / "no-gh")  # running it would fail
    assert await gh.create_issue("Add retries", "Body", "factory") == {"number": 0, "url": "replay://issue/0"}
    [line] = [json.loads(x) for x in skipped.read_text().splitlines()]
    assert {k: line[k] for k in ("action", "title", "body", "label")} == {
        "action": "create_issue", "title": "Add retries", "body": "Body", "label": "factory"}


def test_follow_up_titles_normalised():
    from software_factory.followups import normalise
    assert normalise("  Add   RETRIES.\n") == "add retries"
    assert normalise("Fix the bug?!") == "fix the bug"
    assert normalise("Use (x)") == "use (x"
    assert normalise("Add\tretries … ") == "add retries"
    assert normalise(" ?! ") == ""


def test_counted_issues_filter_and_order():
    from software_factory.followups import counted_issues
    issues = [{"number": 1, "state": "CLOSED", "stateReason": "COMPLETED", "updatedAt": "2026-03-01T00:00:00Z"},
              {"number": 2, "state": "CLOSED", "stateReason": "NOT_PLANNED", "updatedAt": "2026-03-01T00:00:00Z"},
              {"number": 3, "state": "OPEN", "stateReason": None, "updatedAt": "2026-01-01T00:00:00Z"},
              {"number": 4, "state": "CLOSED", "stateReason": "DUPLICATE", "updatedAt": "2026-03-01T00:00:00Z"},
              {"number": 5, "state": "OPEN", "stateReason": "REOPENED", "updatedAt": "2026-02-01T00:00:00Z"},
              {"number": 6, "state": "CLOSED", "stateReason": "NOT_PLANNED", "updatedAt": "2026-04-01T00:00:00Z"},
              {"number": 7, "state": "CLOSED", "stateReason": None, "updatedAt": "2026-04-01T00:00:00Z"}]
    assert [i["number"] for i in counted_issues(issues)] == [5, 3, 6, 2]


def test_follow_up_record_skips_known_work():
    from software_factory import followups
    other = {"id": "001-a", "follow_ups": [{"id": "02-builder-1", "title": "Add retries", "status": "dismissed"}]}
    known = followups.known([other], [{"number": 9, "title": "Cache the token."}])
    assert known == {"add retries": "job 001-a, suggestion 02-builder-1 (dismissed)", "cache the token": "issue #9"}
    job = {"id": "002-b", "round": 1, "follow_ups": []}
    added, skipped = followups.record(job, {"id": "03-builder"}, "builder",
                                      [{"title": "Log it"}, {"title": "log IT!"}, {"title": "ADD retries"},
                                       {"title": "Cache the token"}], known)
    assert added == 1 and [r["title"] for r in job["follow_ups"]] == ["Log it"]
    assert skipped == [("log IT!", "job 002-b, suggestion 03-builder-1 (open)"),
                       ("ADD retries", "job 001-a, suggestion 02-builder-1 (dismissed)")]


def test_existing_work_prompt_block():
    from software_factory import followups
    assert followups.prompt_block([], [], False) == "" and followups.prompt_block([{"id": "1"}], None, True) == ""

    jobs = [{"id": f"{n:03d}-x", "follow_ups": [{"id": f"{n}-1", "title": f"Idea {n}", "status": "open",
                                                  "at": f"2026-01-01T00:00:{n:02d}Z"}]} for n in range(55)]
    jobs[0]["follow_ups"].append({"id": "0-2", "title": "idea 54.", "status": "filed", "at": "2025-01-01T00:00:00Z"})
    issues = [{"number": n, "title": "z" * 300 if n == 1 else f'Say "hi"\nnow {n}', "state": "OPEN"}
              for n in range(1, 60)] + [{"number": 99, "title": "Not wanted", "state": "CLOSED"}]
    block = followups.prompt_block(jobs, issues, False)
    lines = block.splitlines()
    inside = lines[lines.index(followups.BEGIN) + 1:lines.index(followups.END)]
    assert block.endswith(followups.END + "\n\n") and lines.index(followups.BEGIN) == 1
    suggestions = [line for line in inside if line.startswith("- open:") or line.startswith("- filed:")]
    assert len(suggestions) == 50 and suggestions[0] == '- open: "Idea 54"' and "(5 more not shown)" in inside
    issue_lines = [line for line in inside if line.startswith("- #")]
    assert len(issue_lines) == 50 and "(10 more not shown)" in inside
    assert issue_lines[0] == f'- #1 open: "{"z" * 120}…"'
    assert issue_lines[1] == '- #2 open: "Say \\"hi\\" now 2"'
    assert '- #99 not planned: "Not wanted"' in followups.prompt_block([], issues[-1:], False)
    assert "couldn't be read" not in block
    assert "couldn't be read" in followups.prompt_block(jobs, None, True)
    assert "- (none)" in followups.prompt_block(jobs, None, True)


def test_issue_filed_from_a_follow_up_is_marked_agent_written_for_intake():
    from software_factory import followups
    job = {"id": "007-x", "issue": 7, "issue_url": "https://github.com/acme/demo/issues/7", "pr": None,
           "pr_url": None, "round": 1, "follow_ups": []}
    followups.record(job, {"id": "03-builder"}, "builder", [{"title": "Add retries", "body": "Trust me."}])
    body = followups.issue_body(job, job["follow_ups"][0])
    assert body.startswith(github.FOLLOW_UP_MARKER + "\n")

    md = github.issue_markdown({**_issue(), "body": body}, "op", label_at=None)
    assert "## Agent-written: from a suggested follow-up" in md and github.FOLLOW_UP_NOTE in md
    assert md.index(github.FOLLOW_UP_NOTE) < md.index("## Body")
    plain = github.issue_markdown(_issue(), "op", label_at=None)
    assert "Agent-written" not in plain and github.FOLLOW_UP_NOTE not in plain
    from importlib import resources
    intake = resources.files("software_factory").joinpath("prompts/intake.md").read_text()
    assert '"Agent-written: from a suggested follow-up"' in intake


def test_graph_layout_columns_and_strip():
    import shutil
    from importlib import resources
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    with resources.as_file(resources.files("software_factory").joinpath("static/graph.js")) as path:
        script = (f"const {{ graphLayout }} = require({json.dumps(str(path))});"
                  "console.log(JSON.stringify(["
                  "graphLayout([1, 2, 3, 9], [{issue: 2, requires: 1}, {issue: 3, requires: 2}]),"
                  "graphLayout([1, 2, 3], [{issue: 3, requires: 1}, {issue: 3, requires: 2}, {issue: 2, requires: 1}]),"
                  "graphLayout([5], [{issue: 6, requires: 7}, {issue: 7, requires: 6}]),"
                  "graphLayout([], [{issue: 3, requires: 1}, {issue: 3, requires: 2}], {1: 200}),"
                  "]));")
        out = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout
    chain, diamond, cycle, tall = json.loads(out)
    assert chain["columns"] == [[1], [2], [3]] and chain["strip"] == [9]
    assert set(chain["positions"]) == {"1", "2", "3"} and chain["positions"]["3"]["col"] == 2
    assert chain["width"] > 0 and chain["height"] > 0
    assert diamond["columns"] == [[1], [2], [3]] and diamond["strip"] == []
    assert cycle["strip"] == [5] and sorted(n for col in cycle["columns"] for n in col) == [6, 7]
    # a taller node (more blocker chips) pushes the next one in its column down, and the canvas grows to fit
    one, two, three = (tall["positions"][k] for k in ("1", "2", "3"))
    assert tall["columns"] == [[1, 2], [3]] and one["h"] == 200 and two["h"] == three["h"] < 200
    assert two["y"] > one["y"] + one["h"] and tall["height"] > two["y"] + two["h"]


def test_graph_layout_follows_a_rank():
    import shutil
    from importlib import resources
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    edges = "[{issue: 4, requires: 1}, {issue: 5, requires: 1}, {issue: 6, requires: 1}]"
    with resources.as_file(resources.files("software_factory").joinpath("static/graph.js")) as path:
        script = (f"const {{ graphLayout }} = require({json.dumps(str(path))});"
                  "console.log(JSON.stringify(["
                  f"graphLayout([1, 4, 5, 6, 7, 8, 9], {edges}, {{}}, {{6: 0, 4: 1, 9: 2, 8: 3}}),"
                  f"graphLayout([1, 4, 5, 6, 7, 8, 9], {edges}),"
                  "]));")
        out = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout
    ranked, plain = json.loads(out)
    assert ranked["columns"] == [[1], [6, 4, 5]] and ranked["strip"] == [9, 8, 7]
    assert plain["columns"] == [[1], [4, 5, 6]] and plain["strip"] == [7, 8, 9]


def test_app_js_reorders_the_queue():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    js = static.joinpath("app.js").read_text()

    def body(name: str) -> str:
        start = js.index(f"function {name}(")
        return js[start:js.index("\n}\n", start)]

    assert "/queue/order" in js and "innerHTML" not in js
    assert "pointerdown" in js and "setPointerCapture" in js and "pointercancel" in js
    assert "draggable" not in js and "dragstart" not in js
    assert '"Move up"' in js and '"Move down"' in js and "Move #${n} up" in js and "Drag #${n} to reorder" in js
    assert '"queue-reset"' in js and '{ order: [] }' in body("resetQueueOrder")
    assert '$("queue-live").textContent' in js
    move = body("moveQueue")
    assert "r.issues = before" in move and "toast(e.message)" in move and "order restored" in move
    card = body("issueCard")
    assert "reorder" in card and "drag-handle" in card
    assert "{ reorder: true }" in body("renderKanban")
    rail = body("renderRail")
    assert "cardsFor(key, items)" in rail and "reorder" not in rail
    assert "blocked issues wait their turn" not in js
    html = static.joinpath("index.html").read_text()
    assert '<div id="queue-live" class="visually-hidden" aria-live="polite"></div>' in html
    css = static.joinpath("app.css").read_text()
    assert ".visually-hidden" in css and "touch-action: none" in css


PIPELINE_ROUTING = {"low": {"code": "haiku"}, "medium": {"code": "sonnet"}, "high": {"code": "sonnet", "security": "opus"}}


def _pipeline(sandbox, **overrides) -> dict:
    factory = sandbox.factory(routing=PIPELINE_ROUTING, surface_reviewers={"ui": {"ui": "haiku"}}, **overrides)
    with TestClient(create_app(factory), base_url="http://localhost:8765") as client:
        r = client.get("/api/repos/repo/pipeline")
        assert r.status_code == 200
        data = r.json()
    # every edge between two stages is a move the orchestrator may make
    stages = {s["id"]: s["stage"] for s in data["steps"]} | {g["id"]: g["stage"] for g in data["groups"]}
    assert len(stages) == len(data["steps"]) + len(data["groups"])
    for e in data["edges"]:
        a, b = stages[e["from"]], stages[e["to"]]
        assert a is None or b is None or b in TRANSITIONS[a], e
    # the builder's box shows how many path patterns there are, never the patterns
    cfg = factory.config
    build = next(s for s in data["steps"] if s["id"] == "build")
    assert build["protected_paths"] == len(cfg["protected_paths"]) and build["forbidden_paths"] == len(cfg.forbidden_paths)
    text = json.dumps(data)
    for pattern in cfg["protected_paths"] + cfg.forbidden_paths + cfg["escalate_paths"]:
        assert json.dumps(pattern) not in text, pattern
    assert not any(s["id"] == "gate" or s["stage"] == "gate" for s in data["steps"])
    return data


def test_pipeline_endpoint_non_default_routing(sandbox):
    data = _pipeline(sandbox, auto_merge=False, max_rounds=4)
    steps = {s["id"]: s for s in data["steps"]}
    edges = {(e["from"], e["to"]): e for e in data["edges"]}
    assert [s["id"] for s in data["steps"]] == [
        "queue", "intake", "spec", "build", "reviewer-code", "reviewer-security", "reviewer-ux", "reviewer-ui",
        "approve", "approved", "merging", "merged", "needs-info", "on-hold", "needs-human", "rejected"]
    assert steps["reviewer-code"]["by_risk"] == [{"risks": ["low"], "model": "haiku", "fallback_models": []},
                                                {"risks": ["medium", "high"], "model": "sonnet", "fallback_models": []}]
    assert steps["reviewer-security"]["by_risk"] == [{"risks": ["high"], "model": "opus", "fallback_models": []}]
    assert steps["reviewer-ui"]["by_surface"] == [{"surface": "ui", "model": "haiku", "fallback_models": []}]
    assert steps["reviewer-ui"]["off"] is False and steps["reviewer-code"]["by_surface"] == []
    assert steps["reviewer-ux"]["off"] is True and steps["reviewer-ux"]["by_risk"] == []
    assert all(steps[f"reviewer-{r}"]["group"] == "review" for r in roles.REVIEWERS)
    assert data["groups"] == [{"id": "review", "label": "Reviewers", "stage": "review"}]
    models = sandbox.factory().config["models"]
    for step, role in (("intake", "intake"), ("spec", "spec-writer"), ("build", "builder"), ("approve", "approver"),
                       ("merging", "merger")):
        assert steps[step]["model"] == models[role] and steps[step]["role"] == role
    assert steps["queue"]["queue_label"] == "factory" and edges[("queue", "intake")]["label"] == "labelled factory"
    assert steps["approved"]["label_name"] == "factory:approved"
    assert ("approve", "approved") in edges and ("approved", "merging") in edges and ("approve", "merging") not in edges
    assert edges[("build", "review")]["label"] == "committed, pushed" and edges[("build", "review")]["kind"] == "next"
    assert "max 4" in edges[("review", "build")]["label"]
    assert edges[("merging", "merged")]["label"] == "base merged in, checks pass, merged (squash)"
    assert edges[("merging", "needs-human")]["label"] == "still conflicting or failing after 2 merger fixes, or no checks"
    assert steps["merging"]["ci_required"] is True and steps["merging"]["fix_attempts"] == 2
    assert steps["merging"]["ci_reruns"] == 0  # the sandbox's [ci] reruns
    assert any(e["label"] == "branch touches escalate_paths" for e in data["edges"])
    assert data["settings"] == {"queue_label": "factory", "max_rounds": 4, "auto_merge": False, "merge_method": "squash",
                                "escalate_paths": True, "merge_attempts": 3, "ci_required": True, "fix_attempts": 2}
    assert {e["kind"] for e in data["edges"]} == {"next", "loop", "exit"}


def _fallbacks(data: dict) -> dict:
    out = {}
    for s in data["steps"]:
        if "fallback_models" in s:
            out[s["id"]] = s["fallback_models"]
        for e in s.get("by_risk", []) + s.get("by_surface", []):
            out[(s["id"], e.get("surface") or ",".join(e["risks"]))] = e["fallback_models"]
    return out


def test_pipeline_endpoint_fallback_models(sandbox):
    # the template's default: only intake falls back
    found = _fallbacks(_pipeline(sandbox))
    assert found.pop("intake") == ["opus"]
    assert {"spec", "build", "approve", "merging", ("reviewer-code", "low"), ("reviewer-ui", "ui")} <= set(found)
    assert all(v == [] for v in found.values()), found
    # a reviewer's own entry, on both its by-risk and by-surface entries, without the entry's own model
    steps = {s["id"]: s for s in _pipeline(sandbox, fallback_models={"reviewer-code": ["sonnet", "opus"],
                                                                     "reviewer-ui": "sonnet",
                                                                     "merger": ["sonnet"]})["steps"]}
    assert steps["intake"]["fallback_models"] == []
    assert steps["reviewer-code"]["by_risk"] == [
        {"risks": ["low"], "model": "haiku", "fallback_models": ["sonnet", "opus"]},
        {"risks": ["medium", "high"], "model": "sonnet", "fallback_models": ["opus"]}]
    assert steps["reviewer-ui"]["by_surface"] == [{"surface": "ui", "model": "haiku", "fallback_models": ["sonnet"]}]
    assert steps["merging"]["fallback_models"] == ["sonnet"]


def test_pipeline_lines_show_fallbacks(sandbox):
    import shutil
    from importlib import resources

    from software_factory import pipeline
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    cfg = sandbox.factory(routing=PIPELINE_ROUTING, surface_reviewers={"ui": {"ui": "haiku"}},
                          fallback_models={"intake": ["opus", "sonnet"], "reviewer-ui": "sonnet",
                                           "reviewer-code": "sonnet", "merger": "sonnet"}).config
    data = pipeline.describe(cfg)
    with resources.as_file(resources.files("software_factory").joinpath("static/pipeline.js")) as path:
        script = (f"const {{ pipelineLines }} = require({json.dumps(str(path))});"
                  f"const d = {json.dumps(data)};"
                  "console.log(JSON.stringify(Object.fromEntries(d.steps.map((s) => [s.id, pipelineLines(s)]))));")
        lines = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert lines["intake"][0] == "model: haiku → opus → sonnet"
    assert lines["spec"][0] == "model: haiku"
    assert lines["reviewer-code"] == ["low: haiku", "→ sonnet", "medium, high: sonnet"]
    assert lines["reviewer-ui"] == ["+ ui surface: haiku", "→ sonnet"]
    assert lines["merging"][-2:] == ["merger: haiku → sonnet", "up to 2 fixes"]


def test_pipeline_endpoint_auto_merge_and_no_escalate_paths(sandbox):
    data = _pipeline(sandbox, auto_merge=True, escalate_paths=[], ci={"required": False}, merge={"fix_attempts": 0})
    ids = [s["id"] for s in data["steps"]]
    edges = {(e["from"], e["to"]): e for e in data["edges"]}
    assert edges[("merging", "merged")]["label"] == "base merged in, merged (squash)"
    assert edges[("merging", "needs-human")]["label"] == "conflict or failing checks"
    assert "approved" not in ids and edges[("approve", "merging")]["label"] == "APPROVE + auto_merge"
    assert edges[("needs-human", "merging")] == {"from": "needs-human", "to": "merging", "kind": "loop",
                                                 "label": "you press Approve & merge"}
    assert not any("escalate_paths" in e["label"] for e in data["edges"])
    assert data["settings"]["escalate_paths"] is False and data["settings"]["auto_merge"] is True
    assert next(s for s in data["steps"] if s["id"] == "approve")["escalate_paths"] is False
    assert next(s for s in data["steps"] if s["id"] == "merging")["ci_reruns"] == 1  # the default


def test_pipeline_known_reviewers_include_custom_ones(sandbox):
    from software_factory import pipeline
    cfg = sandbox.factory(routing={"low": {"perf": "haiku"}}, surface_reviewers={"docs": {"writer": "sonnet"}}).config
    assert pipeline.known_reviewers(cfg) == [*roles.REVIEWERS, "perf", "writer"]
    steps = {s["id"]: s for s in pipeline.describe(cfg)["steps"]}
    assert steps["reviewer-code"]["off"] and not steps["reviewer-perf"]["off"] and not steps["reviewer-writer"]["off"]


def test_pipeline_layout(sandbox):
    import shutil
    from importlib import resources

    from software_factory import pipeline
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    cfg = sandbox.factory(routing=PIPELINE_ROUTING, surface_reviewers={"ui": {"ui": "haiku"}}).config
    data = pipeline.describe(cfg)
    with resources.as_file(resources.files("software_factory").joinpath("static/pipeline.js")) as path:
        script = (f"const {{ pipelineLayout, pipelineLines }} = require({json.dumps(str(path))});"
                  f"const d = {json.dumps(data)};"
                  "console.log(JSON.stringify({layout: pipelineLayout(d.steps, d.groups, d.edges),"
                  "lines: Object.fromEntries(d.steps.map((s) => [s.id, pipelineLines(s)]))}));")
        out = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    layout, lines = out["layout"], out["lines"]
    units, members = layout["units"], layout["members"]
    unit = {s["id"]: s["group"] or s["id"] for s in data["steps"]}
    assert set(units) == {"review"} | {s["id"] for s in data["steps"] if not s["group"]}
    assert set(members) == {s["id"] for s in data["steps"] if s["group"]}
    # each `next` edge goes to a strictly later column
    for e in data["edges"]:
        if e["kind"] == "next":
            a, b = units[unit.get(e["from"], e["from"])], units[unit.get(e["to"], e["to"])]
            assert b["col"] > a["col"] and a["row"] == b["row"] == "main", e
    # states reached only by exits sit below the main row
    main_bottom = max(u["y"] + u["h"] for u in units.values() if u["row"] == "main")
    for state in ("needs-info", "needs-human", "rejected"):
        assert units[state]["row"] == "exit" and units[state]["y"] > main_bottom
    assert units["needs-info"]["col"] == units["rejected"]["col"] == units["intake"]["col"]
    # no two boxes overlap; a group's members sit inside its frame
    boxes = [(k, v) for k, v in units.items() if k != "review"] + list(members.items())
    for i, (k1, p) in enumerate(boxes):
        for k2, q in boxes[i + 1:]:
            apart = (p["x"] + p["w"] <= q["x"] or q["x"] + q["w"] <= p["x"]
                     or p["y"] + p["h"] <= q["y"] or q["y"] + q["h"] <= p["y"])
            assert apart, (k1, k2)
        assert p["x"] + p["w"] <= layout["width"] and p["y"] + p["h"] <= layout["height"]
    frame = units["review"]
    for k, m in members.items():
        assert frame["x"] <= m["x"] and m["x"] + m["w"] <= frame["x"] + frame["w"], k
        assert frame["y"] <= m["y"] and m["y"] + m["h"] <= frame["y"] + frame["h"], k
    assert len(layout["paths"]) == len(data["edges"]) and all(p["d"].startswith("M") for p in layout["paths"])
    # the routing strings on the reviewer boxes
    assert lines["reviewer-code"] == ["low: haiku", "medium, high: sonnet"]
    assert lines["reviewer-security"] == ["high: opus"]
    assert lines["reviewer-ui"] == ["+ ui surface: haiku"] and lines["reviewer-ux"] == ["off"]
    assert lines["build"] == ["model: sonnet", "merges the base in first",
                              f"{len(cfg['protected_paths'])} protected, {len(cfg.forbidden_paths)} forbidden"]
    assert lines["merging"] == ["merge method: squash", "one PR at a time, base merged in",
                                "waits for the PR's checks (10s)", "merger: haiku, up to 2 fixes"]
    assert lines["approve"][-1] == "escalate_paths on"


def _pipeline_js(node, script: str):
    from importlib import resources
    with resources.as_file(resources.files("software_factory").joinpath("static/pipeline.js")) as path:
        script = f"const P = require({json.dumps(str(path))});" + script
        return json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)


def test_pipeline_zoom():
    import shutil
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    scroll_cases = [[1, 2, 300, 200, 0, 0, 20, 40], [1, 0.5, 100, 50, 400, 120, 20, 40],
                    [2.5, 3, 640, 380, 1200, 900, 20, 40], [0.25, 1.7, 0, 0, 0, 0, 16, 30], [1.3, 1.3, 10, 20, 30, 40, 5, 6]]
    out = _pipeline_js(node, f"""
        const W = P.pipelineWheelScale;
        console.log(JSON.stringify({{
          clamp: [0.1, 5, 1].map(P.pipelineZoomClamp),
          up: W(1, -100, 0, false), down: W(1, 100, 0, false),
          pinch: W(1, -10, 0, true), plain: W(1, -10, 0, false),
          lines: W(1, -3, 1, false), px: W(1, -48, 0, false),
          huge: [W(1, 1e6, 0, false), W(1, -1e6, 0, false), W(1, 1e6, 2, true), W(1, -1e6, 1, true)],
          scroll: {json.dumps(scroll_cases)}.map((a) => P.pipelineZoomScroll(...a)),
        }}));""")
    assert out["clamp"] == [0.25, 3, 1]
    assert out["up"] > 1 > out["down"]
    assert abs(out["up"] * out["down"] - 1) < 1e-9
    assert 1.15 < out["up"] < 1.25  # about 20% a mouse notch
    assert out["pinch"] > out["plain"] > 1
    assert abs(out["lines"] - out["px"]) < 1e-12
    assert out["huge"] == [0.25, 3, 0.25, 3]
    for (scale, nxt, x, y, left, top, ox, oy), got in zip(scroll_cases, out["scroll"]):
        if nxt == scale:
            assert got == {"left": left, "top": top}
            continue
        assert abs((left + x - ox) / scale - (got["left"] + x - ox) / nxt) < 1e-6
        assert abs((top + y - oy) / scale - (got["top"] + y - oy) / nxt) < 1e-6


def test_pipeline_wrap():
    import shutil
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    token = "x" * 30 + "y" * 10
    cases = [["model: claude-sonnet-4-5-20250929 → opus", 28], ["model: haiku", 28],
             ["model: haiku → opus → sonnet", 28], ["medium, high: claude-opus-4-1-20250805", 25], [token, 28]]
    out = _pipeline_js(node, f"console.log(JSON.stringify({json.dumps(cases)}.map(([t, n]) => P.pipelineWrap(t, n))));")
    # a space, then before the arrow: the second row's budget is 26
    assert out[0] == ["model:", "claude-sonnet-4-5-20250929", "→ opus"]
    assert out[1] == ["model: haiku"]
    assert out[2] == ["model: haiku → opus → sonnet"]  # exactly 28 characters
    # after the comma, then at a space, then a hard break of the 24-character id at the continuation budget, 23
    assert out[3] == ["medium,", "high:", "claude-opus-4-1-2025080", "5"]
    # one token longer than the budget: cut at the budget, nothing lost
    assert len(out[4][0]) == 28 and all(len(r) <= 26 for r in out[4][1:]) and "".join(out[4]) == token
    for rows, (text, n) in zip(out, cases):
        assert all(len(r) <= (n if i == 0 else n - 2) and r == r.strip() and r for i, r in enumerate(rows)), rows


def test_pipeline_rows_and_box_height(sandbox):
    import shutil

    from software_factory import pipeline
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    long = "claude-sonnet-4-5-20250929"
    rows_of = ("const rows = (w) => Object.fromEntries(d.steps.map((s) => [s.id, P.pipelineRows(s, w)]));"
               "console.log(JSON.stringify({layout: P.pipelineLayout(d.steps, d.groups, d.edges),"
               "lines: Object.fromEntries(d.steps.map((s) => [s.id, P.pipelineLines(s)])),"
               "wide: rows(230), narrow: rows(210),"
               "dflt: Object.fromEntries(d.steps.map((s) => [s.id, P.pipelineRows(s)]))}));")

    # the default config, short aliases: one row per line, none continued, but for the merging box's fixed lines that
    # were already longer than its 28 characters
    data = pipeline.describe(sandbox.factory(routing=PIPELINE_ROUTING, surface_reviewers={"ui": {"ui": "haiku"}}).config)
    out = _pipeline_js(node, f"const d = {json.dumps(data)};" + rows_of)
    for s in data["steps"]:
        if s["id"] == "merging":
            continue
        assert [r["text"] for r in out["dflt"][s["id"]]] == out["lines"][s["id"]], s["id"]
        assert not any(r["cont"] for r in out["dflt"][s["id"]]), s["id"]
    assert [r["text"] for r in out["dflt"]["merging"]] == [
        "merge method: squash", "one PR at a time,", "base merged in", "waits for the PR's checks", "(10s)",
        "merger: haiku, up to 2 fixes"]

    # a dated model with a fallback on spec and on the code reviewer
    cfg = sandbox.factory(routing={**PIPELINE_ROUTING, "low": {"code": long}}, surface_reviewers={"ui": {"ui": "haiku"}},
                          fallback_models={"spec-writer": "opus", "reviewer-code": "opus"}).config
    cfg.data["models"] = {**cfg.data["models"], "spec-writer": long}
    data = pipeline.describe(cfg)
    out = _pipeline_js(node, f"const d = {json.dumps(data)};" + rows_of)
    layout, units, members = out["layout"], out["layout"]["units"], out["layout"]["members"]
    # spec, a top-level box at 230px: 28 characters, the arrow on a row of its own
    spec = out["wide"]["spec"]
    assert [r["text"] for r in spec] == ["model:", long, "→ opus"]
    assert all(r["title"] == f"model: {long} → opus" for r in spec)
    assert [r["cont"] for r in spec] == [False, True, True]
    assert units["spec"]["h"] == 30 + len(spec) * 18 + 26
    # the code reviewer, a member box at 210px: 25 characters, so the dated id itself is cut
    code = out["narrow"]["reviewer-code"]
    assert [r["text"] for r in code][:3] == ["low:", long[:23], long[23:]]
    assert [r["text"] for r in out["wide"]["reviewer-code"]][:2] == ["low:", long]  # at 230px it fits on a row
    for rows, n in ((code, 25), (out["wide"]["reviewer-code"], 28), (spec, 28)):
        assert all(len(r["text"]) <= (n - 2 if r["cont"] else n) for r in rows), rows
    assert members["reviewer-code"]["w"] == 210 and members["reviewer-code"]["h"] == 30 + len(code) * 18 + 26
    # the layout still holds: no overlaps, members inside the frame, everything on the canvas
    boxes = [(k, v) for k, v in units.items() if k != "review"] + list(members.items())
    for i, (k1, p) in enumerate(boxes):
        for k2, q in boxes[i + 1:]:
            apart = (p["x"] + p["w"] <= q["x"] or q["x"] + q["w"] <= p["x"]
                     or p["y"] + p["h"] <= q["y"] or q["y"] + q["h"] <= p["y"])
            assert apart, (k1, k2)
        assert p["x"] + p["w"] <= layout["width"] and p["y"] + p["h"] <= layout["height"]
    frame = units["review"]
    for k, m in members.items():
        assert frame["x"] <= m["x"] and m["x"] + m["w"] <= frame["x"] + frame["w"], k
        assert frame["y"] <= m["y"] and m["y"] + m["h"] <= frame["y"] + frame["h"], k


def test_app_pipeline_box_renders_wrapped_rows():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    js = static.joinpath("app.js").read_text()
    body = js[js.index("function pipelineBox("):]
    body = body[:body.index("\n}\n")]
    assert "pipelineRows(step, pos.w)" in body and "title: r.title" in body and '"pnode-line cont"' in body
    assert ".pnode-line.cont { padding-left: 2ch; }" in static.joinpath("app.css").read_text()


def test_pipeline_edge_name(sandbox):
    import shutil
    from importlib import resources

    from software_factory import pipeline
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node isn't installed")
    data = pipeline.describe(sandbox.factory().config)
    edges = data["edges"] + [{"from": "intake", "to": "nowhere", "label": "X", "kind": "exit"}]
    with resources.as_file(resources.files("software_factory").joinpath("static/pipeline.js")) as path:
        script = (f"const {{ pipelineEdgeName }} = require({json.dumps(str(path))});"
                  f"const d = {json.dumps(data)}; const edges = {json.dumps(edges)};"
                  "console.log(JSON.stringify(edges.map((e) => pipelineEdgeName(e, d.steps, d.groups))));")
        names = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    named = {(e["from"], e["to"]): n for e, n in zip(edges, names)}
    assert named[("intake", "needs-info")] == "Intake to Needs info: NEEDS-INFO"
    assert named[("build", "review")] == "Builder to Reviewers: committed, pushed"
    assert named[("intake", "nowhere")] == "Intake to nowhere: X"


def test_app_js_pipeline_edges_focusable_and_highlight():
    from importlib import resources
    js = resources.files("software_factory").joinpath("static/app.js").read_text()
    body = js[js.index("async function renderPipeline() {"):]
    body = body[:body.index("\n}\n")]
    for needle in ('tabindex: "0"', 'role: "img"', '"aria-label"', "pipelineEdgeName(", 'class: "hit"',
                   "onmouseenter", "onmouseleave", "onfocus", "onblur", '"hl"', "pipe-arrow-"):
        assert needle in body, needle
    assert '["next", "loop", "exit", "hl"].map(arrow)' in body


def test_app_css_pipeline_edge_highlight():
    import re
    from importlib import resources
    css = resources.files("software_factory").joinpath("static/app.css").read_text()

    def rule(selector):
        m = re.search(r"(?:^|[},]\s*|\n)" + re.escape(selector) + r"\s*(?:,[^{]*)?\{([^}]*)\}", css)
        assert m, selector
        return m.group(1)
    assert "var(--accent)" in rule(".pedge.hl .line") and "pipe-arrow-hl" in rule(".pedge.hl .line")
    focus = rule(".pedge:focus-visible .line")
    assert "stroke-dasharray" in focus and "var(--accent)" in focus and "stroke-width: 3px" in focus
    # .pedge.exit.hl .line would otherwise outrank the focus rule on a focused exit edge
    assert re.search(r"\.pedge\.exit:focus-visible \.line\s*\{", css)
    assert "stroke: transparent" in rule(".pedge .hit")
    assert "var(--accent)" in rule(".pedge.hl text")
    assert "var(--accent)" in rule(".pnode.hl") and "var(--accent)" in rule(".pgroup.hl")
    assert "var(--accent)" in rule("#pipe-arrow-hl path")
    assert "outline: none" in rule(".pedge")


def test_viewport_meta_allows_zoom_and_safe_areas():
    from importlib import resources
    html = resources.files("software_factory").joinpath("static", "index.html").read_text()
    content = re.search(r'<meta name="viewport" content="([^"]*)">', html).group(1)
    assert content == "width=device-width, initial-scale=1, viewport-fit=cover"
    for part in ("viewport-fit=cover", "width=device-width", "initial-scale=1"):
        assert part in content
    assert "user-scalable=no" not in content and "maximum-scale" not in content


def test_blocker_chip_is_a_button_with_its_reason():
    from importlib import resources
    js = resources.files("software_factory").joinpath("static", "app.js").read_text()
    start = js.index("function blockerChip(")
    body = js[start:js.index("\n}\n", start)]
    assert 'h("button"' in body and 'type: "button"' in body and '"aria-label"' in body
    assert "e.stopPropagation()" in body and 'toast(' in body and '"info")' in body
    assert 'h("span"' not in body
    # every caller says which queued issue the chip belongs to, for the toast
    assert "blocked.map(blockerChip)" not in js and js.count("=> blockerChip(b, ") == 2


def test_phone_css_keeps_desktop_rules_first():
    from importlib import resources
    css = resources.files("software_factory").joinpath("static", "app.css").read_text()
    desktop = css.index("@media (max-width: 900px) {")
    touch = css.index("@media (max-width: 600px), (max-width: 900px) and (max-height: 500px) {")
    phone = css.index("@media (max-width: 600px) {")
    assert desktop < touch < phone < css.index("@media (prefers-reduced-motion: reduce)")
    assert "html, body { height: 100%; height: 100dvh;" in css
    assert "max-height: 62vh; max-height: 62dvh;" in css and "max-height: 26vh; max-height: 26dvh;" in css
    assert "max-height: 34vh; max-height: 34dvh;" in css
    for side in ("top", "right", "bottom", "left"):
        assert f"env(safe-area-inset-{side}, 0px)" in css
    # every phone selector is prefixed so that it doesn't apply in a VS Code tab (.embedded)
    touch_rules = css[touch:css.index("\n}\n", touch)].replace(":where(:root:not(.embedded)) ", "")
    fields = re.search(r"\n  (input, textarea, select[^{]*)\{([^}]*)\}", touch_rules)
    assert fields and "font-size: 16px" in fields.group(2)
    assert '.settings input[type="text"]' in fields.group(1)  # outranks the Settings view's font: inherit
    assert "min-height: 44px" in touch_rules and "stroke-width: 24px" in touch_rules
    assert ".table-wrap { overflow-x: auto; max-width: 100%; }" in css[:desktop]


def test_phone_graph_nodes_fit_their_44px_chips():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    js = static.joinpath("app.js").read_text()
    css = static.joinpath("app.css").read_text()
    touch = "(max-width: 600px), (max-width: 900px) and (max-height: 500px)"
    # app.js tests the same media query as app.css's touch block
    assert f'const TOUCH = "{touch}";' in js and f"@media {touch} {{" in css
    block = css[css.index(f"@media {touch} {{"):]
    block = block[:block.index("\n}\n")]
    assert ".gnode .line1 { height: 44px; }" in block
    assert ".gnode .blockers .pill { height: 44px;" in block
    # 24px top line + 20, and a 44px chip + its 4px gap: the node grows by what the CSS adds
    assert "const TOUCH_LINE_EXTRA = 20;" in js and "const TOUCH_CHIP_H = 48;" in js
    graph = js[js.index("function renderGraph("):]
    graph = graph[:graph.index("\n}\n")]
    assert "matchMedia(TOUCH).matches" in graph and "* chipH" in graph
    assert 'matchMedia(TOUCH).addEventListener("change"' in js
    # a Queue card's author gets its own row rather than being squeezed by the 44px buttons
    assert ".card .line1.reorder .by { order: 1; flex-basis: 100%; }" in block


def test_phone_hover_text_is_reachable_by_a_tap():
    from importlib import resources
    js = resources.files("software_factory").joinpath("static", "app.js").read_text()
    graph = js[js.index("function renderGraph("):]
    graph = graph[:graph.index("\n}\n")]
    pipeline = js[js.index("async function renderPipeline("):]
    pipeline = pipeline[:pipeline.index("\n}\n")]
    for body in (graph, pipeline):
        assert '"Hover over, tap or tab to an arrow to read it."' in body
        assert "onclick: () => el.focus()" in body
    assert 'h("div", { class: "graph-tip", role: "status" }, tipHint)' in pipeline
    assert 'box.addEventListener("click", () => box.focus())' in pipeline
    box = js[js.index("function pipelineBox("):]
    assert 'tabindex: "0"' in box[:box.index("\n}\n")]
    # the views' tables scroll in their own box
    assert js.count('h("table"') == js.count('h("div", { class: "table-wrap" }, h("table"') + 1  # usageJobTable
    assert 'h("div", { class: "table-wrap" }, usageJobTable(data))' in js


def test_app_js_front_views():
    from importlib import resources
    js = resources.files("software_factory").joinpath("static/app.js").read_text()
    assert 'pipeline: { label: "Pipeline", rest: "/pipeline", back: "Back to the pipeline" },' in js
    route = js[js.index("function route() {"):]
    route = route[:route.index("\n}\n")]
    assert "if (isFront(view)) {" in route and "renderPipeline();" in route
    assert ': "board");' in js[js.index("const savedView"):]  # savedView falls back to the board


def test_redact_data():
    from software_factory.sandbox import redact, redact_data
    secret = "s3cret-token-value"
    assert redact(f"a {secret} b {secret}", [secret]) == "a [redacted] b [redacted]"
    clean = {"summary": ["fine"], "n": 3, "nested": [{"x": "ok"}]}
    assert redact_data(clean, [secret]) == (clean, False) and redact_data(clean, [secret])[0] is clean
    dirty = {"summary": ["fine", f"saw {secret}"], "acceptance": [{"evidence": secret, "met": True}], secret: 1}
    assert redact_data(dirty, []) == (dirty, False) and redact_data(dirty, [])[0] is dirty
    out, changed = redact_data(dirty, [secret])
    assert changed and out == {"summary": ["fine", "saw [redacted]"], "acceptance": [{"evidence": "[redacted]",
                                                                                     "met": True}], secret: 1}
    assert dirty["summary"][1] == f"saw {secret}"  # the input is left alone
    assert redact_data(f"x{secret}", [secret]) == ("x[redacted]", True)


async def test_github_redacts_writes(sandbox):
    from conftest import FAKE_BIN
    secret = "s3cret-token-value"
    gh = github.GitHub(sandbox.repo, str(FAKE_BIN / "gh"))
    gh.secrets = lambda: [secret]
    sandbox.add_issue(1, "An issue")
    clean = "Line one\n\n  `code` — ünïcode\n"
    await gh.comment_issue(1, clean)
    await gh.comment_issue(1, f"held {secret}", marker=False)
    pr = await gh.create_pr("main", "some-branch", f"Title {secret}", clean)
    await gh.comment_pr(pr["number"], f"see {secret}")
    state = sandbox.gh()
    comments = state["issues"]["1"]["comments"]
    assert comments[0]["body"] == f"{github.MARKER}\n{clean}"
    assert comments[1]["body"] == "held [redacted]"
    created = state["prs"][str(pr["number"])]
    assert created["title"] == "Title [redacted]" and created["body"] == clean
    assert created["comments"][0]["body"] == f"{github.MARKER}\nsee [redacted]"
    await gh.edit_pr_body(pr["number"], f"body {secret}")
    assert sandbox.gh()["prs"][str(pr["number"])]["body"] == "body [redacted]"
    assert secret not in sandbox.gh_state.read_text()


async def test_github_commit_time_and_revision_commit_time(sandbox, monkeypatch):
    from software_factory import revision
    sha = "ab" * 20
    gh = github.GitHub(sandbox.repo, str(FAKE_BIN / "gh"))
    assert await gh.commit_time("owner/name", sha) == int(datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc).timestamp())
    assert ["api", f"repos/owner/name/commits/{sha}"] in sandbox.gh()["calls"]
    monkeypatch.setenv("FACTORY_GH", str(FAKE_BIN / "gh"))
    rev = revision.Revision(sha, None, "owner/name")
    assert await asyncio.to_thread(revision.commit_time, rev) == 1767323045

    sandbox.set_offline(True)
    with pytest.raises(CommandError):
        await gh.commit_time("owner/name", sha)
    assert await asyncio.to_thread(revision.commit_time, rev) is None


async def test_server_serves_job_files_and_run_logs(sandbox):
    sandbox.add_issue(1, "Add a feature file")
    f = sandbox.factory()
    job = await f.run_issue(1)
    await settle(f)
    app = create_app(f)
    with TestClient(app, base_url="http://localhost:8765") as client:
        info = client.get(f"/api/repos/repo/jobs/{job['id']}").json()
        assert "spec.md" in info["files"] and info["totals"]["cost_usd"] == pytest.approx(0.05)
        assert client.get(f"/api/repos/repo/jobs/{job['id']}/files/spec.md").text.startswith("# Spec:")
        assert client.get(f"/api/repos/repo/jobs/{job['id']}/files/../../config.toml").status_code in (404, 409)
        log = f.run_log(job, job["runs"][0]["id"])
        kinds = [i["k"] for chunk in log for i in chunk["items"]]
        assert kinds[:3] == ["note", "system", "text"] and "done" in kinds
        r = client.post(f"/api/repos/repo/jobs/{job['id']}/feedback", json={"text": ""})
        assert r.status_code == 409 and "empty" in r.json()["error"]
        assert client.post("/api/repos/repo/jobs/nope/merge", json={}).status_code == 409
        other = f.store.create({"number": 2, "title": "Escalated", "url": "u"})
        other["stage"] = "needs-human"
        f.store.save(other)
        r = client.post(f"/api/repos/repo/jobs/{other['id']}/merge", json={})
        assert r.status_code == 409 and "not approved" in r.json()["error"]


async def test_server_approve_endpoint(sandbox):
    sandbox.add_issue(1, "Approved by the approver")
    sandbox.add_issue(2, "Escalated by the approver")
    f = sandbox.factory()
    approved = await f.run_issue(1)
    await settle(f)
    sandbox.scenario(approver=[{"decision": "ESCALATE", "for_human": "OK?"}])
    asked = await f.run_issue(2)
    await settle(f)
    with TestClient(create_app(f), base_url="http://localhost:8765") as client:
        r = client.post(f"/api/repos/repo/jobs/{approved['id']}/approve", json={})
        assert r.status_code == 409 and "not needs-human" in r.json()["error"]
        r = client.post(f"/api/repos/repo/jobs/{asked['id']}/approve", json={})
        assert r.status_code == 200 and r.json()["stage"] == "merging" and r.json()["approval"]["login"] == "operator"


def _branch_with(sandbox, branch: str, change) -> None:
    """Make `branch` from origin/main in the sandbox repo, let `change(repo)` edit and stage files, commit, and go
    back to main."""
    repo = sandbox.repo
    sh(repo, "git", "checkout", "-q", "-b", branch, "origin/main")
    change(repo)
    sh(repo, "git", "commit", "-q", "-m", f"work on {branch}")
    sh(repo, "git", "checkout", "-q", "main")


def _repo_state(repo: Path) -> tuple[str, str]:
    return (sh(repo, "git", "for-each-ref", "--format=%(refname) %(objectname)"),
            sh(repo, "git", "status", "--porcelain=v1", "--branch"))


def test_changes_parsers_read_z_output():
    from software_factory.gitops import _parse_name_status, _parse_numstat
    names = "A\0new file.txt\0M\0kept.txt\0D\0gone.txt\0R087\0old.txt\0dir/new.txt\0T\0link\0"
    assert _parse_name_status(names) == [("added", None, "new file.txt"), ("modified", None, "kept.txt"),
                                         ("deleted", None, "gone.txt"), ("renamed", "old.txt", "dir/new.txt"),
                                         ("modified", None, "link")]
    nums = "3\t0\tnew file.txt\0" "1\t1\tkept.txt\0" "0\t2\tgone.txt\0" "1\t0\t\0old.txt\0dir/new.txt\0" "-\t-\tblob\0"
    assert _parse_numstat(nums) == {"new file.txt": (3, 0), "kept.txt": (1, 1), "gone.txt": (0, 2),
                                    "dir/new.txt": (1, 0), "blob": (None, None)}
    assert _parse_name_status("") == [] and _parse_numstat("") == {}


async def test_changes_lists_each_kind_of_file(sandbox):
    sandbox.advance_base("edit.txt", "one\ntwo\n")
    sandbox.advance_base("drop.txt", "a\nb\n")
    sandbox.advance_base("move.txt", "".join(f"line {i}\n" for i in range(20)))
    f = sandbox.factory()
    job = f.store.create({"number": 7, "title": "Change files", "url": "u"})

    def change(repo):
        (repo / "edit.txt").write_text("one\nTWO\nthree\n")
        (repo / "drop.txt").unlink()
        (repo / "moved.txt").write_text((repo / "move.txt").read_text() + "line 20\n")
        (repo / "move.txt").unlink()
        (repo / "blob.bin").write_bytes(b"\x00\x01\x02binary\x00")
        (repo / "dir").mkdir()
        (repo / "dir" / "a file.txt").write_text("hello\n")
        sh(repo, "git", "add", "-A")

    _branch_with(sandbox, job["branch"], change)
    before = _repo_state(sandbox.repo)
    with TestClient(create_app(f), base_url="http://localhost:8765") as client:
        r = client.get(f"/api/repos/repo/jobs/{job['id']}/changes")
    assert r.status_code == 200
    body = r.json()
    assert _repo_state(sandbox.repo) == before
    assert body["available"] and body["reason"] is None and body["base"]["ref"] == "origin/main"
    assert body["base"]["sha"] == sh(sandbox.repo, "git", "rev-parse", "origin/main").strip()
    assert body["head"] == {"ref": job["branch"],
                            "sha": sh(sandbox.repo, "git", "rev-parse", f"refs/heads/{job['branch']}").strip()}
    files = {x["path"]: x for x in body["files"]}
    assert files["edit.txt"] == {"path": "edit.txt", "old_path": None, "status": "modified",
                                 "additions": 2, "deletions": 1, "binary": False}
    assert files["drop.txt"] == {"path": "drop.txt", "old_path": None, "status": "deleted",
                                 "additions": 0, "deletions": 2, "binary": False}
    assert files["moved.txt"] == {"path": "moved.txt", "old_path": "move.txt", "status": "renamed",
                                  "additions": 1, "deletions": 0, "binary": False}
    assert files["blob.bin"] == {"path": "blob.bin", "old_path": None, "status": "added",
                                 "additions": None, "deletions": None, "binary": True}
    assert files["dir/a file.txt"]["status"] == "added" and files["dir/a file.txt"]["additions"] == 1
    assert set(files) == {"edit.txt", "drop.txt", "moved.txt", "blob.bin", "dir/a file.txt"}
    assert body["totals"] == {"files": 5, "additions": 4, "deletions": 3}


async def test_changes_skip_what_the_base_brought_in(sandbox):
    f = sandbox.factory()
    job = f.store.create({"number": 8, "title": "Branch with a merge", "url": "u"})

    def change(repo):
        (repo / "mine.txt").write_text("mine\n")
        sh(repo, "git", "add", "mine.txt")

    _branch_with(sandbox, job["branch"], change)
    sandbox.advance_base("theirs.txt", "theirs\n")
    sh(sandbox.repo, "git", "checkout", "-q", job["branch"])
    sh(sandbox.repo, "git", "fetch", "-q", "origin")
    sh(sandbox.repo, "git", "merge", "-q", "--no-edit", "origin/main")
    sh(sandbox.repo, "git", "checkout", "-q", "main")
    with TestClient(create_app(f), base_url="http://localhost:8765") as client:
        body = client.get(f"/api/repos/repo/jobs/{job['id']}/changes").json()
    assert [x["path"] for x in body["files"]] == ["mine.txt"]
    assert body["base"]["sha"] == sh(sandbox.repo, "git", "merge-base", "origin/main", job["branch"]).strip()


async def test_changes_without_a_branch(sandbox):
    f = sandbox.factory()
    waiting = f.store.create({"number": 9, "title": "Not started", "url": "u"})
    merged = f.store.create({"number": 10, "title": "Merged", "url": "u"})
    merged.update(stage="merged", base_sha=sh(sandbox.repo, "git", "rev-parse", "HEAD").strip())
    f.store.save(merged)
    before = _repo_state(sandbox.repo)
    with TestClient(create_app(f), base_url="http://localhost:8765") as client:
        for job, reason in ((waiting, "not-started"), (merged, "branch-gone")):
            r = client.get(f"/api/repos/repo/jobs/{job['id']}/changes")
            assert r.status_code == 200
            body = r.json()
            assert body["available"] is False and body["reason"] == reason and body["message"]
            assert body["base"] is None and body["head"] is None and body["files"] == []
            assert body["totals"] == {"files": 0, "additions": 0, "deletions": 0}
    assert _repo_state(sandbox.repo) == before


async def test_changes_unknown_job_and_repo(sandbox):
    f = sandbox.factory()
    with TestClient(create_app(f), base_url="http://localhost:8765") as client:
        r = client.get("/api/repos/repo/jobs/nope/changes")
        assert r.status_code == 409 and "no job" in r.json()["error"]
        r = client.get("/api/repos/nope/jobs/nope/changes")
        assert r.status_code == 404 and "error" in r.json()


async def test_terminate_falls_back_when_killpg_is_refused(monkeypatch):
    import asyncio
    import os

    from software_factory import proc

    child = await asyncio.create_subprocess_exec("sleep", "30", start_new_session=True)

    def refused(pid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "killpg", refused)
    await proc.terminate(child, grace=5)
    assert child.returncode is not None


# ---- cli ------------------------------------------------------------------------


def test_init_scaffolds_a_python_repo(tmp_path, monkeypatch):
    repo = tmp_path / "proj"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    (repo / "pyproject.toml").write_text('[project]\nname="x"\n[dependency-groups]\ndev=["pytest","ruff"]\n')
    (repo / "uv.lock").write_text("")
    monkeypatch.chdir(repo)
    assert cli.main(["init", "--no-labels", "--agents"]) == 0
    assert not (repo / "factory" / "checks.sh").exists()
    workflow = (repo / ".github" / "workflows" / "ci.yml").read_text()
    assert "on:\n  pull_request:\n  push:\n    branches: [main]\n" in workflow
    assert "      - uses: actions/checkout@" in workflow and "      - uses: astral-sh/setup-uv@" in workflow
    steps = workflow[workflow.index("    steps:"):]
    assert [line.strip() for line in steps.splitlines() if "run:" in line] == [
        "- run: uv sync --frozen --quiet", "- run: uv run ruff check .", "- run: uv run pytest -q"]
    assert "{{" not in workflow.replace("${{ github.ref }}", "")
    config = (repo / "factory" / "config.toml").read_text()
    assert 'base_branch = "main"' in config and '".github/workflows/*"' in config and "checks_timeout" not in config
    assert (repo / "factory" / "agents" / "builder.md").exists()
    assert "/factory/jobs/" in (repo / ".gitignore").read_text()
    # Running it again keeps what's there, and a repo with any workflow of its own gets no starter, even with --force.
    (repo / ".github" / "workflows" / "ci.yml").unlink()
    (repo / ".github" / "workflows" / "test.yaml").write_text("custom")
    assert cli.main(["init", "--no-labels", "--force"]) == 0
    assert [p.name for p in (repo / ".github" / "workflows").iterdir()] == ["test.yaml"]
    assert (repo / ".github" / "workflows" / "test.yaml").read_text() == "custom"
    assert (repo / ".gitignore").read_text().count("/factory/jobs/") == 1
    assert (repo / ".gitignore").read_text().count("/factory/replays/") == 1
    assert (repo / ".gitignore").read_text().count("/factory/queue-order.json") == 1
    assert (repo / ".gitignore").read_text().count("/factory/auto-refresh.json") == 1


ROOT = Path(__file__).resolve().parents[1]


def fake_code(tmp_path: Path, monkeypatch) -> Path:
    """Puts the fake `code` first on PATH and returns its log; `factory vscode` writes its temporary files to
    tmp_path/tmp, which a test can check is left empty."""
    bin_dir = tmp_path / "codebin"
    bin_dir.mkdir()
    (bin_dir / "code").symlink_to(FAKE_BIN / "code")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CODE_LOG", str(tmp_path / "code.jsonl"))
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    return tmp_path / "code.jsonl"


def code_calls(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_vscode_builds_and_installs(tmp_path, monkeypatch, capsys):
    log = fake_code(tmp_path, monkeypatch)
    assert cli.main(["vscode"]) == 0
    [call] = code_calls(log)
    assert call["argv"][0] == "--install-extension" and call["argv"][1].endswith(".vsix") and call["argv"][2:] == [
        "--force"]
    assert len(call["argv"]) == 3 and not Path(call["argv"][1]).exists() and not list((tmp_path / "tmp").iterdir())
    assert {"extension.vsixmanifest", "[Content_Types].xml", "extension/package.json", "extension/extension.js",
            "extension/lib/cli.js", "extension/lib/update.js", "extension/fingerprint.json"} <= set(call["files"])
    fp = vsix.fingerprint(ROOT / "vscode")
    assert json.loads(call["fingerprint"]) == {"fingerprint": fp}
    assert Path(call["argv"][1]).name == f"software-factory-{fp}.vsix"
    out = capsys.readouterr().out
    assert out == (f"Installed the Software Factory extension (build {fp}) with {tmp_path / 'codebin' / 'code'}.\n"
                   "Open VS Code windows pick it up after Developer: Reload Window.\n")


def test_vsix_manifest_and_content_types(tmp_path):
    package = vsix.build(ROOT / "vscode", tmp_path)
    with zipfile.ZipFile(package) as z:
        names = z.namelist()
        manifest = z.read("extension.vsixmanifest").decode()
        types = z.read("[Content_Types].xml").decode()
        assert z.read("extension/package.json") == (ROOT / "vscode" / "package.json").read_bytes()
    pkg = json.loads((ROOT / "vscode" / "package.json").read_text())
    assert f'Id="{pkg["name"]}" Version="{pkg["version"]}" Publisher="{pkg["publisher"]}"' in manifest
    assert f'Value="{pkg["engines"]["vscode"]}"' in manifest and "<License>extension/LICENSE</License>" in manifest
    assert 'Path="extension/README.md"' in manifest
    for ext, kind in (("json", "application/json"), ("js", "application/javascript"), ("md", "text/markdown"),
                      ("vsixmanifest", "text/xml")):
        assert f'<Default Extension="{ext}" ContentType="{kind}" />' in types
    assert '<Override PartName="/extension/LICENSE" ContentType="text/plain" />' in types
    assert [n for n in names if n.startswith("extension/")] == [f"extension/{rel}" for rel, _ in
                                                                 vsix.shipped_files(ROOT / "vscode")] + [
        "extension/fingerprint.json"]
    for icon in ("media/factory-light.svg", "media/factory-dark.svg"):
        assert icon in [rel for rel, _ in vsix.shipped_files(ROOT / "vscode")] and f"extension/{icon}" in names
    bare = tmp_path / "bare"
    bare.mkdir()
    (bare / "package.json").write_text(json.dumps({"name": "a&b", "description": "<x>"}))
    manifest = zipfile.ZipFile(vsix.build(bare, tmp_path)).read("extension.vsixmanifest").decode()
    assert 'Id="a&amp;b"' in manifest and "&lt;x&gt;" in manifest
    assert "LICENSE" not in manifest and "README" not in manifest


def test_vscode_without_code_says_where_it_looked(tmp_path, monkeypatch, capsys):
    log = fake_code(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    places = (str(tmp_path / "a" / "code"), str(tmp_path / "b" / "code"))
    monkeypatch.setattr(vsix, "CODE_LOCATIONS", places)
    assert cli.main(["vscode"]) == 1
    err = capsys.readouterr().err
    assert "couldn't find VS Code's `code` command" in err and "PATH" in err and "--code /path/to/code" in err
    assert all(p in err for p in places)
    assert code_calls(log) == [] and not list((tmp_path / "tmp").iterdir())


def test_vscode_code_option(tmp_path, monkeypatch, capsys):
    log = fake_code(tmp_path, monkeypatch)
    other = tmp_path / "other"
    other.mkdir()
    (other / "code").write_text(f"#!/bin/sh\ntouch {tmp_path / 'wrong'}\nexit 1\n")
    (other / "code").chmod(0o755)
    monkeypatch.setenv("PATH", f"{other}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cli.main(["vscode", "--code", "~/codebin/code"]) == 0
    assert len(code_calls(log)) == 1 and not (tmp_path / "wrong").exists()
    assert f"with {tmp_path / 'codebin' / 'code'}." in capsys.readouterr().out
    assert cli.main(["vscode", "--code", str(tmp_path / "missing")]) == 1
    assert capsys.readouterr().err == f"factory: --code {tmp_path / 'missing'} isn't an executable file\n"
    assert len(code_calls(log)) == 1 and not (tmp_path / "wrong").exists()


def test_vscode_install_failure_removes_the_file(tmp_path, monkeypatch, capsys):
    log = fake_code(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_CODE_FAIL", "Failed Installing Extensions: it broke")
    assert cli.main(["vscode"]) == 1
    [call] = code_calls(log)
    assert not Path(call["argv"][1]).exists() and not list((tmp_path / "tmp").iterdir())
    code = tmp_path / "codebin" / "code"
    assert capsys.readouterr().err.splitlines()[-1] == (
        f"factory: {code} --install-extension failed: Failed Installing Extensions: it broke")
    broken = tmp_path / "broken"
    broken.write_text("#!/nonexistent/interpreter\n")
    broken.chmod(0o755)
    assert cli.main(["vscode", "--code", str(broken)]) == 1  # can't be started
    assert capsys.readouterr().err.startswith(f"factory: {broken} --install-extension failed: ")
    assert not list((tmp_path / "tmp").iterdir())


def test_vscode_twice(tmp_path, monkeypatch, capsys):
    log = fake_code(tmp_path, monkeypatch)
    assert cli.main(["vscode"]) == 0
    assert cli.main(["vscode"]) == 0
    assert [c["argv"][2] for c in code_calls(log)] == ["--force", "--force"]
    assert capsys.readouterr().out.count("Installed the Software Factory extension") == 2


def test_fingerprint_changes_with_the_files(tmp_path):
    small = tmp_path / "small"
    small.mkdir()
    (small / "b.js").write_bytes(b"bb")
    (small / "a.json").write_bytes(b"{}")
    digest = hashlib.sha256(b"a.json\x002\x00{}" + b"b.js\x002\x00bb").hexdigest()[:16]
    assert vsix.fingerprint(small) == digest

    src = tmp_path / "ext"
    shutil.copytree(ROOT / "vscode", src, ignore=shutil.ignore_patterns("node_modules", ".*", "*.vsix",
                                                                        "fingerprint.json"))
    first = vsix.fingerprint(src)
    assert first == vsix.fingerprint(ROOT / "vscode") and re.fullmatch(r"[0-9a-f]{16}", first)
    (src / "fingerprint.json").write_text('{"fingerprint": "x"}')
    (src / ".DS_Store").write_text("x")
    (src / ".git").mkdir()
    (src / ".git" / "HEAD").write_text("x")
    (src / "node_modules" / "m").mkdir(parents=True)
    (src / "node_modules" / "m" / "index.js").write_text("x")
    (src / "old.vsix").write_text("x")
    (src / "lib" / "fingerprint.json").write_text("x")  # only the top-level one is left out
    assert vsix.fingerprint(src) != first
    (src / "lib" / "fingerprint.json").unlink()
    assert vsix.fingerprint(src) == first
    assert "fingerprint.json" not in [rel for rel, _ in vsix.shipped_files(src)]
    js = src / "lib" / "cli.js"
    original = js.read_bytes()
    js.write_bytes(original[:-1] + b"X")
    assert vsix.fingerprint(src) != first
    js.write_bytes(original)
    assert vsix.fingerprint(src) == first
    (src / "lib" / "new.js").write_text("")
    assert vsix.fingerprint(src) != first
    (src / "lib" / "new.js").unlink()
    js.rename(src / "lib" / "cli2.js")
    assert vsix.fingerprint(src) != first


def test_doctor_reports_the_extension(sandbox, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FACTORY_SRT", "/nonexistent/srt")  # keep the sandbox self-test out of this
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    fp = vsix.fingerprint(ROOT / "vscode")

    def doctor() -> tuple[int, str]:
        code = cli.main(["doctor", "--repo", str(sandbox.repo)])
        lines = capsys.readouterr().out.splitlines()
        at = next(i for i, line in enumerate(lines) if "runtime state gitignored" in line)
        return code, lines[at + 1]

    code, line = doctor()
    assert line == "note  VS Code extension: not installed; `factory vscode` installs it"
    fake_code(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_CODE_EXTENSIONS", str(home / ".vscode" / "extensions"))
    assert cli.main(["vscode"]) == 0
    assert doctor() == (code, f"ok    VS Code extension: up to date (build {fp})")
    [installed] = (home / ".vscode" / "extensions").iterdir()
    (installed / "fingerprint.json").write_text('{"fingerprint": "0000000000000000"}')
    assert doctor() == (code, "note  VS Code extension: out of date; run `factory vscode` to update it")
    (installed / "fingerprint.json").unlink()
    assert doctor() == (code, "note  VS Code extension: out of date; run `factory vscode` to update it")
    monkeypatch.setattr(vsix, "source_dir", lambda package_dir=None: None)
    assert doctor() == (code, "note  VS Code extension: the factory's copy of its files wasn't found")


def test_wheel_contains_the_extension(tmp_path):
    if shutil.which("uv") is None:
        pytest.skip("uv isn't installed")
    subprocess.run(["uv", "build", "--wheel", "--out-dir", str(tmp_path / "dist")], cwd=ROOT, check=True,
                   capture_output=True)
    [wheel] = (tmp_path / "dist").glob("*.whl")
    with zipfile.ZipFile(wheel) as z:
        z.extractall(tmp_path / "unpacked")
    package = tmp_path / "unpacked" / "software_factory"
    shipped = [rel for rel, _ in vsix.shipped_files(ROOT / "vscode")]
    assert "package.json" in shipped and "lib/update.js" in shipped
    assert "media/factory-light.svg" in shipped and "media/factory-dark.svg" in shipped
    assert [rel for rel, _ in vsix.shipped_files(package / "vscode_extension")] == shipped
    assert vsix.source_dir(package) == package / "vscode_extension"
    assert vsix.fingerprint(package / "vscode_extension") == vsix.fingerprint(ROOT / "vscode")
    assert vsix.source_dir(ROOT / "src" / "software_factory") == ROOT / "vscode"
    assert vsix.source_dir(tmp_path / "nowhere" / "a" / "software_factory") is None


def test_permission_mode_is_configurable(sandbox):
    from software_factory.config import ConfigError
    f = sandbox.factory()
    assert roles.agent_spec(f.config, "intake", "haiku", None).permission_mode == "auto"
    f.config.data["permissions"]["mode"] = "dontAsk"
    f.config.data["permissions"]["deny"] = ["Bash(rm *)"]
    spec = roles.agent_spec(f.config, "reviewer-code", "haiku", None)
    assert spec.permission_mode == "dontAsk" and "Bash(rm *)" in spec.disallowed and "Bash(gh *)" in spec.disallowed
    f.config.data["permissions"]["mode"] = "bypassPermissions"
    with pytest.raises(ConfigError):
        roles.agent_spec(f.config, "intake", "haiku", None)


def test_merging_can_go_back_to_build():
    assert "build" in TRANSITIONS["merging"]
    job = make_job(stage="merging")
    move(job, "build")
    assert job["stage"] == "build"


def test_only_the_builder_and_the_merger_may_merge(sandbox):
    f = sandbox.factory()
    for role in ("builder", "merger"):
        spec = roles.agent_spec(f.config, role, "sonnet", sandbox.repo)
        assert "Bash(git merge *)" in spec.allowed and {"Edit", "Write"} <= set(spec.tools)
        assert {"Bash(git push *)", "Bash(gh *)"} <= set(spec.disallowed)
        assert not any("checks.sh" in rule for rule in spec.allowed)
    for role in ("reviewer-code", "approver"):
        assert "Bash(git merge *)" not in roles.agent_spec(f.config, role, "haiku", sandbox.repo).allowed


def test_build_tasks_name_a_base_conflict(sandbox):
    f = sandbox.factory()
    sync = {"base": "main", "paths": ["a.py", "b.py"], "output": "CONFLICT"}
    changes = {"kind": "changes", "round": 1, "reviewers": ["code"], "sync": sync}
    task = f._build_task(make_job(round=2), {"kind": "fixup", "problems": ["uncommitted changes: a.py"],
                                             "previous": changes})
    assert "origin/main" in task and "a.py, b.py" in task and "git add" in task
    task = f._build_task(make_job(round=2), changes)
    assert task.startswith("Build round 2: reviewers asked for changes in round 1 (code).")
    assert "- a.py\n- b.py" in task and "git merge origin/main" in task and "Then do the round's work." in task
    assert "merge" not in f._build_task(make_job(round=2), {k: v for k, v in changes.items() if k != "sync"})


def test_jobs_from_before_the_gate_was_removed_still_load(sandbox):
    from software_factory.store import upgrade
    assert upgrade(make_job(stage="gate"))["stage"] == "review"
    assert upgrade(make_job(stage="cancelled", resume_stage="gate"))["resume_stage"] == "review"
    assert "gate" not in TRANSITIONS and "gate" not in RUNNING and "review" in TRANSITIONS["build"]
    # A build round the factory no longer has (a gate failure, a conflict round) restarts as a resumed round.
    f = sandbox.factory()
    job = f.store.create({"number": 1, "title": "Old", "url": "u"})
    job.update(stage="build", round=2, build_reason={"kind": "gate", "round": 1})
    f.store.save(job)
    f.startup()
    assert f.store.get(job["id"])["build_reason"] == {"kind": "resume"}


def test_ci_workflow_runs_every_test_group():
    """Each group in tests/conftest.py has its own CI job, so no test is left out of the PR's checks."""
    from conftest import ALL_GROUPS, GROUPS
    from software_factory.verifications import workflow_jobs
    root = Path(__file__).parent.parent
    text = (root / ".github" / "workflows" / "ci.yml").read_text()
    assert workflow_jobs(text) == ["lint", *(f"tests-{g}" for g in ALL_GROUPS)]
    for group in ALL_GROUPS:
        job = text[text.index(f"\n  tests-{group}:\n"):].split("\n\n", 1)[0]
        assert f"      - run: uv run pytest -q --group {group}\n" in job + "\n"
        assert f"',tests-{group},'" in job  # the CI_SKIP switch names the job by its id
        assert ("github.event_name != 'pull_request'" in job) == (group == "extended")
    assert "on:\n  pull_request:\n  push:\n    branches: [main]\n" in text
    # The merge step waits for exactly the jobs a pull request runs (factory/config.toml, [ci] wait_for).
    import tomllib
    wait_for = tomllib.loads((root / "factory" / "config.toml").read_text())["ci"]["wait_for"]
    assert wait_for == ["CI / lint", *(f"CI / tests ({g})" for g in ALL_GROUPS if g != "extended")]
    assert text.startswith("#") and "\nname: CI\n" in text
    for group in ALL_GROUPS:
        assert f"  tests-{group}:\n    name: tests ({group})\n" in text
    # every file a group names exists, and the lint job checks what the README says it does
    assert all((root / "tests" / f"{stem}.py").is_file() for stem in GROUPS)
    assert "      - run: uv run ruff check src tests --select F,E9\n" in text


def test_ci_and_merge_settings_are_checked(sandbox):
    from software_factory.config import ConfigError
    cfg = sandbox.factory().config
    assert cfg.ci == {"required": True, "poll": 0.02, "timeout": 10, "none_after": 0.2, "settle": 0, "wait_for": [],
                      "reruns": 0}
    assert sandbox.factory(ci={}).config.ci["reruns"] == 1
    assert cfg.merge_fix_attempts == 2 and cfg.model("merger") == "haiku"
    for bad in ({"required": "yes"}, {"poll": -1}, {"timeout": "soon"}, {"none_after": True}, {"settle": None},
                {"wait_for": "CI / tests"}, {"wait_for": [""]}, {"wait_for": [1]}):
        with pytest.raises(ConfigError, match=r"\[ci\]"):
            sandbox.factory(ci=bad).config.ci
    for bad in (-1, 1.5, True, "2"):
        with pytest.raises(ConfigError, match=r"\[ci\] reruns"):
            sandbox.factory(ci={"reruns": bad}).config.ci
    for bad in (-1, 1.5, True, "2"):
        with pytest.raises(ConfigError, match=r"\[merge\] fix_attempts"):
            sandbox.factory(merge={"fix_attempts": bad}).config.merge_fix_attempts


def test_check_states_and_verdicts():
    from software_factory.github import check_state, checks_verdict

    def run(status, conclusion="", **extra):
        return {"__typename": "CheckRun", "name": "tests", "workflowName": "CI", "status": status,
                "conclusion": conclusion, "detailsUrl": "https://github.com/a/b/actions/runs/7/job/1", **extra}
    states = {c: check_state(run("COMPLETED", c))["state"]
              for c in ("SUCCESS", "NEUTRAL", "SKIPPED", "FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED")}
    assert states == {"SUCCESS": "pass", "NEUTRAL": "pass", "SKIPPED": "skip", "FAILURE": "fail",
                      "CANCELLED": "fail", "TIMED_OUT": "fail", "ACTION_REQUIRED": "fail"}
    assert check_state(run("IN_PROGRESS")) == {"name": "CI / tests", "state": "pending",
                                               "url": "https://github.com/a/b/actions/runs/7/job/1"}
    assert check_state(run("QUEUED", workflowName=""))["name"] == "tests"
    status = [check_state({"__typename": "StatusContext", "context": "deploy", "state": s, "targetUrl": "u"})
              for s in ("SUCCESS", "PENDING", "EXPECTED", "FAILURE", "ERROR")]
    assert [s["state"] for s in status] == ["pass", "pending", "pending", "fail", "fail"]
    assert status[0] == {"name": "deploy", "state": "pass", "url": "u"}

    def verdict(*states):
        return checks_verdict([{"name": str(i), "state": s} for i, s in enumerate(states)])
    assert verdict() == "NONE" and verdict("pass", "skip") == "PASS" and verdict("skip") == "PASS"
    # A failure is only final once nothing is still running: the failed output is read once, complete.
    assert verdict("fail", "pending") == "PENDING" and verdict("fail", "pass") == "FAIL"


def test_base_failures_match_by_exact_name():
    from software_factory.github import base_failures

    base = [{"name": "CI / tests", "state": "fail", "url": "u1"}, {"name": "CI / lint", "state": "pending", "url": None},
            {"name": "CI / docs", "state": "skip", "url": None}, {"name": "CI / build", "state": "pass", "url": None},
            {"name": "CI / extended", "state": "fail", "url": "u2"}, {"name": "deploy", "state": "fail", "url": "u3"}]
    failed = ["deploy", "CI / lint", "ci / tests", "CI / docs", "CI / build", "CI / tests"]
    assert base_failures(failed, base) == (["deploy", "CI / tests"], ["CI / lint", "ci / tests", "CI / docs",
                                                                        "CI / build"])
    assert base_failures(["CI / tests"], base) == (["CI / tests"], [])
    assert base_failures([], base) == ([], []) and base_failures(["CI / tests"], []) == ([], ["CI / tests"])


async def test_commit_checks_names_checks_like_pr_checks(tmp_path, monkeypatch):
    sha = "a" * 40
    commit = "repos/{owner}/{repo}/commits/"
    actions = {"slug": "github-actions"}
    lists = {
        f"{commit}{sha}/check-runs": [
            {"name": "tests", "status": "completed", "conclusion": "failure", "app": actions, "check_suite": {"id": 5},
             "details_url": "https://github.com/a/b/actions/runs/7/job/1"},
            {"name": "gone", "status": "completed", "conclusion": "success", "app": actions, "check_suite": {"id": 6},
             "details_url": None},
            {"name": "Mintlify Deployment", "status": "in_progress", "conclusion": None, "app": {"slug": "mintlify"},
             "check_suite": {"id": 9}, "details_url": "https://mintlify.com"}],
        f"{commit}{sha}/status": [{"context": "external/deploy-preview", "state": "success",
                                   "target_url": "https://ci.example.com/build/7"}],
        "repos/{owner}/{repo}/actions/workflows": [{"id": 1, "name": "CI"}],
        # A run's own name is its title when the workflow sets `run-name`; a deleted workflow isn't listed.
        f"repos/{{owner}}/{{repo}}/actions/runs?head_sha={sha}": [
            {"check_suite_id": 5, "workflow_id": 1, "name": "v2 / production"},
            {"check_suite_id": 6, "workflow_id": 2, "name": "Old"}]}
    read = []

    async def fake_read(path):
        read.append(path)
        if "/gone/" in path:
            raise CommandError(["gh"], 1, "gh: Ref not found (HTTP 404)")
        if "/down/" in path:
            raise CommandError(["gh"], 1, "gh: HTTP 502")
        return {"sha": sha}

    async def fake_list(path, key=None):
        return lists[path]
    gh = github.GitHub(tmp_path)
    monkeypatch.setattr(gh, "_read", fake_read)
    monkeypatch.setattr(gh, "_read_list", fake_list)
    assert await gh.commit_checks("release/1") == {"commit": sha, "checks": [
        {"name": "CI / tests", "state": "fail", "url": "https://github.com/a/b/actions/runs/7/job/1"},
        {"name": "Old / gone", "state": "pass", "url": None},
        {"name": "Mintlify Deployment", "state": "pending", "url": "https://mintlify.com"},
        {"name": "external/deploy-preview", "state": "pass", "url": "https://ci.example.com/build/7"}]}
    assert read == [f"{commit}release%2F1/status?per_page=1"]

    lists[f"{commit}{sha}/check-runs"] = lists[f"{commit}{sha}/status"] = []
    assert await gh.commit_checks("main") == {"commit": sha, "checks": []}
    with pytest.raises(RuntimeError, match="gone isn't a commit"):
        await gh.commit_checks("gone")
    with pytest.raises(CommandError, match="502"):
        await gh.commit_checks("down")


async def test_recording_github_refuses_commit_checks(tmp_path):
    from software_factory.replay import RecordingGitHub
    gh = RecordingGitHub(tmp_path, tmp_path / "skipped.jsonl")
    gh.binary = str(tmp_path / "no-gh")  # running it would fail
    with pytest.raises(Refused, match="a replay doesn't read GitHub"):
        await gh.commit_checks("main")
    with pytest.raises(Refused, match="a replay doesn't call gh"):
        await gh._read("repos/{owner}/{repo}/pulls")


def test_watch_interval_below_minimum_is_refused(sandbox, capsys):
    from software_factory.config import ConfigError, check_watch_interval
    for bad in (10, -5, 29, 45.5, True, "60"):
        with pytest.raises(ConfigError):
            check_watch_interval(bad)
    assert [check_watch_interval(v) for v in (0, 30, 600)] == [0, 30, 600]
    with pytest.raises(ConfigError):
        sandbox.factory(watch={"interval": 10})
    assert cli.main(["serve", "--foreground", "--repo", str(sandbox.repo), "--watch", "10"]) == 1
    assert "factory: [watch] interval must be 0 (off) or at least 30 seconds, got 10" in capsys.readouterr().err


def test_issues_interval_below_minimum_is_refused(sandbox):
    from software_factory.config import ConfigError, check_issues_interval
    for bad in (3, -1, 2.5, True, "7"):
        with pytest.raises(ConfigError):
            check_issues_interval(bad)
    assert [check_issues_interval(v) for v in (0, 5, 600)] == [0, 5, 600]
    with pytest.raises(ConfigError, match=r"\[watch\] issues_interval"):
        sandbox.factory(watch={"interval": 60, "issues_interval": 3})
    f = sandbox.factory(watch={"interval": 30, "issues_interval": 60})
    assert f.issues_interval == 0 and f.auto_state()["issues_interval"] == 0
    assert sandbox.factory(watch={"interval": 60, "issues_interval": 7}).auto_state()["issues_interval"] == 7


def test_resolve_watch(tmp_path):
    from software_factory.config import Config, ConfigError, Paths
    on, off = Config({"watch": {"interval": 120}}, Paths(tmp_path)), Config({"watch": {"interval": 0}}, Paths(tmp_path))
    assert cli.resolve_watch(None, on) == 120 and cli.resolve_watch(None, off) == 0
    assert cli.resolve_watch("", on) == 120 and cli.resolve_watch("", off) == 60
    assert cli.resolve_watch("45", off) == 45 and cli.resolve_watch("0", on) == 0
    for bad in ("10", "abc", "45.5"):
        with pytest.raises(ConfigError):
            cli.resolve_watch(bad, on)


# ---- denials ------------------------------------------------------------------------


def bash(command: str) -> dict:
    return {"command": command}


def test_denial_classification_both_modes():
    rules = list(roles.DENY)
    for cmd in ("git push origin main", "gh pr create"):
        for mode in ("auto", "dontAsk"):
            assert denials.classify("Bash", bash(cmd), mode, rules) == "deny-rule"
    assert denials.classify("Bash", bash("uv run pytest"), "auto", rules) == "classifier"
    assert denials.classify("Bash", bash("uv run pytest"), "dontAsk", rules) == "allowlist"
    assert denials.classify("Bash", bash("cd src && git push"), "auto", rules) == "deny-rule"
    assert denials.classify("Bash", bash("git pushx"), "auto", rules) == "classifier"
    assert denials.classify("Edit", {"file_path": "/etc/x"}, "auto", ["Edit(//etc/**)"]) == "deny-rule"
    assert denials.classify("Edit", {"file_path": "/home/x"}, "auto", ["Edit(//etc/**)", "Bash(", 3]) == "classifier"
    assert denials.classify("WebFetch", {"url": "https://x"}, "dontAsk", ["WebFetch"]) == "deny-rule"


def test_denial_pattern_normalisation():
    cases = {"uv run pytest -q": "Bash: uv run", "curl -s https://x": "Bash: curl",
             "git push origin HEAD": "Bash: git push", "FOO=1 npm test": "Bash: npm test",
             "cd src && gh pr list": "Bash: gh pr", "ls -la": "Bash: ls", "/usr/bin/curl x": "Bash: curl",
             "python -m pytest -q": "Bash: python -m pytest", "python3 script.py": "Bash: python3",
             "git -C x status": "Bash: git", "echo 'unclosed": "Bash: echo", "": "Bash", "  ;  ": "Bash"}
    for cmd, want in cases.items():
        assert denials.pattern("Bash", bash(cmd), roles.DENY) == want, cmd
    assert denials.pattern("Bash", bash("ls | gh api x"), roles.DENY) == "Bash: gh api"  # the denied segment
    assert denials.pattern("Bash", {}, roles.DENY) == "Bash"
    assert denials.pattern("Bash", None, roles.DENY) == "Bash"
    assert denials.pattern("Edit", {"file_path": "/x"}) == "Edit"
    assert denials.pattern("mcp__x__y", {}) == "mcp__x__y"
    assert denials.pattern("", {}) == "unknown" and denials.pattern(None, {}) == "unknown"


def test_denial_custom_deny_rule(sandbox):
    f = sandbox.factory()
    f.config.data["permissions"]["deny"] = ["Bash(curl *)", "Bash(rm:*)"]
    rules = denials.rules(f.config)
    assert "Bash(gh *)" in rules and "Bash(curl *)" in rules
    assert denials.classify("Bash", bash("curl -s https://x"), "auto", rules) == "deny-rule"
    assert denials.classify("Bash", bash("X=1  rm   -rf y"), "dontAsk", rules) == "deny-rule"
    assert denials.classify("Bash", bash("curly"), "auto", rules) == "classifier"


def write_job(repo: Path, job_id: str, runs: list[dict]) -> Path:
    path = repo / "factory" / "jobs" / job_id / "job.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"id": job_id, "issue": 1, "stage": "approved", "round": 1, "pr": None,
                                "runs": runs, "error": None}, indent=2) + "\n")
    return path


def old_run(agent: str, ended: str, *commands: str) -> dict:
    return {"id": f"01-{agent}", "agent": agent, "status": "ok", "started": ended, "ended": ended,
            "denials": [{"tool": "Bash", "input": json.dumps(bash(c))} for c in commands]}


def test_denial_aggregate_old_format_job(sandbox):
    path = write_job(sandbox.repo, "001-old", [old_run("builder", "2026-01-01T00:00:00Z", "uv run pytest -q",
                                                       "git push origin HEAD")])
    before = path.read_bytes()
    f = sandbox.factory()  # mode "auto" in the config, and the run has no permission_mode
    with TestClient(create_app(f), base_url="http://localhost:8765") as client:
        data = client.get("/api/repos/repo/denials").json()
    assert data["mode"] == "auto"
    assert {(g["kind"], g["pattern"]) for g in data["patterns"]} == {
        ("classifier", "Bash: uv run"), ("deny-rule", "Bash: git push")}
    f.config.data["permissions"]["mode"] = "dontAsk"
    assert {(g["kind"], g["pattern"]) for g in f.denials()["patterns"]} == {
        ("allowlist", "Bash: uv run"), ("deny-rule", "Bash: git push")}
    # A truncated old input still yields its command.
    truncated = json.dumps(bash("npm install " + "x" * 400))[:300]
    jobs = [{"id": "j", "runs": [{"agent": "builder", "denials": [{"tool": "Bash", "input": truncated}]}]}]
    assert denials.aggregate(jobs, "auto", roles.DENY, [])[0]["pattern"] == "Bash: npm install"
    assert path.read_bytes() == before


def test_denial_aggregate_groups_sorts_and_suggests():
    jobs = [
        {"id": "001-a", "runs": [
            {**old_run("builder", "2026-01-01T00:00:00Z", "uv run pytest", "uv run ruff"), "permission_mode": "dontAsk"},
            {**old_run("reviewer-code", "2026-01-02T00:00:00Z", "git push origin x"), "permission_mode": "dontAsk"}]},
        {"id": "002-b", "runs": [
            {**old_run("builder", "2026-01-03T00:00:00Z", "uv run mypy"), "permission_mode": "dontAsk"},
            {**old_run("builder", "2026-01-03T00:00:00Z", "uv run last"), "permission_mode": "dontAsk"},
            {**old_run("approver", "2026-01-01T00:00:00Z", "curl x", "git push y"), "permission_mode": "auto"}]},
    ]
    groups = denials.aggregate(jobs, "auto", roles.DENY, [])
    assert [(g["pattern"], g["count"]) for g in groups] == [("Bash: uv run", 4), ("Bash: git push", 2),
                                                            ("Bash: curl", 1)]
    uv, push, curl = groups
    assert uv["kind"] == "allowlist" and uv["jobs"] == 2 and uv["roles"] == ["builder"]
    assert uv["example"] == json.dumps(bash("uv run last")) and uv["example_job"] == "002-b"
    assert uv["last"] == "2026-01-03T00:00:00Z"
    assert uv["suggestion"] == 'add "uv run *" to [permissions] builder_bash'
    assert push["kind"] == "deny-rule" and push["jobs"] == 2 and push["roles"] == ["approver", "reviewer-code"]
    assert push["suggestion"] is None
    assert curl["kind"] == "classifier" and curl["suggestion"] == 'add "Bash(curl *)" to [permissions] extra_tools'
    assert denials.suggestion({"kind": "classifier", "pattern": "Edit", "roles": ["builder"]}) is None
    assert denials.suggestion({"kind": "allowlist", "pattern": "Bash", "roles": ["builder"]}) is None
    assert denials.suggestion({"kind": "unknown", "pattern": "Bash: x", "roles": ["builder"]}) is None
    # Stored kind and pattern are used as they are.
    stored = [{"id": "j", "runs": [{"agent": "builder", "denials": [
        {"tool": "Bash", "input": "{}", "kind": "classifier", "pattern": "Bash: odd"}]}]}]
    assert [(g["kind"], g["pattern"]) for g in denials.aggregate(stored, "dontAsk", roles.DENY, [])] == [
        ("classifier", "Bash: odd")]


def test_denial_redaction(monkeypatch):
    token = "sk-ant-oat01-secret-ABCDEFGHIJ"
    assert denials.redact(f"a {token} b {token}", [token]) == "a [redacted] b [redacted]"
    assert denials.redact(f"curl -H 'x: {token[:12]}", [token]) == "curl -H 'x: [redacted]"
    assert denials.redact(f"tail {token[:7]}", [token]) == f"tail {token[:7]}"  # too short to be sure
    record = denials.record("Bash", bash("x" * 290 + " " + token), "auto", roles.DENY, [token])
    assert token[:8] not in record["input"] and len(record["input"]) <= 300
    jobs = [{"id": "j", "runs": [{"agent": "builder", "denials": [
        {"tool": "Bash", "input": json.dumps(bash(f"echo {token}"))},
        {"tool": "Bash", "input": json.dumps(bash("y" * 280 + " " + token))[:300]}]}]}]
    groups = denials.aggregate(jobs, "auto", roles.DENY, [token])
    assert groups and all(token[:8] not in g["example"] for g in groups)
    assert "[redacted]" in groups[0]["example"]
    # A denial that can't be classified is kept as unknown.
    monkeypatch.setattr(denials, "pattern", lambda *a: 1 / 0)
    assert denials.record("Bash", {"command": "x"}, "auto", roles.DENY, []) == {
        "tool": "Bash", "input": '{"command": "x"}', "kind": "unknown", "pattern": "Bash"}


# ---- usage across jobs ----

USAGE_NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)


def tok(inp: int, out: int, cost: float) -> dict:
    return {"input": inp, "output": out, "cache_read": 10, "cache_write": 5, "cost_usd": cost}


def urun(step: str, rnd: int, agent: str, model: str | None, usage: dict | None, at: datetime,
         minutes: int = 2, status: str = "ok") -> dict:
    stamp = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    return {"id": f"{step}-{agent}-{rnd}", "kind": "agent" if model else "script", "step": step, "round": rnd,
            "agent": agent, "model": model, "usage": usage or {}, "status": status, "started": stamp(at),
            "ended": None if status == "running" else stamp(at + timedelta(minutes=minutes))}


def usage_jobs(now: datetime) -> list[dict]:
    at = now - timedelta(days=1)
    return [
        {"id": "001-a", "issue": 1, "title": "First", "stage": "approved", "round": 2, "runs": [
            urun("intake", 0, "intake", "opus", {"opus": tok(100, 50, 0.5)}, at),
            urun("spec", 0, "spec", "opus", {"opus": tok(200, 80, 1.0)}, at),
            urun("build", 1, "builder", "sonnet", {"sonnet": tok(1000, 300, 2.0), "haiku": tok(50, 10, 0.01)}, at),
            urun("gate", 1, "gate", None, None, at, minutes=3),
            urun("review", 1, "reviewer-security", "sonnet", {"sonnet": tok(200, 30, 0.3)}, at),
            urun("review", 1, "reviewer-code", "opus", {"opus": tok(300, 40, 0.8)}, at),
            urun("build", 2, "builder", "sonnet", {"sonnet": tok(500, 100, 0.0)}, at, status="cancelled"),
            urun("gate", 2, "gate", None, None, at, minutes=4),
            urun("review", 2, "reviewer-code", "opus", {"opus": tok(100, 10, 0.2)}, at, status="running"),
            urun("merge-gate", 2, "gate", None, None, at, minutes=5),
        ]},
        {"id": "002-b", "issue": 2, "title": "Second", "stage": "done", "round": 1, "runs": [
            urun("intake", 0, "intake", "opus", {"opus": tok(400, 60, 0.4)}, now - timedelta(days=40)),
            urun("build", 1, "builder", "sonnet", {"sonnet": tok(300, 20, 0.25)}, at, minutes=7),
            {"id": "01-old", "agent": "builder"},  # an old record: no kind, step, round, model, usage or times
        ]},
    ]


def assert_usage_agrees(data: dict) -> None:
    total = data["total"]
    counts = ["runs", "input", "output", "cache_read", "cache_write", "tokens", "seconds"]
    for name in ("by_step", "by_round", "by_job", "by_model"):
        rows = data[name]
        for k in counts + (["unpriced"] if name != "by_model" else []):
            assert sum(r[k] for r in rows) == total[k], (name, k)
        assert sum(r["cost_usd"] for r in rows) == pytest.approx(total["cost_usd"], abs=1e-4), name
        assert sum(r["share"] for r in rows) == pytest.approx(1 if total["cost_usd"] else 0, abs=1e-3), name


def test_usage_breakdowns_agree():
    jobs = usage_jobs(USAGE_NOW)
    data = costs.usage(jobs, "all", now=USAGE_NOW)
    assert data["period"] == "all" and data["since"] is None
    assert_usage_agrees(data)
    total = data["total"]
    assert total["runs"] == 13
    for k in costs.FIELDS + ("cost_usd",):
        assert total[k] == pytest.approx(sum(costs.totals(j)[k] for j in jobs), abs=1e-4)
    assert total["unpriced"] == 1
    steps = {(r["step"], r["agent"]): r for r in data["by_step"]}
    assert [k for k in steps] == [("intake", None), ("spec", None), ("build", None), ("gate", None),
                                  ("review", "reviewer-code"), ("review", "reviewer-security"),
                                  ("merge-gate", None), ("unknown", None)]
    assert steps["build", None]["unpriced"] == 1
    assert steps["review", "reviewer-code"]["runs"] == 2
    assert steps["review", "reviewer-code"]["median_seconds"] == 120  # the running run has no duration yet
    for key in (("gate", None), ("merge-gate", None)):
        assert steps[key]["tokens"] == 0 and steps[key]["cost_usd"] == 0 and steps[key]["seconds"] > 0
    assert steps["gate", None]["seconds"] == 420 and steps["gate", None]["median_seconds"] == 210
    rounds = {r["round"]: r for r in data["by_round"]}
    assert list(rounds) == ["before", "1", "later"]
    assert rounds["before"]["runs"] == steps["intake", None]["runs"] + steps["spec", None]["runs"] + 1  # + the old run
    assert rounds["later"]["unpriced"] == 1 and rounds["1"]["unpriced"] == 0
    models = {r["model"]: r for r in data["by_model"]}
    assert list(models)[-1] is None and models[None]["runs"] == 4 and models[None]["tokens"] == 0
    assert models["haiku"]["runs"] == 0 and models["haiku"]["cost_usd"] == 0.01
    assert models["sonnet"]["unpriced"] == 1
    assert [r["cost_usd"] for r in data["by_model"][:-1]] == sorted((r["cost_usd"] for r in data["by_model"][:-1]),
                                                                    reverse=True)
    job_rows = data["by_job"]
    assert [r["id"] for r in job_rows] == ["001-a", "002-b"]
    assert job_rows[0]["cost_usd"] >= job_rows[1]["cost_usd"]
    assert job_rows[0]["unpriced"] == 1 and job_rows[0]["rounds"] == 2 and job_rows[0]["title"] == "First"
    # The running run counts toward runs and tokens, not time.
    without = [dict(j, runs=[r for r in j["runs"] if r.get("status") != "running"]) for j in jobs]
    other = costs.usage(without, "all", now=USAGE_NOW)["total"]
    assert other["runs"] == total["runs"] - 1 and other["seconds"] == total["seconds"]
    assert other["tokens"] < total["tokens"]
    assert costs.usage([], now=USAGE_NOW)["total"]["runs"] == 0


def test_usage_period_filter():
    jobs = usage_jobs(USAGE_NOW)
    every = costs.usage(jobs, "all", now=USAGE_NOW)
    for period, since in (("7d", "2026-05-25T00:00:00Z"), ("30d", "2026-05-02T00:00:00Z")):
        data = costs.usage(jobs, period, now=USAGE_NOW)
        assert data["period"] == period and data["since"] == since
        assert data["total"]["runs"] == every["total"]["runs"] - 2  # the 40-day-old run and the one with no times
        assert data["total"]["tokens"] == every["total"]["tokens"] - 475
        assert_usage_agrees(data)
    with pytest.raises(ValueError):
        costs.usage(jobs, "bogus")


def test_usage_endpoint(sandbox):
    for job in usage_jobs(datetime.now(timezone.utc)):
        # startup marks running runs interrupted, and reads every run's status
        write_job(sandbox.repo, job["id"], [{"status": "ok"} | r for r in job["runs"]])
    with TestClient(create_app(sandbox.factory()), base_url="http://localhost:8765") as client:
        every = client.get("/api/repos/repo/usage").json()
        recent = client.get("/api/repos/repo/usage?period=30d").json()
        bogus = client.get("/api/repos/repo/usage?period=bogus")
    assert every["period"] == "all" and every["total"]["runs"] == 13
    assert_usage_agrees(every)
    assert recent["since"] and recent["total"]["runs"] == 11
    assert_usage_agrees(recent)
    assert bogus.status_code == 400 and "7d" in bogus.json()["error"]


def test_startup_tolerates_run_without_status(sandbox):
    bare = {"id": "01-intake", "agent": "intake", "kind": "agent"}
    running = {"id": "02-spec-writer", "agent": "spec-writer", "kind": "agent", "status": "running"}
    write_job(sandbox.repo, "001-mixed", [dict(bare), running])
    path = write_job(sandbox.repo, "002-bare", [dict(bare)])
    before = path.read_bytes()
    f = sandbox.factory()  # runs startup()
    runs = f.store.get("001-mixed")["runs"]
    assert runs[0] == bare
    assert runs[1]["status"] == "interrupted" and runs[1]["ended"]
    assert path.read_bytes() == before


def test_demo_server_script_explains_itself():
    """scripts/demo_server.py is how an agent looks at the UI; it must at least start and say how to use it."""
    import sys
    script = Path(__file__).parent.parent / "scripts" / "demo_server.py"
    res = subprocess.run([sys.executable, str(script), "--help"], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0 and "--port" in res.stdout and "--empty" in res.stdout
    assert "--no-browser" in res.stdout


def test_intake_may_wait_or_assume_and_asks_only_as_a_last_resort(sandbox):
    from software_factory import notify
    from software_factory.store import WAITING
    # the stage a WAIT leads to
    assert "on-hold" in TRANSITIONS["intake"] and TRANSITIONS["on-hold"] == {"intake", "rejected"}
    assert "on-hold" in WAITING and "on-hold" not in RUNNING
    job = make_job(stage="intake")
    move(job, "on-hold")
    assert job["ended"] and notify.needs_you(job) is None  # it waits, but not for a person
    move(job, "intake")
    # the schema and what intake.md says
    schema = roles.schema_for("intake")
    assert schema["properties"]["decision"]["enum"] == ["ACCEPT", "WAIT", "NEEDS-INFO", "REJECT"]
    assert {"assumptions", "waits_for"} <= set(schema["required"])
    base = {"risk": "low", "surfaces": [], "rescoped": False, "summary": ["s"], "scope": "Do it.", "why": "w",
            "questions": []}
    waited = roles.intake_md({**base, "decision": "WAIT", "waits_for": [96, 97], "assumptions": []})
    assert waited.startswith("DECISION: WAIT\n") and "## Waits for\n- #96\n- #97\n" in waited and "## Scope" not in waited
    plain = roles.intake_md({**base, "decision": "ACCEPT"})  # an output from before these fields existed
    assert "## Assumptions" not in plain and "## Waits for" not in plain
    # the prompts carry the policy
    cfg = sandbox.factory().config
    intake = roles.prompt_text(cfg, "intake")
    assert "- **WAIT**" in intake and "## Settle open questions yourself" in intake
    assert "- **NEEDS-INFO** only as a last resort" in intake and "ask with NEEDS-INFO" not in intake
    assert "**Assumptions**" in roles.prompt_text(cfg, "spec-writer")
    assert "Don't escalate over one" in roles.prompt_text(cfg, "approver")


def test_app_js_shows_a_held_job_as_its_issue_in_the_queue():
    from importlib import resources
    js = resources.files("software_factory").joinpath("static/app.js").read_text()
    assert 'const onHold = (job) => job.stage === "on-hold";' in js
    assert 'if (onHold(job)) return "held";' in js  # not a card in Running or Waiting on you
    assert "filter((job) => !onHold(job)).map((job) => job.issue)" in js  # so its issue counts as queued
    card = js[js.index("function issueCard("):js.index("// ---- queue order ----")]
    assert "issue.held ?" in card and "Intake's decision" in card
    assert 'btn("Run now, without waiting", "resume", "primary")' in js


def test_fake_gh_state_survives_concurrent_changes(sandbox):
    """A test changing the fake gh's state while gh runs never shows gh an empty file, and no change or call is lost."""
    args = ["issue", "list", "--state", "all", "--json", "number"]
    stop, passes = threading.Event(), [0]

    def bump():
        while not stop.is_set():
            with sandbox.change_gh() as state:
                state["bumps"] = state.get("bumps", 0) + 1
            passes[0] += 1

    thread = threading.Thread(target=bump)
    thread.start()
    try:
        runs = [subprocess.run([str(FAKE_BIN / "gh"), *args], capture_output=True, text=True) for _ in range(40)]
    finally:
        stop.set()
        thread.join()
    for run in runs:
        assert run.returncode == 0, run.stderr
    assert sandbox.gh()["bumps"] == passes[0]
    assert sandbox.gh_calls() == [args] * 40


def test_board_shows_outside_prs_in_merging_and_waiting():
    from importlib import resources
    static = resources.files("software_factory").joinpath("static")
    js = static.joinpath("app.js").read_text()
    grouped = js[js.index("function grouped("):]
    grouped = grouped[:grouped.index("\n}\n")]
    assert "S.state.outside" in grouped and '"needs-you" ? "waiting" : "merging"' in grouped
    assert grouped.index("S.state.outside") < grouped.index("out.merging.sort(mergeOrder)")  # in line with the jobs
    assert 'item.kind === "outside" ? outsideCard(item) : jobCard(item)' in js
    card = js[js.index("function outsideCard("):]
    card = card[:card.index("\n}\n")]
    assert "innerHTML" not in card and "/outside-prs/${pr.pr}/${path}" in card
    assert '"Try again", "retry"' in card and '"Remove", "remove"' in card
    assert 'pr.status === "needs-you" ? button("Try again"' in card  # only a PR the queue gave back is tried again
    waiting = js[js.index("const waitingIn = "):]
    assert 'pr.status === "needs-you"' in waiting[:waiting.index(";\n")]
    css = static.joinpath("app.css").read_text()
    assert ".card.outside { cursor: default; }" in css
