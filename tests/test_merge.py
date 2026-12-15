"""End-to-end runs of the merge step: one job at a time, the PR's checks, the merger agent, and the base being
merged in at the start of a build round."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from conftest import settle, sh
from software_factory.store import Refused


async def test_auto_merge_merges_and_cleans_up(sandbox):
    sandbox.add_issue(10, "Auto merged")
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(10)
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    assert job["requests"] == []
    gh = sandbox.gh()
    pr = gh["prs"][str(job["pr"])]
    assert pr["state"] == "MERGED" and pr["merge_method"] == "--squash"
    assert gh["issues"]["10"]["state"] == "CLOSED"
    assert not Path(job["worktree"]).exists()
    # The merge step waited for the PR's checks on the commit it merged; nothing needed the merger.
    ci = (f.job_dir(job) / "round-1" / "ci-1.md").read_text()
    assert ci.startswith("CI: PASS") and "- pass: `CI / tests`" in ci
    assert job["ci"] == "PASS" and [r["step"] for r in job["runs"]][-1] == "ci"
    merge = [c for c in sandbox.gh_calls() if c[:2] == ["pr", "merge"]][-1]
    assert merge[3] == "--squash" and f"COMMIT: {merge[merge.index('--match-head-commit') + 1]}\n" in ci
    assert not any(c["role"] == "merger" for c in sandbox.calls())
    assert f.merge_queue == [] and f.merge_holder is None
    # The main checkout was brought up to the merged base.
    merged = sh(sandbox.origin, "git", "rev-parse", "main").strip()
    assert sh(sandbox.repo, "git", "rev-parse", "main").strip() == merged
    assert (sandbox.repo / "feature.txt").read_text() == sh(sandbox.origin, "git", "show", "main:feature.txt")


async def test_a_merge_leaves_the_checkout_alone_with_sync_checkout_off(sandbox):
    sandbox.add_issue(15, "Merged, checkout not synced")
    f = sandbox.factory(auto_merge=True, sync_checkout=False)
    before = sh(sandbox.repo, "git", "rev-parse", "main").strip()
    job = await f.run_issue(15)
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    assert sh(sandbox.repo, "git", "rev-parse", "main").strip() == before != sh(sandbox.origin, "git", "rev-parse", "main").strip()
    assert not (sandbox.repo / "feature.txt").exists()


async def test_ui_merge_merges_an_approved_job(sandbox):
    sandbox.add_issue(14, "Merged from the UI")
    f = sandbox.factory()
    job = await f.run_issue(14)
    await settle(f)
    assert job["stage"] == "approved", job.get("error")

    await f.merge(job["id"])
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    gh = sandbox.gh()
    pr = gh["prs"][str(job["pr"])]
    assert pr["state"] == "MERGED" and pr["merge_method"] == "--squash"
    assert (f.job_dir(job) / "round-1" / "ci-1.md").read_text().startswith("CI: PASS")
    assert "factory:approved" not in gh["issues"]["14"]["labels"]
    assert not Path(job["worktree"]).exists()
    assert any("requested by @operator" in a["text"] for a in job["activity"])


async def test_merge_is_refused_unless_approved_and_idle(sandbox):
    from software_factory.store import Refused

    sandbox.add_issue(15, "Escalated, not approved")
    sandbox.scenario(approver=[{"decision": "ESCALATE", "for_human": "?"}])
    f = sandbox.factory()
    job = await f.run_issue(15)
    await settle(f)
    assert job["stage"] == "needs-human"
    with pytest.raises(Refused, match="not approved"):
        await f.merge(job["id"])
    assert sandbox.gh()["prs"][str(job["pr"])]["state"] == "OPEN"
    assert job["stage"] == "needs-human"

    sandbox.add_issue(16, "Still building")
    sandbox.scenario(builder=[{"_sleep": 30}, {"_action": "commit"}])
    busy = await f.run_issue(16)
    for _ in range(200):
        if any(r["agent"] == "builder" and r["status"] == "running" for r in busy["runs"]):
            break
        await asyncio.sleep(0.05)
    with pytest.raises(Refused, match="running"):
        await f.merge(busy["id"])
    await f.cancel(busy["id"])
    assert busy["stage"] == "cancelled"
    assert sandbox.gh()["prs"][str(job["pr"])]["state"] == "OPEN"


def merges(sandbox) -> list[str]:
    """The PR numbers `gh pr merge` was called for, in order."""
    return [c[2] for c in sandbox.gh_calls() if c[:2] == ["pr", "merge"]]


async def test_failing_checks_go_to_the_merger_then_merge(sandbox):
    sandbox.add_issue(17, "Approved, but the checks fail")
    sandbox.scenario(builder=[{"_action": "bad"}])
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(17)
    await settle(f)

    assert job["stage"] == "merged", job.get("error")
    rd = f.job_dir(job) / "round-1"
    first = (rd / "ci-1.md").read_text()
    assert first.startswith("CI: FAIL") and "- fail: `CI / tests` https://github.com/acme/demo/actions/runs/" in first
    assert "FAILED: feature.txt says bad" in (rd / "ci-1-failed.log").read_text()
    assert (rd / "ci-2.md").read_text().startswith("CI: PASS") and job["ci"] == "PASS"
    assert [c[2] for c in sandbox.gh_calls() if c[:2] == ["run", "view"]] == [str(9000 + job["pr"])]

    # One merger turn, in the job's worktree with the builder's tools; nothing went back to review.
    calls = sandbox.calls()
    assert [c["role"] for c in calls] == ["intake", "spec-writer", "builder", "reviewer-code", "approver", "merger"]
    merger = calls[-1]
    assert merger["cwd"] == job["worktree"] and merger["model"] == "haiku" and not merger["resume"]
    assert merger["session"] == job["merger_session"] != job["builder_session"]
    assert f"Edit(//{job['worktree'].lstrip('/')}/**)" in merger["allowed"] and "Bash(git merge *)" in merger["allowed"]
    assert {"Bash(git push *)", "Bash(gh *)"} <= set(merger["disallowed"])
    assert "these checks failed on GitHub: CI / tests" in merger["prompt"]
    assert "round-1/ci-1.md and round-1/ci-1-failed.log" in merger["prompt"]
    assert "Protected paths, never modify or delete" in merger["prompt"]
    assert job["round"] == 1 and [r["step"] for r in job["runs"]][-3:] == ["ci", "merge", "ci"]
    fix = (rd / "merge-fix-1.md").read_text()
    assert fix.startswith("STATUS: READY") and "checks failed" in fix and "Fixed it." in fix
    comments = [c["body"] for c in sandbox.gh()["prs"][str(job["pr"])]["comments"]]
    assert any("### Factory: merge fix 1" in c and "Fixed it." in c for c in comments)
    assert sh(sandbox.origin, "git", "show", "main:feature.txt").startswith("ok ")


async def test_checks_the_merger_cannot_fix_need_a_human(sandbox):
    sandbox.add_issue(18, "Checks that never pass")
    sandbox.set_ci("fail")
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(18)
    await settle(f)

    assert job["stage"] == "needs-human", job.get("error")
    mergers = [c for c in sandbox.calls() if c["role"] == "merger"]
    assert [m["resume"] for m in mergers] == [False, True] and mergers[0]["session"] == mergers[1]["session"]
    assert "Merge fix 2" in mergers[1]["prompt"] and "round-1/ci-2.md" in mergers[1]["prompt"]
    assert sorted(p.name for p in (f.job_dir(job) / "round-1").glob("ci-*.md")) == ["ci-1.md", "ci-2.md", "ci-3.md"]
    decision = (f.job_dir(job) / "decision.md").read_text()
    assert "checks failed" in decision and "CI / tests" in decision and "round-1/ci-3.md" in decision
    assert "had 2 attempts" in decision
    gh = sandbox.gh()
    assert gh["prs"][str(job["pr"])]["state"] == "OPEN" and merges(sandbox) == []
    assert "factory:needs-human" in gh["issues"]["18"]["labels"] and job["ci"] == "FAIL"


async def test_merger_off_sends_a_failing_check_to_a_human(sandbox):
    sandbox.add_issue(19, "A failing status and no merger")
    sandbox.set_ci("status")
    f = sandbox.factory(auto_merge=True, merge={"fix_attempts": 0})
    job = await f.run_issue(19)
    await settle(f)

    assert job["stage"] == "needs-human", job.get("error")
    assert not any(c["role"] == "merger" for c in sandbox.calls())
    assert "merger agent is off" in (f.job_dir(job) / "decision.md").read_text()
    # A commit status has no Actions run behind it: the log says where to look instead.
    log = (f.job_dir(job) / "round-1" / "ci-1-failed.log").read_text()
    assert "external/deploy-preview (https://ci.example.com/build/7)" in log and "isn't a GitHub Actions run" in log
    assert not any(c[:2] == ["run", "view"] for c in sandbox.gh_calls())


async def test_blocked_merger_needs_a_human(sandbox):
    sandbox.add_issue(20, "The merger can't decide")
    sandbox.scenario(builder=[{"_action": "bad"}],
                     merger=[{"status": "BLOCKED", "blocked": "the base fails the same way", "_action": "none"}])
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(20)
    await settle(f)

    assert job["stage"] == "needs-human", job.get("error")
    decision = (f.job_dir(job) / "decision.md").read_text()
    assert "The merger is blocked" in decision and "the base fails the same way" in decision
    assert "checks failed" in decision
    assert (f.job_dir(job) / "round-1" / "merge-fix-1.md").read_text().startswith("STATUS: BLOCKED")
    assert len([c for c in sandbox.calls() if c["role"] == "merger"]) == 1 and merges(sandbox) == []


async def test_merger_leaving_a_dirty_tree_gets_one_more_turn(sandbox):
    sandbox.add_issue(21, "The merger forgets to commit")
    sandbox.scenario(builder=[{"_action": "bad"}], merger=[{"_action": "dirty"}, {"_action": "commit"}])
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(21)
    await settle(f)

    assert job["stage"] == "merged", job.get("error")
    mergers = [c for c in sandbox.calls() if c["role"] == "merger"]
    assert len(mergers) == 2 and "uncommitted changes: feature.txt" in mergers[1]["prompt"]
    assert any("merger left problems" in a["text"] for a in job["activity"])

    # A merger that never leaves the branch pushable goes to a human, with nothing pushed in between.
    sandbox.add_issue(22, "The merger never commits")
    sandbox.scenario(builder=[{"_action": "bad"}], merger=[{"_action": "dirty"}])
    stuck = await f.run_issue(22)
    await settle(f)
    assert stuck["stage"] == "needs-human", stuck.get("error")
    assert "The merger's work can't be pushed: uncommitted changes" in (f.job_dir(stuck) / "decision.md").read_text()
    assert len(list((f.job_dir(stuck) / "round-1").glob("ci-*.md"))) == 1


async def test_pr_without_checks_needs_a_human_in_requests_unless_checks_are_not_required(sandbox):
    sandbox.add_issue(23, "A repo with no workflow")
    sandbox.set_ci("none")
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(23)
    await settle(f)
    assert job["stage"] == "needs-human", job.get("error")
    assert job["ci"] == "NONE" and (f.job_dir(job) / "round-1" / "ci-1.md").read_text().startswith("CI: NONE")
    decision = (f.job_dir(job) / "decision.md").read_text()
    assert "has no checks" in decision and "[ci] required = false" in decision
    assert merges(sandbox) == [] and not any(c["role"] == "merger" for c in sandbox.calls())
    assert [(r["step"], r["stage"], r["cause"]) for r in job["requests"]] == [("merging", "needs-human", "no-checks")]

    sandbox.add_issue(24, "Merged without looking")
    looks = len([c for c in sandbox.gh_calls() if "headRefOid,statusCheckRollup" in c])
    f = sandbox.factory(auto_merge=True, ci={"required": False})
    free = await f.run_issue(24)
    await settle(f)
    assert free["stage"] == "merged", free.get("error")
    assert free["ci"] is None and not any(r["step"] == "ci" for r in free["runs"])
    assert free["requests"] == []
    assert len([c for c in sandbox.gh_calls() if "headRefOid,statusCheckRollup" in c]) == looks


async def test_checks_are_waited_for_until_they_finish_or_time_out(sandbox):
    sandbox.add_issue(25, "Slow checks")
    sandbox.set_ci(ci_stale=2, ci_pending=3)  # GitHub shows the old head, then the tests still running
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(25)
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    run = next(r for r in job["runs"] if r["step"] == "ci")
    assert run["kind"] == "script" and run["verdict"] == "PASS" and run["status"] == "ok"
    lines = [json.loads(line) for line in (f.job_dir(job) / run["log"]).read_text().splitlines()]
    shown = [e["text"].split() for e in lines if e["type"] == "stdout"]
    assert shown == [["pass", "CI", "/", "lint"], ["pending", "CI", "/", "tests"], ["pass", "CI", "/", "tests"]]

    sandbox.add_issue(26, "Checks that never finish")
    sandbox.set_ci(ci_stale=0, ci_pending=10 ** 6)
    f = sandbox.factory(auto_merge=True, ci={"poll": 0.02, "timeout": 0.2, "none_after": 0.1})
    stuck = await f.run_issue(26)
    await settle(f)
    assert stuck["stage"] == "needs-human", stuck.get("error")
    assert stuck["ci"] == "TIMEOUT" and "hadn't finished" in (f.job_dir(stuck) / "decision.md").read_text()
    ci = (f.job_dir(stuck) / "round-1" / "ci-1.md").read_text()
    assert ci.startswith("CI: TIMEOUT") and "1 unfinished" in ci and "- pending: `CI / tests`" in ci
    assert merges(sandbox) == [str(job["pr"])]


CI_FAST = {"poll": 0.02, "none_after": 0.2, "timeout": 10, "settle": 0, "reruns": 0}


async def test_another_apps_early_pass_is_not_taken_for_the_workflows_checks(sandbox):
    """A docs preview's check reports, and passes, before the CI jobs exist. That mustn't merge a failing PR."""
    sandbox.add_issue(29, "Checks that show up late")
    sandbox.scenario(builder=[{"_action": "bad"}])
    sandbox.set_ci(ci_late=4, ci_pending=2)
    f = sandbox.factory(auto_merge=True, ci={**CI_FAST, "wait_for": ["CI / lint", "CI / tests"]})
    job = await f.run_issue(29)
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    # The named checks were waited for, failed, and the merger fixed the branch before anything merged.
    first = (f.job_dir(job) / "round-1" / "ci-1.md").read_text()
    assert first.startswith("CI: FAIL") and "- skip: `Mintlify Deployment`" in first
    assert [c["role"] for c in sandbox.calls()].count("merger") == 1
    assert sh(sandbox.origin, "git", "show", "main:feature.txt").startswith("ok ")

    # A named check that never reports is a timeout that says which, not a merge.
    sandbox.add_issue(31, "A name no workflow has")
    sandbox.scenario()
    sandbox.set_ci(ci_late=0, ci_pending=0)
    f = sandbox.factory(auto_merge=True, ci={**CI_FAST, "timeout": 0.3, "wait_for": ["CI / tests", "CI / gone"]})
    stuck = await f.run_issue(31)
    await settle(f)
    assert stuck["stage"] == "needs-human", stuck.get("error")
    assert "These never reported: CI / gone" in (f.job_dir(stuck) / "decision.md").read_text()
    ci = (f.job_dir(stuck) / "round-1" / "ci-1.md").read_text()
    assert ci.startswith("CI: TIMEOUT") and "## Never reported\n- `CI / gone`" in ci


async def test_without_named_checks_a_pass_on_a_new_commit_waits_for_the_settle_time(sandbox):
    sandbox.add_issue(30, "No names, a settle time")
    sandbox.scenario(builder=[{"_action": "bad"}])
    f = sandbox.factory(ci={**CI_FAST, "settle": 1})
    job = await f.run_issue(30)
    await settle(f)
    assert job["stage"] == "approved", job.get("error")
    sandbox.advance_base("other.txt", "landed meanwhile, so the merge step has a new commit to push\n")
    sandbox.set_ci(ci_late=4)
    await f.merge(job["id"])
    await settle(f)
    # The docs preview's early pass didn't count: the failing tests were seen and fixed first.
    assert job["stage"] == "merged", job.get("error")
    assert (f.job_dir(job) / "round-1" / "ci-1.md").read_text().startswith("CI: FAIL")
    assert [c["role"] for c in sandbox.calls()].count("merger") == 1
    assert sh(sandbox.origin, "git", "show", "main:feature.txt").startswith("ok ")


async def test_base_moving_while_the_checks_run_is_synced_and_checked_again(sandbox):
    sandbox.add_issue(27, "Base moves during the checks")
    sandbox.set_ci(ci_base_moves=1)
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(27)
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    assert len([r for r in job["runs"] if r["step"] == "ci"]) == 2
    assert any("main moved while the checks ran" in a["text"] for a in job["activity"])
    assert not any(c["role"] == "merger" for c in sandbox.calls())
    # What merged is the commit the second look checked, and it has the moved base in it.
    files = sh(sandbox.origin, "git", "ls-tree", "--name-only", "main").split()
    assert {"base-1.txt", "feature.txt"} <= set(files)
    sha = sh(sandbox.origin, "git", "rev-parse", "main").strip()
    assert f"COMMIT: {sha}\n" in (f.job_dir(job) / "round-1" / "ci-2.md").read_text()

    sandbox.add_issue(28, "Base never stops moving")
    sandbox.set_ci(ci_base_moves=99)
    stuck = await f.run_issue(28)
    await settle(f)
    assert stuck["stage"] == "needs-human", stuck.get("error")
    assert len([r for r in stuck["runs"] if r["step"] == "ci"]) == 3
    assert "kept moving" in (f.job_dir(stuck) / "decision.md").read_text()
    pr = sandbox.gh()["prs"][str(stuck["pr"])]
    assert pr["state"] == "OPEN" and "kept moving" in pr["comments"][-1]["body"]
    assert merges(sandbox) == [str(job["pr"])]


def reruns(sandbox) -> list[list[str]]:
    return [c for c in sandbox.gh_calls() if c[:2] == ["run", "rerun"]]


async def test_a_check_that_fails_once_is_rerun_and_merges(sandbox):
    sandbox.add_issue(32, "A flaky test")
    sandbox.set_ci("flaky")
    f = sandbox.factory(auto_merge=True, ci={**CI_FAST, "reruns": 1})
    job = await f.run_issue(32)
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    assert not any(c["role"] == "merger" for c in sandbox.calls())
    rd = f.job_dir(job) / "round-1"
    first = (rd / "ci-1.md").read_text()
    assert first.startswith("CI: FAIL") and "## Re-run" in first
    assert f"re-run (1 of 1): Actions run {9000 + job['pr']}" in first
    assert (rd / "ci-2.md").read_text().startswith("CI: PASS") and not (rd / "ci-3.md").exists()
    assert reruns(sandbox) == [["run", "rerun", str(9000 + job["pr"]), "--failed"]]
    assert any("re-running the failed jobs (1 of 1)" in a["text"] for a in job["activity"])
    # The note is in the failed wait's own run log; each wait is one ci run.
    runs = [r for r in job["runs"] if r["step"] == "ci"]
    assert len(runs) == 2
    log = (f.job_dir(job) / runs[0]["log"]).read_text()
    assert "re-running the failed jobs (1 of 1)" in log


async def test_a_check_that_keeps_failing_is_rerun_once_then_goes_to_the_merger(sandbox):
    sandbox.add_issue(33, "A real failure")
    sandbox.set_ci("fail")
    f = sandbox.factory(auto_merge=True, ci={**CI_FAST, "reruns": 1})
    job = await f.run_issue(33)
    await settle(f)
    assert job["stage"] == "needs-human", job.get("error")
    rd = f.job_dir(job) / "round-1"
    assert (rd / "ci-2.md").read_text().startswith("CI: FAIL")
    mergers = [c for c in sandbox.calls() if c["role"] == "merger"]
    assert len(mergers) == 2 and "round-1/ci-2.md and round-1/ci-2-failed.log" in mergers[0]["prompt"]
    # Each head the merge step checked was re-run once: three heads (the build's and two merger fixes).
    heads = [line for p in sorted(rd.glob("ci-*.md")) for line in p.read_text().splitlines()
             if line.startswith("COMMIT: ")]
    assert len(heads) == 6 and len(set(heads)) == 3 and len(reruns(sandbox)) == 3
    assert "had 2 attempts" in (f.job_dir(job) / "decision.md").read_text()


async def test_no_rerun_when_reruns_is_zero(sandbox):
    sandbox.add_issue(34, "Re-runs off")
    sandbox.set_ci("fail")
    f = sandbox.factory(auto_merge=True, ci=CI_FAST, merge={"fix_attempts": 0})
    job = await f.run_issue(34)
    await settle(f)
    assert job["stage"] == "needs-human", job.get("error")
    assert reruns(sandbox) == []
    assert "## Re-run" not in (f.job_dir(job) / "round-1" / "ci-1.md").read_text()
    assert not (f.job_dir(job) / "round-1" / "ci-2.md").exists()


async def test_a_failed_commit_status_is_not_rerun(sandbox):
    sandbox.add_issue(35, "A failing status")
    sandbox.set_ci("status")
    f = sandbox.factory(auto_merge=True, ci={**CI_FAST, "reruns": 1}, merge={"fix_attempts": 0})
    job = await f.run_issue(35)
    await settle(f)
    assert job["stage"] == "needs-human", job.get("error")
    assert reruns(sandbox) == []
    assert any("not re-run: external/deploy-preview isn't a GitHub Actions job" in a["text"]
               for a in job["activity"])
    assert not (f.job_dir(job) / "round-1" / "ci-2.md").exists()


async def test_the_stale_failure_after_a_rerun_is_not_its_result(sandbox):
    sandbox.add_issue(36, "GitHub is slow to show the re-run")
    sandbox.set_ci("flaky", ci_rerun_stale=3)
    f = sandbox.factory(auto_merge=True, ci={**CI_FAST, "reruns": 1})
    job = await f.run_issue(36)
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    assert not any(c["role"] == "merger" for c in sandbox.calls())
    url = f"https://github.com/acme/demo/actions/runs/{9000 + job['pr']}/job/"
    second = (f.job_dir(job) / "round-1" / "ci-2.md").read_text()
    assert second.startswith("CI: PASS") and f"- pass: `CI / tests` {url}102" in second
    assert f"{url}2\n" not in second


async def test_a_rerun_that_never_shows_keeps_the_failure(sandbox):
    sandbox.add_issue(37, "The re-run never shows")
    sandbox.set_ci("flaky", ci_rerun_stale=10 ** 6)
    f = sandbox.factory(auto_merge=True, ci={**CI_FAST, "reruns": 1, "timeout": 0.3})
    job = await f.run_issue(37)
    await settle(f)
    assert job["stage"] != "needs-human" or "hadn't finished" not in (f.job_dir(job) / "decision.md").read_text()
    second = (f.job_dir(job) / "round-1" / "ci-2.md").read_text()
    assert second.startswith("CI: FAIL") and "- fail: `CI / tests`" in second
    assert "The re-run's results didn't appear within `[ci] timeout`; the earlier failure stands." in second
    mergers = [c for c in sandbox.calls() if c["role"] == "merger"]
    assert mergers and "round-1/ci-2.md" in mergers[0]["prompt"]


async def test_a_rerun_that_cannot_be_requested_goes_to_the_merger(sandbox):
    sandbox.add_issue(38, "The re-run request fails")
    sandbox.set_ci("flaky", ci_rerun_error=True)
    f = sandbox.factory(auto_merge=True, ci={**CI_FAST, "reruns": 1})
    job = await f.run_issue(38)
    await settle(f)
    mergers = [c for c in sandbox.calls() if c["role"] == "merger"]
    assert mergers and "round-1/ci-1.md and round-1/ci-1-failed.log" in mergers[0]["prompt"]
    assert not job.get("error")
    # No wait again on the same commit: every wait goes to the merger (each merger commit fails once too).
    steps = [r["step"] for r in job["runs"] if r["step"] in ("ci", "merge")]
    assert steps[:2] == ["ci", "merge"] and "ci, ci" not in ", ".join(steps)
    assert any("couldn't re-run the failed jobs" in a["text"] and "HTTP 403" in a["text"] for a in job["activity"])
    assert "## Re-run" in (f.job_dir(job) / "round-1" / "ci-1.md").read_text()


async def approved_then_base_moves(sandbox, f, number: int) -> dict:
    """Run issue `number` to approved, then commit a conflicting feature.txt on main."""
    job = await f.run_issue(number)
    await settle(f)
    assert job["stage"] == "approved", job.get("error")
    sandbox.advance_base("feature.txt", "ok from the base\n")
    return job


async def test_conflict_is_resolved_by_the_merger_then_merged(sandbox):
    sandbox.add_issue(40, "Conflicts with main")
    f = sandbox.factory()
    job = await approved_then_base_moves(sandbox, f, 40)
    base_commit = sh(sandbox.repo, "git", "rev-parse", "HEAD").strip()

    await f.merge(job["id"])
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    assert job["round"] == 1  # no new round: the builder and the reviewers aren't asked again
    assert any("merge conflicts with main in feature.txt" in a["text"] for a in job["activity"])
    assert any("the merger resolved the conflict" in a["text"] for a in job["activity"])
    roles = [c["role"] for c in sandbox.calls()]
    assert roles.count("builder") == 1 and roles.count("reviewer-code") == 1 and roles.count("merger") == 1
    merger = sandbox.calls()[-1]
    assert all(s in merger["prompt"] for s in ("conflicts with origin/main", "- feature.txt", "git merge origin/main"))
    # The conflict was found before anything was pushed, so the only checks waited for are the resolved commit's.
    assert len([r for r in job["runs"] if r["step"] == "ci"]) == 1
    fix = (f.job_dir(job) / "round-1" / "merge-fix-1.md").read_text()
    assert "The branch conflicts with main" in fix and "CONFLICT" in fix
    sh(sandbox.origin, "git", "merge-base", "--is-ancestor", base_commit, "main")
    assert sh(sandbox.origin, "git", "show", "main:feature.txt") == "ok resolved round 1\n"


async def test_merger_that_skips_the_merge_is_told(sandbox):
    sandbox.add_issue(41, "The merger commits without merging")
    sandbox.scenario(merger=[{"_action": "commit"}, {"_action": "resolve"}])
    f = sandbox.factory()
    job = await approved_then_base_moves(sandbox, f, 41)
    await f.merge(job["id"])
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    mergers = [c for c in sandbox.calls() if c["role"] == "merger"]
    assert len(mergers) == 2 and "origin/main isn't merged into the branch yet" in mergers[1]["prompt"]


async def test_merger_blocked_by_a_conflict_hands_the_human_the_conflict(sandbox):
    sandbox.add_issue(42, "Can't keep both")
    sandbox.scenario(merger=[{"status": "BLOCKED", "blocked": "can't keep both", "_action": "none"}])
    f = sandbox.factory()
    stuck = await approved_then_base_moves(sandbox, f, 42)
    await f.merge(stuck["id"])
    await settle(f)
    assert stuck["stage"] == "needs-human", stuck.get("error")
    decision = (f.job_dir(stuck) / "decision.md").read_text()
    assert "can't keep both" in decision and "- feature.txt" in decision
    assert "CONFLICT" in decision and "```" in decision
    labels = sandbox.gh()["issues"]["42"]["labels"]
    assert "factory:needs-human" in labels and "factory:approved" not in labels


def latest_request(job) -> tuple[str, str]:
    return job["requests"][-1]["step"], job["requests"][-1]["cause"]


async def escalated(sandbox, f, number: int, title: str, **scenario) -> dict:
    """Run issue `number` until the approve step sends it to a person."""
    sandbox.add_issue(number, title)
    sandbox.scenario(**scenario)
    job = await f.run_issue(number)
    await settle(f)
    assert job["stage"] == "needs-human", job.get("error")
    assert latest_request(job)[0] == "approve"
    return job


async def test_approve_refused_after_merge_step_escalation(sandbox):
    sandbox.set_ci("fail")
    f = sandbox.factory(auto_merge=True)
    sandbox.add_issue(80, "Checks that never pass")
    unfixed = await f.run_issue(80)
    await settle(f)
    sandbox.add_issue(81, "The merger can't decide")
    sandbox.scenario(merger=[{"status": "BLOCKED", "blocked": "no idea", "_action": "none"}])
    blocked = await f.run_issue(81)
    await settle(f)
    for job, cause in ((unfixed, "merge-unfixed"), (blocked, "merger-blocked")):
        assert latest_request(job) == ("merging", cause)
        labels = list(sandbox.gh()["issues"][str(job["issue"])]["labels"])
        with pytest.raises(Refused, match=f"for {cause}, not from the approve step"):
            await f.approve(job["id"])
        assert job["stage"] == "needs-human" and job.get("approval") is None
        assert sandbox.gh()["issues"][str(job["issue"])]["labels"] == labels


async def test_approved_merger_touching_escalate_paths_goes_back_to_human(sandbox):
    f = sandbox.factory()
    job = await escalated(sandbox, f, 82, "Asked, then conflicts",
                          approver=[{"decision": "ESCALATE", "for_human": "OK?"}],
                          merger=[{"_action": "resolve", "_files": {"uv.lock": "merger's lock\n"}}])
    sandbox.advance_base("feature.txt", "ok from the base\n")
    await f.approve(job["id"])
    await settle(f)

    assert job["stage"] == "needs-human", job.get("error")
    assert latest_request(job) == ("merging", "escalate-paths")
    assert job["approval"] is None and merges(sandbox) == []
    gh = sandbox.gh()
    assert gh["prs"][str(job["pr"])]["state"] == "OPEN"
    labels = gh["issues"]["82"]["labels"]
    assert "factory:needs-human" in labels and "factory:approved" not in labels
    decision = (f.job_dir(job) / "decision.md").read_text()
    assert "The merger changed files in `escalate_paths` while merging" in decision
    assert "- `uv.lock` (matches `uv.lock`)" in decision and "feature.txt" in decision
    assert "Approve & merge" not in gh["prs"][str(job["pr"])]["comments"][-1]["body"]
    # The merger's commits are on the PR, for the person to look at.
    wt = Path(job["worktree"])
    assert sh(wt, "git", "rev-parse", "HEAD") == sh(sandbox.origin, "git", "rev-parse", job["branch"])
    with pytest.raises(Refused, match="for escalate-paths, not from the approve step"):
        await f.approve(job["id"])


async def test_approved_merger_fix_elsewhere_merges(sandbox):
    f = sandbox.factory()
    job = await escalated(sandbox, f, 83, "Lockfile, then conflicts", builder=[{"_files": {"uv.lock": "lock\n"}}])
    assert latest_request(job) == ("approve", "escalate-paths")
    sandbox.advance_base("feature.txt", "ok from the base\n")
    await f.approve(job["id"])
    await settle(f)
    # The merger resolved feature.txt only; the branch's own uv.lock was approved and isn't the merger's.
    assert job["stage"] == "merged", job.get("error")
    assert [c["role"] for c in sandbox.calls()].count("merger") == 1
    assert sh(sandbox.origin, "git", "show", "main:uv.lock") == "lock\n"


async def test_approved_clean_sync_of_escalate_file_merges(sandbox):
    f = sandbox.factory()
    job = await escalated(sandbox, f, 84, "Asked, checks fail", builder=[{"_action": "bad"}],
                          approver=[{"decision": "ESCALATE", "for_human": "OK?"}])
    sandbox.advance_base("uv.lock", "base lock\n")
    await f.approve(job["id"])
    await settle(f)
    # The base's uv.lock came in with a clean sync; the merger only fixed the failing check.
    assert job["stage"] == "merged", job.get("error")
    assert [c["role"] for c in sandbox.calls()].count("merger") == 1
    assert sh(sandbox.origin, "git", "show", "main:uv.lock") == "base lock\n"


async def test_approved_branch_rewritten_goes_back_to_human(sandbox):
    f = sandbox.factory()
    job = await escalated(sandbox, f, 85, "Asked, then rewritten", approver=[{"decision": "ESCALATE", "for_human": "OK?"}])
    await f.approve(job["id"])
    approved = job["approval"]["head"]
    # Someone rewrites the approved commit before the merge step runs; the factory's own push is then a no-op.
    wt = Path(job["worktree"])
    sh(wt, "git", "commit", "--amend", "--allow-empty", "-m", "rewritten")
    sh(wt, "git", "push", "-f", "origin", f"HEAD:refs/heads/{job['branch']}")
    head = sh(wt, "git", "rev-parse", "HEAD").strip()
    await settle(f)

    assert job["stage"] == "needs-human", job.get("error")
    assert latest_request(job) == ("merging", "approved-commit-gone")
    assert job["approval"] is None and merges(sandbox) == []
    gh = sandbox.gh()
    assert gh["prs"][str(job["pr"])]["state"] == "OPEN"
    labels = gh["issues"]["85"]["labels"]
    assert "factory:needs-human" in labels and "factory:approved" not in labels
    decision = (f.job_dir(job) / "decision.md").read_text()
    assert "no longer contains the commit @operator approved" in decision
    assert f"({approved[:7]})" in decision and f"head is now {head[:7]}" in decision
    assert "Approve & merge" not in gh["prs"][str(job["pr"])]["comments"][-1]["body"]
    with pytest.raises(Refused, match="for approved-commit-gone, not from the approve step"):
        await f.approve(job["id"])


async def test_approved_base_merge_still_merges(sandbox):
    f = sandbox.factory()
    job = await escalated(sandbox, f, 86, "Asked, then the base moves",
                          approver=[{"decision": "ESCALATE", "for_human": "OK?"}])
    await f.approve(job["id"])
    approved = job["approval"]["head"]
    sandbox.advance_base("other.txt", "landed after the approval\n")
    await settle(f)

    assert job["stage"] == "merged", job.get("error")
    merge = [c for c in sandbox.gh_calls() if c[:2] == ["pr", "merge"]][-1]
    head = merge[merge.index("--match-head-commit") + 1]
    assert head != approved
    sh(sandbox.origin, "git", "merge-base", "--is-ancestor", approved, head)
    assert sh(sandbox.origin, "git", "show", "main:other.txt") == "landed after the approval\n"


async def test_jobs_merge_one_at_a_time_in_order_of_arrival(sandbox):
    sandbox.add_issue(44, "First to merge")
    sandbox.add_issue(45, "Second to merge")
    f = sandbox.factory()
    first, second = await f.run_issue(44), await f.run_issue(45)
    await settle(f)
    assert first["stage"] == second["stage"] == "approved", (first.get("error"), second.get("error"))

    sandbox.set_ci(ci_pending=5)
    events, unsubscribe = f.bus.subscribe(lambda e: e["type"] == "job" and e["job"]["id"] == second["id"])
    await f.merge(first["id"])
    await f.merge(second["id"])
    for _ in range(400):
        if f.merge_holder == first["id"] and second["id"] in f.merge_queue and f.merge_phase == "checks":
            break
        await asyncio.sleep(0.01)
    # The one waiting for its turn holds no slot, so the queue can start other work meanwhile.
    assert f.merge_queue == [first["id"], second["id"]] and f.merge_holder == first["id"]
    assert f.slots_used() == 1
    assert f.public(first)["merge_position"] == 0 and f.public(second)["merge_position"] == 1
    assert f.snapshot()["merge_queue"] == [first["id"], second["id"]]
    # The page says what the merging job is doing; the one behind it waits for its turn, not for another issue.
    assert f.public(first)["merge_phase"] == "checks"
    assert f.public(second)["merge_phase"] is None and f.public(second)["merge_waits_for"] is None
    await settle(f)
    unsubscribe()
    phases = []
    while not events.empty():
        phase = events.get_nowait()["job"]["merge_phase"]
        if phase and (not phases or phases[-1] != phase):
            phases.append(phase)
    # Its turn began with a conflict: the merger fixed it, then the checks ran.
    assert phases[:3] == ["sync", "fix-conflict", "sync"] and "checks" in phases[3:], phases
    for job in (first, second):
        assert f.public(job)["merge_phase"] is None and f.public(job)["merge_waits_for"] is None
    assert "merge_phase" not in json.loads((f.job_dir(first) / "job.json").read_text())

    assert first["stage"] == second["stage"] == "merged", (first.get("error"), second.get("error"))
    assert merges(sandbox) == [str(first["pr"]), str(second["pr"])]
    assert any("waiting for its turn to merge" in a["text"] for a in second["activity"])
    assert not any("waiting for" in a["text"] for a in first["activity"])
    # The second was built before the first landed: its turn began by merging the new main, which conflicted.
    assert [c["role"] for c in sandbox.calls()].count("merger") == 1
    assert sandbox.calls()[-1]["cwd"] == second["worktree"]
    assert f.merge_queue == [] and f.merge_holder is None and f.public(second)["merge_position"] is None


async def test_dependent_job_merges_after_the_job_it_depends_on(sandbox):
    sandbox.add_issue(46, "The prerequisite")
    sandbox.add_issue(47, "The dependent", body="Depends on #46\n\nPlease add it.")
    f = sandbox.factory()
    before, after = await f.run_issue(46), await f.run_issue(47)  # Run on an issue overrides its block
    await settle(f)
    assert before["stage"] == after["stage"] == "approved", (before.get("error"), after.get("error"))
    assert after["requires"] == [46] and before["requires"] == []

    # In the queue, the prerequisite goes first whatever the order of arrival.
    f.merge_queue = [after["id"], before["id"]]
    assert f._merge_next() == before["id"]
    assert f.public(after)["merge_waits_for"] == 46 and f.public(before)["merge_waits_for"] is None
    f.merge_queue = []

    # Merging the dependent first sets it aside: its prerequisite is waiting for a human, not on its way.
    await f.merge(after["id"])
    await settle(f)
    assert after["stage"] == "approved" and after["merge_after"] == 46
    assert merges(sandbox) == []
    gh = sandbox.gh()
    assert "factory:approved" in gh["issues"]["47"]["labels"]
    assert "depends on #46" in gh["prs"][str(after["pr"])]["comments"][-1]["body"]
    assert any("merges after #46" in a["text"] for a in after["activity"])

    # Once the prerequisite merges, the dependent follows by itself.
    await f.merge(before["id"])
    await settle(f)
    assert before["stage"] == after["stage"] == "merged", (before.get("error"), after.get("error"))
    assert merges(sandbox) == [str(before["pr"]), str(after["pr"])]
    assert after["merge_after"] is None
    assert "factory:approved" not in sandbox.gh()["issues"]["47"]["labels"]


async def test_pressing_merge_again_merges_a_set_aside_job_without_waiting(sandbox):
    sandbox.add_issue(46, "The prerequisite")
    sandbox.add_issue(47, "The dependent", body="Depends on #46")
    f = sandbox.factory()
    before, after = await f.run_issue(46), await f.run_issue(47)
    await settle(f)
    await f.merge(after["id"])
    await settle(f)
    assert after["stage"] == "approved" and after["merge_after"] == 46
    assert "press Merge on the job again" in sandbox.gh()["prs"][str(after["pr"])]["comments"][-1]["body"]

    await f.merge(after["id"])  # the operator's second press: don't wait for #46
    await settle(f)
    assert after["stage"] == "merged", after.get("error")
    assert before["stage"] == "approved" and merges(sandbox) == [str(after["pr"])]
    assert any("without waiting for what it depends on" in a["text"] for a in after["activity"])


async def test_dependency_cycle_holds_no_merge_back(sandbox):
    sandbox.add_issue(48, "One", body="Depends on #49")
    sandbox.add_issue(49, "Other", body="Depends on #48")
    f = sandbox.factory(auto_merge=True)
    one, other = await f.run_issue(48), await f.run_issue(49)
    await settle(f)
    assert one["stage"] == other["stage"] == "merged", (one.get("error"), other.get("error"))


async def test_build_round_starts_by_merging_the_latest_base(sandbox):
    sandbox.add_issue(50, "Escalated while main moves on")
    sandbox.scenario(approver=[{"decision": "ESCALATE", "for_human": "look"}, {"decision": "APPROVE"}])
    f = sandbox.factory()
    job = await f.run_issue(50)
    await settle(f)
    assert job["stage"] == "needs-human", job.get("error")
    assert not any("merged the latest" in a["text"] for a in job["activity"])  # round 1: nothing new on main

    base_commit = sandbox.advance_base("other.txt", "landed meanwhile\n")
    await f.feedback(job["id"], "Go on.")
    await settle(f)
    assert job["stage"] == "approved", job.get("error")
    assert any("round 2: merged the latest main into the branch" in a["text"] for a in job["activity"])
    sh(sandbox.repo, "git", "merge-base", "--is-ancestor", base_commit, f"origin/{job['branch']}")
    builder = [c for c in sandbox.calls() if c["role"] == "builder"][-1]
    assert "First, the base" not in builder["prompt"]  # a clean merge is nothing for the builder to do


async def test_build_round_conflict_with_the_base_is_the_builders_to_resolve(sandbox):
    sandbox.add_issue(51, "Escalated, then main conflicts")
    sandbox.scenario(approver=[{"decision": "ESCALATE", "for_human": "look"}, {"decision": "APPROVE"}],
                     builder=[{}, {"_action": "commit"}, {"_action": "resolve"}])
    f = sandbox.factory()
    job = await f.run_issue(51)
    await settle(f)
    base_commit = sandbox.advance_base("feature.txt", "ok from the base\n")
    await f.feedback(job["id"], "Go on.")
    await settle(f)

    assert job["stage"] == "approved", job.get("error")
    assert job["round"] == 2 and not job["build_reason"]
    assert any("round 2: the branch conflicts with main in feature.txt" in a["text"] for a in job["activity"])
    builders = [c for c in sandbox.calls() if c["role"] == "builder"]
    assert len(builders) == 3 and all(b["resume"] for b in builders[1:])
    assert "feedback-1.md" in builders[1]["prompt"]
    assert "First, the base: merging origin/main into your branch conflicts in:\n- feature.txt" in builders[1]["prompt"]
    # It committed without merging, so one fixup turn says what is missing and which merge this is.
    assert "origin/main isn't merged into the branch yet" in builders[2]["prompt"]
    assert "This round merges origin/main (conflicts in feature.txt)" in builders[2]["prompt"]
    sh(sandbox.repo, "git", "merge-base", "--is-ancestor", base_commit, f"origin/{job['branch']}")
    assert not any(c["role"] == "merger" for c in sandbox.calls())


async def test_builder_blocked_by_a_base_conflict_hands_the_human_the_conflict(sandbox):
    sandbox.add_issue(52, "Can't keep both")
    sandbox.scenario(approver=[{"decision": "ESCALATE", "for_human": "look"}],
                     builder=[{}, {"status": "BLOCKED", "blocked": "can't keep both", "_action": "none"}])
    f = sandbox.factory()
    stuck = await f.run_issue(52)
    await settle(f)
    sandbox.advance_base("feature.txt", "ok from the base again\n")
    await f.feedback(stuck["id"], "Go on.")
    await settle(f)
    assert stuck["stage"] == "needs-human", stuck.get("error")
    decision = (f.job_dir(stuck) / "decision.md").read_text()
    assert "can't keep both" in decision and "- feature.txt" in decision and "CONFLICT" in decision


# ---- the base's own checks: holding a job while they fail ------------------------------------------------------

BASE_FAILS = {"lint": "pass", "tests": "fail"}
BASE_PASSES = {"lint": "pass", "tests": "pass"}
HOLD_HEADING = "### Factory: waiting for the base's checks"
BASE_RUN = "https://github.com/acme/demo/actions/runs/8000/job/"


async def until(condition, timeout: float = 60) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() > deadline:
            raise TimeoutError("condition never held")
        await asyncio.sleep(0.02)


def hold_comments(sandbox, job: dict) -> list[str]:
    return [c["body"] for c in sandbox.gh()["prs"][str(job["pr"])]["comments"] if HOLD_HEADING in c["body"]]


def activity(job: dict) -> list[str]:
    return [a["text"] for a in job["activity"]]


async def test_a_base_failure_holds_the_job_until_the_base_has_a_new_passing_commit(sandbox):
    sandbox.add_issue(60, "Built while main is broken")
    sandbox.set_base_ci({"*": BASE_FAILS}, ci_from_base=True)
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(60)
    await until(lambda: job["id"] in f.merge_held and job.get("base_hold_commented"))
    broken = sandbox.base_sha()

    shown = f.public(job)
    assert job["stage"] == "merging" and shown["merge_phase"] == "base" and not job.get("error")
    assert shown["merge_hold"]["base"] == "main" and shown["merge_hold"]["commit"] == broken
    assert shown["merge_hold"]["checks"] == [{"name": "CI / tests", "url": BASE_RUN + "2"}]
    assert shown["merge_hold"]["since"]
    # It gave up its turn and its slot, but kept its place in the queue.
    assert f.merge_holder is None and f.merge_queue == [job["id"]] and f.slots_used() == 0
    assert not any(c["role"] == "merger" for c in sandbox.calls())
    assert not list((f.job_dir(job) / "round-1").glob("merge-fix-*.md"))
    assert job["requests"] == [] and merges(sandbox) == []
    [comment] = hold_comments(sandbox, job)
    assert broken in comment and f"[CI / tests]({BASE_RUN}2)" in comment and "once they pass on main" in comment
    assert json.loads((f.job_dir(job) / "job.json").read_text())["base_hold_commented"] is True
    assert f"held: main fails CI / tests on {broken[:7]} too; waiting for the base's checks" in activity(job)
    assert "merge_hold" not in json.loads((f.job_dir(job) / "job.json").read_text())

    # A new base commit whose checks pass lands: the job tries again by itself and merges.
    sandbox.set_base_ci({broken: BASE_FAILS, "*": BASE_PASSES})
    fixed = sandbox.advance_base("fix.txt", "the base is fixed\n")
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    assert f"trying again: main moved to {fixed[:7]}" in activity(job)
    assert f.public(job)["merge_hold"] is None and f.merge_held == {} and f.merge_queue == []
    assert not any(c["role"] == "merger" for c in sandbox.calls())
    assert len(hold_comments(sandbox, job)) == 1 and job["requests"] == []
    sh(sandbox.origin, "git", "merge-base", "--is-ancestor", fixed, "main")


async def test_a_held_job_merges_when_the_base_check_is_rerun_and_passes(sandbox):
    sandbox.add_issue(61, "Main's tests are flaky")
    sandbox.set_base_ci({"*": BASE_FAILS}, ci_from_base=True)
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(61)
    await until(lambda: job["id"] in f.merge_held)
    broken = sandbox.base_sha()
    assert reruns(sandbox) == []  # `[ci] reruns = 0`

    sandbox.set_base_ci({"*": BASE_PASSES})  # the base's checks were re-run on the same commit, and pass
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    assert f"trying again: CI / tests now pass on {broken[:7]}" in activity(job)
    # The PR's head didn't change, so its failed jobs were re-run once, outside `[ci] reruns`.
    assert reruns(sandbox) == [["run", "rerun", str(9000 + job["pr"]), "--failed"]]
    assert any("re-running the failed jobs (once more, as the base's checks pass now)" in t for t in activity(job))
    assert not any(c["role"] == "merger" for c in sandbox.calls()) and len(hold_comments(sandbox, job)) == 1


async def test_held_jobs_let_a_passing_job_merge_past_then_merge_in_order(sandbox):
    sandbox.add_issue(62, "First, held")
    sandbox.add_issue(63, "Second, held")
    sandbox.add_issue(64, "Third, passes")
    f = sandbox.factory()
    first, second = await f.run_issue(62), await f.run_issue(63)
    await settle(f)
    third = await f.run_issue(64)
    await settle(f)
    assert first["stage"] == second["stage"] == third["stage"] == "approved"

    sandbox.set_base_ci({"*": BASE_FAILS}, ci_from_base=True)
    await f.merge(first["id"])
    await f.merge(second["id"])
    await until(lambda: first["id"] in f.merge_held and second["id"] in f.merge_held)
    assert f.merge_queue == [first["id"], second["id"]] and f.merge_holder is None
    assert f.slots_used() == 0
    assert f.public(first)["merge_phase"] == f.public(second)["merge_phase"] == "base"
    assert [f.public(j)["merge_position"] for j in (first, second)] == [1, 2]

    # The third's checks pass (its own fix of the base, say): it merges past the held two.
    sandbox.set_base_ci(ci_from_base=False)
    await f.merge(third["id"])
    await until(lambda: f.merge_holder == third["id"] or third["stage"] == "merged")
    assert f.slots_used() <= 1
    await settle(f)
    for job in (first, second, third):
        assert job["stage"] == "merged", job.get("error")
    assert merges(sandbox) == [str(third["pr"]), str(first["pr"]), str(second["pr"])]
    assert f.merge_queue == [] and f.merge_held == {}


async def test_mixed_failures_run_the_merger_naming_the_base_failure_then_hold(sandbox):
    sandbox.add_issue(65, "Its own failure and the base's")
    sandbox.scenario(builder=[{"_action": "bad"}])
    sandbox.set_base_ci({"*": {"lint": "fail", "tests": "pass"}}, ci_from_base=True)
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(65)
    await until(lambda: job["id"] in f.merge_held)
    broken = sandbox.base_sha()

    [merger] = [c for c in sandbox.calls() if c["role"] == "merger"]
    assert "these checks failed on GitHub: CI / lint, CI / tests" in merger["prompt"]
    assert f"These also fail on origin/main itself, at {broken[:7]}: CI / lint." in merger["prompt"]
    assert "aren't this branch's to fix" in merger["prompt"]
    assert f.public(job)["merge_hold"]["checks"] == [{"name": "CI / lint", "url": BASE_RUN + "1"}]
    assert job["stage"] == "merging" and job["requests"] == [] and merges(sandbox) == []

    # Cancelling a held job takes it out of the queue like any merging job.
    await f.cancel(job["id"])
    assert job["stage"] == "cancelled" and f.merge_queue == [] and f.merge_held == {}
    assert f.public(job)["merge_hold"] is None


@pytest.mark.parametrize("base", ["no-checks", "read-fails"])
async def test_unknown_base_checks_go_to_the_merger_as_today(sandbox, base):
    sandbox.add_issue(66, "Checks that never pass")
    sandbox.set_ci("fail")
    if base == "read-fails":
        sandbox.set_base_ci({"*": BASE_FAILS}, base_ci_error=True)
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(66)
    await settle(f)

    assert job["stage"] == "needs-human", job.get("error")
    assert len([c for c in sandbox.calls() if c["role"] == "merger"]) == 2
    assert "had 2 attempts" in (f.job_dir(job) / "decision.md").read_text()
    assert [(r["stage"], r["cause"]) for r in job["requests"]] == [("needs-human", "merge-unfixed")]
    unread = [t for t in activity(job) if t.startswith("couldn't read main's checks on ")]
    assert len(unread) == (3 if base == "read-fails" else 0)
    assert hold_comments(sandbox, job) == [] and not any(t.startswith("held:") for t in activity(job))


async def test_pending_base_checks_are_waited_for_before_deciding(sandbox):
    sandbox.add_issue(67, "Main's checks are still running")
    sandbox.set_base_ci({"*": BASE_FAILS}, ci_from_base=True, base_ci_pending=3)
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(67)
    await until(lambda: job["id"] in f.merge_held)
    assert sandbox.gh()["base_ci_looks"][sandbox.base_sha()] >= 4
    assert not any(c["role"] == "merger" for c in sandbox.calls())
    await f.cancel(job["id"])

    # Still running at `[ci] timeout`: nothing is known about the base, so the merger runs as without it.
    sandbox.add_issue(68, "Main's checks never finish")
    sandbox.set_base_ci(base_ci_pending=10 ** 6)
    f = sandbox.factory(auto_merge=True, ci={**CI_FAST, "timeout": 0.3})
    stuck = await f.run_issue(68)
    await settle(f)
    assert stuck["stage"] == "needs-human", stuck.get("error")
    assert [c["role"] for c in sandbox.calls() if c["cwd"] == stuck["worktree"]].count("merger") == 2
    assert not any(t.startswith("held:") for t in activity(stuck))


async def test_a_base_failure_skipped_on_the_pr_does_not_hold_a_passing_pr(sandbox):
    sandbox.add_issue(69, "Main fails a check the PR doesn't run")
    sandbox.set_base_ci({"*": {**BASE_PASSES, "extended": "fail"}}, ci_from_base=True)
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(69)
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    assert hold_comments(sandbox, job) == [] and not any(t.startswith("held:") for t in activity(job))
    assert not any(c["role"] == "merger" for c in sandbox.calls())


async def test_conflict_resolved_while_the_base_fails_is_held_then_merged(sandbox):
    sandbox.add_issue(70, "Conflicts with a broken main")
    f = sandbox.factory()
    job = await approved_then_base_moves(sandbox, f, 70)
    sandbox.set_base_ci({"*": BASE_FAILS}, ci_from_base=True)
    await f.merge(job["id"])
    await until(lambda: job["id"] in f.merge_held)
    broken = sandbox.base_sha()

    # The merger resolved the conflict and reported READY; the checks then failed only as main's do.
    [merger] = [c for c in sandbox.calls() if c["role"] == "merger"]
    assert "conflicts with origin/main" in merger["prompt"] and "isn't a reason for BLOCKED" in merger["prompt"]
    assert (f.job_dir(job) / "round-1" / "merge-fix-1.md").read_text().startswith("STATUS: READY")
    assert "merge fix 1: the merger resolved the conflict" in activity(job)
    assert f.public(job)["merge_hold"]["commit"] == broken and job["requests"] == []

    sandbox.set_base_ci({broken: BASE_FAILS, "*": BASE_PASSES})
    sandbox.advance_base("fix.txt", "the base is fixed\n")
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    assert sh(sandbox.origin, "git", "show", "main:feature.txt") == "ok resolved round 1\n"
    assert len([c for c in sandbox.calls() if c["role"] == "merger"]) == 1


def base_reads(sandbox) -> int:
    return len([c for c in sandbox.gh_calls() if "/check-runs?" in " ".join(c)])


async def test_refresh_keeps_the_base_checks_and_marks_a_failed_read_stale(sandbox):
    sandbox.set_base_ci({"*": BASE_FAILS})
    f = sandbox.factory()
    assert f.snapshot()["base_checks"] is None
    events, unsubscribe = f.bus.subscribe(lambda e: e["type"] == "base_checks")
    await f.refresh_issues()
    kept = f.snapshot()["base_checks"]
    assert {k: kept[k] for k in ("branch", "commit", "verdict", "failed", "stale")} == {
        "branch": "main", "commit": sandbox.base_sha(), "verdict": "FAIL",
        "failed": [{"name": "CI / tests", "url": BASE_RUN + "2"}], "stale": False}
    assert kept["at"]

    sandbox.set_base_ci(base_ci_error=True)
    await f.refresh_issues()  # the read fails; the refresh doesn't
    assert f.snapshot()["base_checks"] == {**kept, "stale": True}
    unsubscribe()
    shown = []
    while not events.empty():
        shown.append(events.get_nowait()["base_checks"])
    assert shown == [kept, {**kept, "stale": True}]

    fresh = sandbox.factory()  # never read successfully: nothing to keep
    await fresh.refresh_issues()
    assert fresh.snapshot()["base_checks"] is None

    sandbox.set_base_ci(base_ci_error=False)
    reads = base_reads(sandbox)
    off = sandbox.factory(ci={"required": False})
    await off.refresh_issues()
    assert off.snapshot()["base_checks"] is None and base_reads(sandbox) == reads


# ---- pull requests made outside the factory (`factory queue-pr`) ------------------------------------------------


async def outside_done(f) -> None:
    await until(lambda: not f.outside_tasks)


def pr_comments(sandbox, n: int) -> list[str]:
    return [c["body"] for c in sandbox.gh()["prs"][str(n)]["comments"]]


async def test_an_outside_pr_is_brought_up_to_date_checked_and_merged(sandbox):
    n = sandbox.add_outside_pr("hand-made", "hand.txt", "made by hand\n")
    sandbox.advance_base("other.txt", "main moved on\n")  # the PR is behind main now
    sandbox.set_ci("pass")
    f = sandbox.factory()
    entry = await f.queue_outside(n)
    assert entry["status"] == "queued" and entry["kind"] == "outside" and entry["branch"] == "hand-made"
    await outside_done(f)

    assert f.outside_status(n)["status"] == "merged"
    pr = sandbox.gh()["prs"][str(n)]
    assert pr["state"] == "MERGED" and pr["merge_method"] == f"--{f.config['merge_method']}"
    on_main = sh(sandbox.origin, "git", "ls-tree", "--name-only", "main").split()
    assert {"hand.txt", "other.txt"} <= set(on_main)  # main was merged into the branch before it merged
    assert not sandbox.calls()  # no agent ran
    assert f.merge_queue == [] and f.merge_holder is None
    assert not (f.paths.worktrees / f"outside-pr-{n}").exists()
    assert not (f.store.root / "outside-prs.json").exists()
    assert f.snapshot()["outside"] == []  # a merged PR leaves the page


async def test_an_outside_pr_that_conflicts_needs_you_and_the_queue_goes_on(sandbox):
    clash = sandbox.add_outside_pr("clash", "README.md", "mine\n")
    sandbox.advance_base("README.md", "theirs\n")
    fine = sandbox.add_outside_pr("fine", "fine.txt", "ok\n")
    sandbox.set_ci("pass")
    f = sandbox.factory()
    await f.queue_outside(clash)
    await f.queue_outside(fine)
    await outside_done(f)

    stuck = f.outside_status(clash)
    assert stuck["status"] == "needs-you" and "conflicts with main in README.md" in stuck["problem"]
    assert f.outside_status(fine)["status"] == "merged"
    assert merges(sandbox) == [str(fine)]
    assert not sandbox.calls()  # no merger agent for a PR made outside the factory
    said = pr_comments(sandbox, clash)
    assert len(said) == 1 and "Factory: not merged" in said[0] and f"factory queue-pr {clash}" in said[0]
    assert [e["pr"] for e in f.snapshot()["outside"]] == [clash]
    saved = json.loads((f.store.root / "outside-prs.json").read_text())
    assert [(e["pr"], e["status"]) for e in saved] == [(clash, "needs-you")]


async def test_an_outside_pr_whose_checks_fail_needs_you_then_merges_when_tried_again(sandbox):
    n = sandbox.add_outside_pr("red", "red.txt", "x\n")
    sandbox.set_ci("fail")
    f = sandbox.factory()
    await f.queue_outside(n)
    await outside_done(f)
    stuck = f.outside_status(n)
    assert stuck["status"] == "needs-you" and "checks failed" in stuck["problem"] and "tests" in stuck["problem"]
    assert merges(sandbox) == [] and not sandbox.calls()

    sandbox.set_ci("pass")
    again = await f.retry_outside(n)
    assert again["status"] == "queued" and again["problem"] is None
    await outside_done(f)
    assert f.outside_status(n)["status"] == "merged" and merges(sandbox) == [str(n)]
    with pytest.raises(Refused, match="already merged"):
        await f.remove_outside(n)


async def test_a_flaky_check_on_an_outside_pr_is_rerun_within_ci_reruns(sandbox):
    n = sandbox.add_outside_pr("flaky", "flaky.txt", "x\n")
    sandbox.set_ci("flaky")
    f = sandbox.factory(ci={**sandbox.factory().config.ci, "reruns": 1})
    await f.queue_outside(n)
    await outside_done(f)
    assert f.outside_status(n)["status"] == "merged"
    assert reruns(sandbox) == [["run", "rerun", str(9000 + n), "--failed"]]


async def test_outside_prs_the_queue_cant_merge_are_refused(sandbox):
    draft = sandbox.add_outside_pr("draft", "d.txt", "x\n", isDraft=True)
    fork = sandbox.add_outside_pr("fork", "k.txt", "x\n", cross_repository=True)
    closed = sandbox.add_outside_pr("closed", "c.txt", "x\n", state="CLOSED")
    sh(sandbox.repo, "git", "push", "-q", "origin", "HEAD:refs/heads/release")
    other = sandbox.add_outside_pr("elsewhere", "e.txt", "x\n", base="release")
    ok = sandbox.add_outside_pr("ok", "ok.txt", "x\n")
    sandbox.set_ci("pass", ci_pending=10_000)  # it stays in the queue, waiting for its checks
    f = sandbox.factory()
    for n, why in ((draft, "is a draft"), (fork, "from a fork"), (closed, "is closed"), (other, "targets release")):
        with pytest.raises(Refused, match=why):
            await f.queue_outside(n)
    f.store.jobs["001-x"] = {"id": "001-x", "pr": 4242}  # a factory job's PR merges through its job
    with pytest.raises(Refused, match="job 001-x's"):
        await f.queue_outside(4242)
    del f.store.jobs["001-x"]
    await f.queue_outside(ok)
    with pytest.raises(Refused, match="already in the merge queue"):
        await f.queue_outside(ok)
    with pytest.raises(Refused, match="already in the merge queue"):
        await f.retry_outside(ok)
    with pytest.raises(Refused, match="isn't in the merge queue"):
        await f.retry_outside(draft)
    await f.remove_outside(ok)  # at once, perhaps before its turn's task ran at all
    assert f.merge_queue == [] and f.merge_holder is None and f.outside_status(ok)["status"] == "removed"
    await f.shutdown()


async def test_removing_an_outside_pr_stops_its_turn_and_frees_the_queue(sandbox):
    n = sandbox.add_outside_pr("slow", "slow.txt", "x\n")
    sandbox.set_ci("pass", ci_pending=10_000)
    f = sandbox.factory()
    await f.queue_outside(n)
    await until(lambda: f.merge_holder == f"pr-{n}" and f.merge_phase == "checks")
    assert f.outside_status(n)["merge_position"] == 0 and f.outside_status(n)["status"] == "merging"
    removed = await f.remove_outside(n)
    assert removed["status"] == "removed" and removed["merge_position"] is None
    assert f.merge_queue == [] and f.merge_holder is None and not f.outside_tasks
    assert f.snapshot()["outside"] == [] and not (f.store.root / "outside-prs.json").exists()
    assert not (f.paths.worktrees / f"outside-pr-{n}").exists() and merges(sandbox) == []


async def test_an_outside_pr_takes_its_turn_after_the_job_merging_now(sandbox):
    sandbox.add_issue(80, "Factory work")
    n = sandbox.add_outside_pr("hand-made", "hand.txt", "made by hand\n")
    sandbox.set_ci("auto", ci_pending=20)
    f = sandbox.factory(auto_merge=True)
    job = await f.run_issue(80)
    await until(lambda: f.merge_holder == job["id"])
    queued = await f.queue_outside(n)
    assert queued["merge_position"] == 1 and queued["status"] == "queued"
    sandbox.set_ci("pass")
    await settle(f)
    await outside_done(f)
    assert job["stage"] == "merged" and f.outside_status(n)["status"] == "merged"
    assert merges(sandbox) == [str(job["pr"]), str(n)]  # one at a time, in the order they came
    on_main = sh(sandbox.origin, "git", "ls-tree", "--name-only", "main").split()
    assert {"feature.txt", "hand.txt"} <= set(on_main)


async def test_queued_outside_prs_are_back_in_the_queue_after_a_restart(sandbox):
    n = sandbox.add_outside_pr("hand-made", "hand.txt", "x\n")
    sandbox.set_ci("pass", ci_pending=10_000)
    first = sandbox.factory()
    await first.queue_outside(n)
    await until(lambda: first.merge_phase == "checks")
    await first.shutdown()
    saved = json.loads((first.store.root / "outside-prs.json").read_text())
    assert [(e["pr"], e["status"]) for e in saved] == [(n, "merging")]

    sandbox.set_ci("pass", ci_pending=0)
    second = sandbox.factory()  # startup puts it back in the queue
    assert second.outside_status(n)["status"] in ("queued", "merging")
    await outside_done(second)
    assert second.outside_status(n)["status"] == "merged" and merges(sandbox) == [str(n)]
