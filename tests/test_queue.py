"""End-to-end runs of the queue: auto-refresh, dependencies between issues and the operator's order."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from conftest import FAKE_BIN, settle, sh
from software_factory import config as config_mod
from software_factory.github import MARKER
from software_factory.server import create_app


class Ticks:
    """Stands in for `Factory.watch_sleep` and `watch_clock`: no real sleeping, a clock that moves only by the
    waits, and the test decides when the next tick runs."""

    def __init__(self, factory):
        self.slept: list[int] = []
        self.now = 0.0
        self.ticked = asyncio.Event()
        self.go = asyncio.Event()
        factory.watch_sleep = self.sleep
        factory.watch_clock = lambda: self.now

    async def sleep(self, seconds: int) -> None:
        self.slept.append(seconds)
        self.now += seconds
        self.ticked.set()
        await self.go.wait()
        self.go.clear()

    async def wait(self) -> None:
        """Wait until the current tick has finished."""
        await asyncio.wait_for(self.ticked.wait(), 60)
        self.ticked.clear()

    async def next(self) -> None:
        """Let the loop run its next tick, and wait for it to finish."""
        self.go.set()
        await self.wait()


async def test_watch_off_polls_nothing(sandbox):
    sandbox.add_issue(41, "Not watched")
    f = sandbox.factory(watch={"interval": 0})
    f.start_watch()
    assert f.watcher is None
    await asyncio.sleep(0.2)
    assert f.issues_at is None and not f.store.jobs
    assert f.snapshot()["auto"] == {"on": False, "interval": 60, "issues_interval": 0, "checked_at": None,
                                       "slow": False, "paused_until": None}
    assert "watch" not in f.snapshot()["config"]
    await f.shutdown()


async def test_watch_does_not_restart_failed_or_interrupted_jobs(sandbox):
    sandbox.add_issue(42, "Spec writer crashes")
    sandbox.add_issue(43, "Interrupted")
    sandbox.scenario(**{"spec-writer": [{"_fail": "boom"}, {}]})
    f = sandbox.factory()
    failed = await f.run_issue(42)
    await settle(f)
    assert failed["stage"] == "spec" and "boom" in failed["error"]
    assert [r["status"] for r in failed["runs"] if r["agent"] == "spec-writer"] == ["error"]
    interrupted = f.store.create({"number": 43, "title": "Interrupted", "url": "u"})
    interrupted["stage"] = "build"
    f.store.save(interrupted)

    g = sandbox.factory()  # a restart: startup marks #43's job interrupted
    assert not g.auto_on
    calls = len(sandbox.calls())
    ticks = Ticks(g)
    g.set_auto(True)
    await ticks.wait()
    await settle(g)
    await ticks.next()
    await settle(g)
    for job_id, stage in ((failed["id"], "spec"), (interrupted["id"], "build")):
        job = g.store.get(job_id)
        assert job["stage"] == stage and job["error"] and job_id not in g.tasks
    assert len(sandbox.calls()) == calls

    assert g.auto_checked_at and len(ticks.slept) == 2

    await g.resume(failed["id"])
    await settle(g)
    assert g.store.get(failed["id"])["stage"] == "approved"
    await g.resume(interrupted["id"])
    assert interrupted["id"] in g.tasks  # only Resume restarts it
    await settle(g)
    assert len(sandbox.calls()) > calls
    await g.shutdown()


async def test_watch_poll_failure_shows_a_notice_and_continues(sandbox):
    sandbox.set_offline(True)
    sandbox.add_issue(44, "Waits for the network")
    f = sandbox.factory(watch={"interval": 30})
    notices, unsubscribe = f.bus.subscribe(lambda e: e["type"] == "notice")
    ticks = Ticks(f)
    f.start_watch()
    await ticks.wait()
    assert "offline" in notices.get_nowait()["text"]
    assert f.issues_at is None and not f.store.jobs
    assert f.auto_on and f.auto_checked_at is None and f.watcher is not None

    sandbox.set_offline(False)
    await ticks.next()
    await settle(f)
    unsubscribe()
    assert f.issues_at and f.auto_checked_at
    job = f.store.by_issue(44)
    assert job and job["stage"] == "approved", job and job.get("error")
    assert ticks.slept == [30, 30] and f.watcher is not None
    await f.shutdown()


async def test_shutdown_cancels_the_watcher(sandbox):
    f = sandbox.factory(watch={"interval": 30})
    ticks = Ticks(f)
    f.start_watch()
    watcher = f.watcher
    f.start_watch()  # already running: no second task
    assert f.watcher is watcher
    await ticks.wait()
    await f.shutdown()
    assert watcher.done() and watcher.cancelled()
    assert f.watcher is None


def api(f) -> httpx.AsyncClient:
    """A client for f's app that runs in the test's own event loop, so the tasks it starts run there too."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(f)), base_url="http://localhost:8765")


async def test_auto_refresh_starts_the_queue_and_refills_it(sandbox):
    sandbox.scenario(builder=[{"_sleep": 0.5, "_action": "commit"}])
    for n in (21, 22, 23):
        sandbox.add_issue(n, f"Queued {n}")
    f = sandbox.factory()
    ticks = Ticks(f)
    async with api(f) as client:
        res = await client.post("/api/repos/repo/queue/auto", json={"on": True})
    assert res.status_code == 200, res.text
    assert res.json()["auto"]["on"] is True
    await ticks.wait()
    assert sorted(j["issue"] for j in f.store.jobs.values()) == [21, 22] and len(f.tasks) == 2  # concurrency 2

    # A finished job frees a slot, and the next queued issue starts without waiting for the timer.
    await settle(f, timeout=120)
    assert ticks.slept == [60]
    assert sorted((j["issue"], j["stage"]) for j in f.store.jobs.values()) == [
        (21, "approved"), (22, "approved"), (23, "approved")]

    sandbox.add_issue(24, "Labelled later")
    await ticks.next()
    await settle(f)
    job = f.store.by_issue(24)
    assert job and job["stage"] == "approved", job and job.get("error")
    assert f.watcher is not None and not f.watcher.done()
    await f.shutdown()


async def test_auto_refresh_stays_on_with_an_empty_queue(sandbox):
    f = sandbox.factory()
    ticks = Ticks(f)
    f.set_auto(True)
    await ticks.wait()
    assert f.auto_on and f.auto_checked_at and f.issues == [] and not f.store.jobs
    assert f.watcher is not None and not f.watcher.done()

    sandbox.add_issue(31, "Labelled later")
    await ticks.next()
    await settle(f)
    job = f.store.by_issue(31)
    assert job and job["stage"] == "approved", job and job.get("error")
    assert f.auto_on
    await f.shutdown()


async def test_auto_refresh_off_starts_nothing_but_jobs_run_to_their_end(sandbox):
    sandbox.add_issue(32, "Run by hand")
    f = sandbox.factory(auto_merge=True)
    assert not f.auto_on
    job = await f.run_issue(32)
    sandbox.add_issue(33, "Labelled while off")
    await settle(f)
    assert job["stage"] == "merged", job.get("error")
    await asyncio.sleep(0.3)
    assert f.store.by_issue(33) is None and f.watcher is None and not f._background

    other = await f.run_issue(33)
    await settle(f)
    assert other["stage"] == "merged", other.get("error")
    assert [a["action"] for a in other["actions"]] == ["run"]


async def test_auto_refresh_marks_a_pr_merged_on_github(sandbox):
    sandbox.add_issue(34, "Merged by hand")
    f = sandbox.factory()
    job = await f.run_issue(34)
    await settle(f)
    assert job["stage"] == "approved", job.get("error")
    ticks = Ticks(f)
    f.set_auto(True)
    await ticks.wait()
    assert job["stage"] == "approved"

    with sandbox.change_gh() as state:
        state["prs"][str(job["pr"])]["state"] = "MERGED"
    await ticks.next()
    await settle(f)
    assert job["stage"] == "merged"
    await f.shutdown()


async def test_auto_refresh_state_survives_a_restart(sandbox):
    f = sandbox.factory()
    assert not f.auto_on and not f.paths.auto_refresh.exists()  # no file: [watch] interval 0 means off
    f.set_auto(True)
    assert json.loads(f.paths.auto_refresh.read_text()) == {"on": True}
    again = sandbox.factory()
    assert again.auto_on and again.auto_interval == 60  # [watch] interval 0: turned on, the interval is 60
    again.set_auto(False)
    assert not sandbox.factory().auto_on
    await f.shutdown()
    await again.shutdown()


async def test_auto_refresh_defaults_to_the_config_without_a_saved_state(sandbox):
    f = sandbox.factory(watch={"interval": 30})
    assert f.auto_on and f.auto_interval == 30 and f.snapshot()["auto"]["interval"] == 30
    assert not sandbox.factory(watch={"interval": 0}).auto_on
    assert not f.paths.auto_refresh.exists()


def started(sandbox, watch: int | None = None, interval: int = 0):
    """A factory as `factory serve` makes one: `watch` is the --watch override, `interval` [watch] interval."""
    from software_factory.factory import Factory
    from software_factory.github import GitHub
    cfg = config_mod.load(sandbox.repo)
    cfg.data["watch"] = {"interval": interval}
    return Factory(cfg, GitHub(sandbox.repo, str(FAKE_BIN / "gh")), watch=watch)


async def test_watch_flag_overrides_the_saved_state_without_saving(sandbox):
    sandbox.factory().set_auto(True)
    path = sandbox.repo / "factory" / "auto-refresh.json"
    off = started(sandbox, watch=0)
    assert not off.auto_on and off.auto_interval == 60
    assert json.loads(path.read_text()) == {"on": True}

    sandbox.factory().set_auto(False)
    on = started(sandbox, watch=45)
    assert on.auto_on and on.auto_interval == 45
    assert json.loads(path.read_text()) == {"on": False}


async def test_unreadable_auto_refresh_state_uses_the_config(sandbox, caplog):
    path = sandbox.repo / "factory" / "auto-refresh.json"
    for bad in ("{", '{"on": "yes"}', "[true]", '{"on": 1}'):
        path.write_text(bad)
        caplog.clear()
        assert not started(sandbox).auto_on, bad
        assert "Couldn't read the saved auto-refresh state" in caplog.text, bad
        assert started(sandbox, interval=30).auto_on, bad
        assert path.read_text() == bad


async def test_auto_refresh_has_one_loop_and_turning_it_off_ends_it(sandbox):
    f = sandbox.factory()
    ticks = Ticks(f)
    f.set_auto(True)
    watcher = f.watcher
    f.set_auto(True)  # already running: no second loop
    assert f.watcher is watcher
    await ticks.wait()
    f.set_auto(False)  # sleeping: it stops at once
    await asyncio.wait_for(asyncio.gather(watcher, return_exceptions=True), 5)
    assert watcher.done() and not f.auto_on

    ticks = Ticks(f)
    f.set_auto(True)
    watcher = f.watcher
    assert watcher is not None and not watcher.done()
    await ticks.wait()
    await f.shutdown()
    assert watcher.done() and watcher.cancelled() and f.watcher is None
    assert json.loads(f.paths.auto_refresh.read_text()) == {"on": True}  # shutdown doesn't change the saved state


async def test_turning_auto_refresh_off_lets_the_check_in_progress_finish(sandbox):
    sandbox.add_issue(35, "Started by the last check")
    f = sandbox.factory()
    ticks = Ticks(f)
    reading = asyncio.Event()
    release = asyncio.Event()
    refresh = f.refresh_issues

    async def slow_refresh() -> None:
        reading.set()
        await release.wait()
        await refresh()
    f.refresh_issues = slow_refresh
    f.set_auto(True)
    watcher = f.watcher
    await asyncio.wait_for(reading.wait(), 10)
    f.set_auto(False)
    release.set()
    await asyncio.wait_for(asyncio.gather(watcher, return_exceptions=True), 30)
    assert not watcher.cancelled()
    assert f.auto_checked_at and f.store.by_issue(35)
    await settle(f)
    assert ticks.slept == [] and not f.auto_on
    job = f.store.by_issue(35)
    assert job["stage"] == "approved", job.get("error")


QUICK = {"interval": 0, "issues_interval": 7}  # Auto-refresh starts off; turned on, full checks every 60s


async def through_full_check(ticks) -> None:
    """Let the loop run its quick checks until it waits out the rest of the interval, then the full check."""
    while ticks.slept[-1] == 7:
        await ticks.next()
    await ticks.next()


def status_lookups(calls, number: int) -> list:
    return [c for c in calls if c[:2] == ["api", "graphql"] and f"number={number}" in c]


async def test_quick_check_starts_a_new_issue_between_full_checks(sandbox):
    f = sandbox.factory(watch={"interval": 60, "issues_interval": 7})
    ticks = Ticks(f)
    f.start_watch()
    await ticks.wait()
    assert f.issues == [] and f.snapshot()["auto"]["issues_interval"] == 7

    sandbox.add_issue(51, "Labelled after the full check")
    await ticks.next()
    job = f.store.by_issue(51)
    assert job and [i["job"] for i in f.issues] == [job["id"]]
    await settle(f)
    assert job["stage"] == "approved", job.get("error")

    while len(ticks.slept) < 9:
        await ticks.next()
    assert ticks.slept == [7, 7, 7, 7, 7, 7, 7, 7, 4]
    f.auto_checked_at = None
    calls = len(sandbox.gh_calls())
    await ticks.next()
    assert f.auto_checked_at is not None
    assert any("/pulls?" in " ".join(c) for c in sandbox.gh_calls()[calls:])
    assert ticks.slept[-1] == 7
    await f.shutdown()


async def test_quick_check_with_nothing_new_makes_one_call_and_publishes_nothing(sandbox):
    sandbox.add_issue(40, "Needs 81", body="Depends on #81")
    sandbox.add_issue(81, "Not queued", labels=())
    f = sandbox.factory(watch=QUICK)
    ticks = Ticks(f)
    f.set_auto(True)
    await ticks.wait()
    issues_at = f.issues_at
    assert issues_at and blockers(f, 40)

    calls = len(sandbox.gh_calls())
    events, unsubscribe = f.bus.subscribe()
    await ticks.next()
    unsubscribe()
    new = sandbox.gh_calls()[calls:]
    assert len(new) == 1 and "/issues?" in new[0][2] and "labels=factory" in new[0][2], new
    assert new[0][3] == "-H" and new[0][4].startswith("If-None-Match: "), new  # free while nothing changes
    assert events.empty() and f.issues_at == issues_at
    await f.shutdown()


async def test_quick_check_leaves_merged_prs_and_needs_info_to_the_full_check(sandbox):
    sandbox.add_issue(34, "Merged by hand")
    sandbox.add_issue(8, "Vague")
    sandbox.scenario(intake=[{}, {"decision": "NEEDS-INFO", "questions": ["Why?"]}, {"decision": "REJECT"}])
    f = sandbox.factory(watch=QUICK)
    merged = await f.run_issue(34)
    await settle(f)
    vague = await f.run_issue(8)
    await settle(f)
    assert merged["stage"] == "approved", merged.get("error")
    assert vague["stage"] == "needs-info", vague.get("error")

    ticks = Ticks(f)
    f.set_auto(True)
    await ticks.wait()
    with sandbox.change_gh() as state:
        state["prs"][str(merged["pr"])]["state"] = "MERGED"
    sandbox.comment_as(8, "alice", "Because.")
    await ticks.next()
    await settle(f)
    assert merged["stage"] == "approved" and vague["stage"] == "needs-info"

    await through_full_check(ticks)
    await settle(f)
    assert merged["stage"] == "merged"
    assert vague["stage"] == "rejected", vague.get("error")
    await f.shutdown()


async def test_quick_check_reuses_outside_dependency_answers(sandbox):
    sandbox.add_issue(40, "Needs 81", body="Depends on #81")
    sandbox.add_issue(81, "Not queued", labels=())
    f = sandbox.factory(watch=QUICK)
    ticks = Ticks(f)
    f.set_auto(True)
    await ticks.wait()
    assert len(status_lookups(sandbox.gh_calls(), 81)) == 1

    calls = len(sandbox.gh_calls())
    await ticks.next()
    assert status_lookups(sandbox.gh_calls()[calls:], 81) == []

    sandbox.add_issue(42, "Needs 82", body="Depends on #82")
    sandbox.add_issue(82, "Not queued either", labels=())
    calls = len(sandbox.gh_calls())
    await ticks.next()
    assert len(status_lookups(sandbox.gh_calls()[calls:], 82)) == 1
    assert status_lookups(sandbox.gh_calls()[calls:], 81) == []
    assert blockers(f, 42) and blockers(f, 42)[0]["kind"] == "not-queued"

    calls = len(sandbox.gh_calls())
    await ticks.next()
    assert status_lookups(sandbox.gh_calls()[calls:], 82) == []
    await f.shutdown()


async def test_quick_check_with_every_slot_in_use_only_queues_the_new_issue(sandbox):
    sandbox.scenario(builder=[{"_sleep": 30, "_action": "commit"}])
    sandbox.add_issue(21, "Takes the only slot")
    f = sandbox.factory(concurrency=1, watch=QUICK)
    ticks = Ticks(f)
    f.set_auto(True)
    await ticks.wait()
    assert f.store.by_issue(21) and f.slots_used() == 1

    sandbox.add_issue(22, "Labelled while the slot is busy")
    events, unsubscribe = f.bus.subscribe(lambda e: e["type"] == "issues")
    await ticks.next()
    unsubscribe()
    assert f.store.by_issue(22) is None
    assert 22 in [i["number"] for i in events.get_nowait()["issues"]]
    assert 22 in [i["number"] for i in f.snapshot()["issues"]]
    await f.shutdown()


async def test_quick_check_failure_is_noticed_once_and_pauses_quick_checks(sandbox):
    f = sandbox.factory(watch=QUICK)
    ticks = Ticks(f)
    f.set_auto(True)
    await ticks.wait()
    queue, _ = f.bus.subscribe(lambda e: e["type"] == "notice")
    quick_failures = lambda texts: [t for t in texts if "couldn't check for new issues" in t]  # noqa: E731

    sandbox.set_queue_list_fails(True)
    await ticks.next()
    said = notices(queue)
    assert len(quick_failures(said)) == 1, said
    assert ticks.slept == [7, 53]  # paused: the rest of the interval, then the full check
    await ticks.next()  # the full check fails too
    assert ticks.slept == [7, 53, 60]
    await ticks.next()
    said = notices(queue)
    assert quick_failures(said) == [] and any("Couldn't read the queue" in t for t in said), said

    sandbox.set_queue_list_fails(False)
    await ticks.next()  # a full check succeeds: quick checks resume
    assert ticks.slept[-1] == 7
    await ticks.next()
    assert ticks.slept[-1] == 7
    sandbox.set_queue_list_fails(True)
    await ticks.next()
    assert len(quick_failures(notices(queue))) == 1
    await f.shutdown()


async def test_issues_interval_off_or_too_long_runs_no_quick_checks(sandbox):
    for quick in (None, 0, 60, 90):
        watch = {"interval": 60} | ({} if quick is None else {"issues_interval": quick})
        f = sandbox.factory(watch=watch)
        ticks = Ticks(f)
        f.watch_clock = None  # not consulted
        f.start_watch()
        await ticks.wait()
        await ticks.next()
        await ticks.next()
        assert ticks.slept == [60, 60, 60], quick
        assert f.snapshot()["auto"]["issues_interval"] == 0
        await f.shutdown()

    f = sandbox.factory(watch=QUICK)
    ticks = Ticks(f)
    f.set_auto(True)
    watcher = f.watcher
    await ticks.wait()
    await ticks.next()
    f.set_auto(False)  # sleeping before a quick check: it stops at once
    await asyncio.wait_for(asyncio.gather(watcher, return_exceptions=True), 5)
    assert watcher.done() and ticks.slept == [7, 7]

    ticks = Ticks(f)
    f.set_auto(True)
    watcher = f.watcher
    await ticks.wait()
    await ticks.next()
    await f.shutdown()
    assert watcher.cancelled() and f.watcher is None


async def test_running_an_issue_announces_that_it_left_the_queue(sandbox):
    sandbox.add_issue(50, "Leaves the queue")
    f = sandbox.factory()
    await f.refresh_issues()
    assert [(i["number"], i["job"]) for i in f.issues] == [(50, None)]

    events, unsubscribe = f.bus.subscribe(lambda e: e["type"] == "issues")
    job = await f.run_issue(50)
    unsubscribe()
    assert [(i["number"], i["job"]) for i in events.get_nowait()["issues"]] == [(50, job["id"])]
    await settle(f)
    assert job["stage"] == "approved", job.get("error")


# ---- dependencies between queued issues -----------------------------------------------------


def blockers(f, number: int) -> list[dict]:
    return next(i for i in f.issues if i["number"] == number)["blocked_by"]


def notices(queue) -> list[str]:
    out = []
    while not queue.empty():
        out.append(queue.get_nowait()["text"])
    return out


async def test_dependency_waits_for_merge(sandbox):
    sandbox.add_issue(40, "Needs 41", body="Builds on the other one.\n\nDepends on #41\n")
    sandbox.add_issue(41, "Prerequisite")
    f = sandbox.factory()
    await f.watch_tick()
    await settle(f)
    await f.refresh_issues()
    assert [j["issue"] for j in f.store.jobs.values()] == [41]
    dep = f.store.by_issue(41)
    assert dep["stage"] == "approved"
    assert [i["number"] for i in f.issues] == [41, 40]
    assert blockers(f, 40) == [{"issue": 41, "kind": "approved",
                                "reason": f"#41 is approved and waiting for you to merge PR #{dep['pr']}"}]

    with sandbox.change_gh() as state:
        state["prs"][str(dep["pr"])]["state"] = "MERGED"
    await f.watch_tick()
    await settle(f)
    assert dep["stage"] == "merged"  # a PR merged on GitHub is noticed at the next refresh
    assert "factory:approved" not in sandbox.gh()["issues"]["41"]["labels"]
    job = f.store.by_issue(40)
    assert job and job["stage"] == "approved", job and job.get("error")


async def test_unrelated_issue_runs_alongside_blocked(sandbox):
    sandbox.add_issue(50, "Needs 51", body="Depends on #51")
    sandbox.add_issue(51, "Prerequisite")
    sandbox.add_issue(52, "Unrelated")
    f = sandbox.factory()
    await f.watch_tick()
    assert sorted(j["issue"] for j in f.store.jobs.values()) == [51, 52]
    assert len(f.tasks) == 2
    assert blockers(f, 50) == [{"issue": 51, "kind": "waiting", "reason": "waiting for #51 to be merged"}]
    await settle(f)
    assert f.store.by_issue(50) is None


async def test_blocked_by_unlabelled_issue(sandbox):
    sandbox.add_issue(60, "Needs 61", body="- Blocked by: #61")
    sandbox.add_issue(61, "Not queued", labels=())
    f = sandbox.factory()
    await f.watch_tick()
    await settle(f)
    assert f.store.by_issue(60) is None and not f.store.jobs
    assert blockers(f, 60) == [{"issue": 61, "kind": "not-queued", "reason": "blocked by #61, which isn't in the queue"}]
    assert f.issues[0]["requires"] == [61]


async def test_blocked_by_issue_closed_without_merge(sandbox):
    sandbox.add_issue(62, "Needs 63", body="Depends on #63")
    sandbox.add_issue(63, "Closed as won't do", labels=())
    sandbox.close_issue(63)
    f = sandbox.factory()
    await f.watch_tick()
    await settle(f)
    assert f.store.by_issue(62) is None
    assert blockers(f, 62) == [{"issue": 63, "kind": "closed", "reason": "#63 was closed without a merged PR"}]

    sandbox.close_issue(63, merged_pr=200)
    await f.watch_tick()
    await settle(f)
    assert blockers(f, 62) == []
    job = f.store.by_issue(62)
    assert job and job["stage"] == "approved", job and job.get("error")


async def test_blocked_by_missing_issue_is_unknown(sandbox):
    sandbox.add_issue(64, "Needs a ghost", body="Depends on #999")
    f = sandbox.factory()
    queue, _ = f.bus.subscribe(lambda e: e["type"] == "notice")
    await f.watch_tick()
    assert blockers(f, 64) == [{"issue": 999, "kind": "unknown", "reason": "couldn't read #999"}]
    assert not f.store.jobs and notices(queue) == []


async def test_dependency_cycle_notice_and_drain(sandbox):
    sandbox.add_issue(70, "Needs 71", body="Depends on #71")
    sandbox.add_issue(71, "Needs 70", body="Blocked by #70")
    f = sandbox.factory()
    queue, _ = f.bus.subscribe(lambda e: e["type"] == "notice")
    await f.watch_tick()
    assert notices(queue) == ["Dependency cycle among #70, #71: ignoring those declarations; "
                              "they run in issue-number order."]
    assert [j["issue"] for j in sorted(f.store.jobs.values(), key=lambda j: j["id"])] == [70, 71]
    assert f.snapshot()["dependencies"] == {"edges": [], "cycles": [[70, 71]]}
    await settle(f)
    await f.refresh_issues()
    assert notices(queue) == []


async def test_run_issue_overrides_block(sandbox):
    sandbox.add_issue(80, "Needs 81", body="Depends on #81")
    sandbox.add_issue(81, "Not queued", labels=())
    f = sandbox.factory()
    await f.refresh_issues()
    assert blockers(f, 80)
    job = await f.run_issue(80)
    assert job["id"] in f.tasks
    await settle(f)
    assert job["stage"] == "approved", job.get("error")


async def test_snapshot_carries_dependencies(sandbox):
    sandbox.add_issue(84, "Needs 85 and 86", body="Depends on #85, #86\n```\nDepends on #87\n```")
    sandbox.add_issue(85, "Needs 86", body="* blocked by #86")
    sandbox.add_issue(86, "Base")
    f = sandbox.factory()
    await f.refresh_issues()
    snap = f.snapshot()
    assert snap["dependencies"] == {"edges": [{"issue": 84, "requires": 85}, {"issue": 84, "requires": 86},
                                              {"issue": 85, "requires": 86}], "cycles": []}
    assert [(i["number"], i["requires"], [b["issue"] for b in i["blocked_by"]]) for i in snap["issues"]] == [
        (86, [], []), (85, [86], [86]), (84, [85, 86], [85, 86])]
    assert all(b["kind"] == "waiting" for i in snap["issues"] for b in i["blocked_by"])


async def test_needs_info_restart_waits_for_dependency(sandbox):
    sandbox.add_issue(90, "Vague and blocked", body="Depends on #91")
    sandbox.add_issue(91, "Not queued", labels=())
    sandbox.scenario(intake=[{"decision": "NEEDS-INFO", "questions": ["Why?"]}, {"decision": "ACCEPT"}])
    f = sandbox.factory()
    job = await f.run_issue(90)
    await settle(f)
    assert job["stage"] == "needs-info"

    sandbox.comment_as(90, "alice", "Because.")
    before = len(sandbox.gh_calls())
    await f.watch_tick()
    await settle(f)
    assert job["stage"] == "needs-info"
    assert not [c for c in sandbox.gh_calls()[before:] if c[:3] == ["issue", "view", "90"]]


# ---- the operator's queue order -----------------------------------------------------------


def numbers(f) -> list[int]:
    return [i["number"] for i in f.issues]


def saved_order(f) -> list[int] | None:
    path = f.paths.queue_order
    return json.loads(path.read_text()) if path.exists() else None


async def queued_factory(sandbox, issues=(21, 22, 23), **overrides):
    for n in issues:
        sandbox.add_issue(n, f"Queued {n}")
    f = sandbox.factory(**overrides)
    await f.refresh_issues()
    return f


async def test_queue_order_route_saves_and_publishes_without_github(sandbox):
    f = await queued_factory(sandbox)
    before = len(sandbox.gh_calls())
    with TestClient(create_app(f), base_url="http://localhost:8765") as client:
        events, unsubscribe = f.bus.subscribe(lambda e: e["type"] == "issues")  # the app gives f the hub's bus
        res = client.post("/api/repos/repo/queue/order", json={"order": [23, 99, 21]})
    unsubscribe()
    assert res.status_code == 200, res.text
    body = res.json()
    assert [i["number"] for i in body["issues"]] == [23, 21, 22]
    assert body["queue_order"] == [23, 21] and f.queue_order == [23, 21]
    assert saved_order(f) == [23, 21]
    event = events.get_nowait()
    assert [i["number"] for i in event["issues"]] == [23, 21, 22] and event["queue_order"] == [23, 21]
    assert len(sandbox.gh_calls()) == before


async def test_queue_order_refuses_bad_input(sandbox):
    f = await queued_factory(sandbox)
    with TestClient(create_app(f), base_url="http://localhost:8765") as client:
        for body in ({"order": "x"}, {"order": [True]}, [1, 2], {}):
            res = client.post("/api/repos/repo/queue/order", json=body)
            assert res.status_code == 409, body
            assert "order" in res.json()["error"]
    assert f.queue_order == [] and saved_order(f) is None


async def test_queue_order_refused_before_the_queue_is_read(sandbox):
    sandbox.add_issue(21, "Queued 21")
    f = sandbox.factory()
    with TestClient(create_app(f), base_url="http://localhost:8765") as client:
        res = client.post("/api/repos/repo/queue/order", json={"order": [21]})
    assert res.status_code == 409 and "refresh" in res.json()["error"]
    assert saved_order(f) is None


async def test_queue_order_survives_a_restart(sandbox):
    f = await queued_factory(sandbox)
    f.set_queue_order([23, 21])
    again = sandbox.factory()
    assert again.queue_order == [23, 21]
    await again.refresh_issues()
    assert numbers(again) == [23, 21, 22] and again.snapshot()["queue_order"] == [23, 21]


async def test_queue_order_unreadable_file_uses_the_default(sandbox):
    sandbox.add_issue(21, "Queued 21")
    path = sandbox.repo / "factory" / "queue-order.json"
    path.write_text('["x"]')
    f = sandbox.factory()
    assert f.queue_order == []
    await f.refresh_issues()
    assert numbers(f) == [21] and path.read_text() == '["x"]'


async def test_queue_order_drains_in_saved_order(sandbox):
    sandbox.scenario(builder=[{"_sleep": 0.5, "_action": "commit"}])
    f = await queued_factory(sandbox)
    f.set_queue_order([23, 22])
    ticks = Ticks(f)
    f.set_auto(True)
    await ticks.wait()
    assert len(f.tasks) == 2  # concurrency 2
    assert sorted(j["issue"] for j in f.store.jobs.values()) == [22, 23]
    assert [j["issue"] for j in sorted(f.store.jobs.values(), key=lambda j: j["number"])] == [23, 22]
    assert f.store.by_issue(21) is None
    await settle(f, timeout=120)
    assert sorted((j["issue"], j["stage"]) for j in f.store.jobs.values()) == [
        (21, "approved"), (22, "approved"), (23, "approved")]
    await f.shutdown()


async def test_queue_order_dependency_still_waits(sandbox):
    sandbox.add_issue(40, "Needs 41", body="Depends on #41")
    sandbox.add_issue(41, "Prerequisite")
    f = sandbox.factory()
    await f.refresh_issues()
    f.set_queue_order([40, 41])
    assert numbers(f) == [40, 41]
    await f.watch_tick()
    await settle(f)
    assert [j["issue"] for j in f.store.jobs.values()] == [41]
    await f.refresh_issues()
    assert f.queue_order == [40]  # 41 left the queue when it got a job

    dep = f.store.by_issue(41)
    with sandbox.change_gh() as state:
        state["prs"][str(dep["pr"])]["state"] = "MERGED"
    await f.watch_tick()
    await settle(f)
    job = f.store.by_issue(40)
    assert job and job["stage"] == "approved", job and job.get("error")


async def test_queue_order_appends_new_issues_in_default_order(sandbox):
    f = await queued_factory(sandbox)
    f.set_queue_order([23, 21])
    sandbox.add_issue(24, "Queued 24")
    await f.refresh_issues()
    assert numbers(f) == [23, 21, 22, 24]


async def test_queue_order_prunes_issues_that_leave_the_queue(sandbox):
    f = await queued_factory(sandbox)
    f.set_queue_order([23, 21])
    await f.run_issue(23)
    await settle(f)
    await f.refresh_issues()
    assert f.queue_order == [21] and saved_order(f) == [21]
    sandbox.set_labels(21, ())
    await f.refresh_issues()
    assert f.queue_order == [] and saved_order(f) is None


async def test_queue_order_reset(sandbox):
    f = await queued_factory(sandbox)
    with TestClient(create_app(f), base_url="http://localhost:8765") as client:
        assert client.post("/api/repos/repo/queue/order", json={"order": [23, 21]}).status_code == 200
        assert saved_order(f) == [23, 21]
        res = client.post("/api/repos/repo/queue/order", json={"order": []})
    assert res.status_code == 200 and res.json()["queue_order"] == []
    assert [i["number"] for i in res.json()["issues"]] == [21, 22, 23] == numbers(f)
    assert saved_order(f) is None and f.queue_order == []


async def test_queue_order_is_per_repository(sandbox, tmp_path):
    from software_factory.factory import Factory
    from software_factory.github import GitHub
    f = await queued_factory(sandbox)
    other_repo = tmp_path / "other"
    sh(tmp_path, "git", "clone", "-q", str(sandbox.origin), str(other_repo))
    (other_repo / "factory" / "config.toml").write_text((sandbox.repo / "factory" / "config.toml").read_text())
    other = Factory(config_mod.load(other_repo), GitHub(other_repo, str(FAKE_BIN / "gh")))
    await other.refresh_issues()
    f.set_queue_order([23, 21])
    other.set_queue_order([22])
    assert saved_order(f) == [23, 21] and saved_order(other) == [22]
    assert f.snapshot()["queue_order"] == [23, 21] and other.snapshot()["queue_order"] == [22]
    assert numbers(f) == [23, 21, 22] and numbers(other) == [22, 21, 23]


# ---- intake puts a job on hold ----------------------------------------------------------------


def queue_entry(f, number: int) -> dict:
    return next(i for i in f.issues if i["number"] == number)


def intake_prompts(sandbox) -> list[str]:
    return [c["prompt"] for c in sandbox.calls() if c["role"] == "intake"]


async def held_behind_an_approved_job(sandbox, f) -> tuple[dict, dict]:
    """Issue 71 is built and approved; issue 70's intake then says WAIT for it. Returns (job 70, job 71)."""
    sandbox.add_issue(70, "Builds on the groundwork")
    sandbox.add_issue(71, "The groundwork")
    sandbox.scenario(intake=[{}, {"decision": "WAIT", "waits_for": [71], "why": "The code is only on #71's branch."},
                             {}])
    ground = await f.run_issue(71)
    await settle(f)
    assert ground["stage"] == "approved", ground.get("error")
    await f.refresh_issues()  # the page has the queue, as it would
    job = await f.run_issue(70)
    await settle(f)
    return job, ground


async def test_intake_wait_holds_the_job_until_what_it_builds_on_has_merged(sandbox):
    f = sandbox.factory()
    job, ground = await held_behind_an_approved_job(sandbox, f)

    # The factory declared the dependency on the issue itself, and nobody was asked anything.
    assert job["stage"] == "on-hold" and job["error"] is None and job["requires"] == [71]
    gh = sandbox.gh()
    assert gh["issues"]["70"]["body"] == "Please add it.\n\nDepends on #71\n"
    assert gh["issues"]["70"]["labels"] == ["factory"]
    comment = gh["issues"]["70"]["comments"][-1]["body"]
    assert "### Factory intake: WAIT" in comment and "- #71" in comment
    assert "added `Depends on #71` to this issue's description" in comment and "once #71 has merged" in comment
    assert not Path(job["worktree"]).exists() and [c["role"] for c in sandbox.calls()].count("spec-writer") == 1
    assert (f.job_dir(job) / "intake.md").read_text().startswith("DECISION: WAIT")
    # Intake was told which jobs are under way, so it could name the issue to wait for.
    assert "Unfinished jobs of this factory" not in intake_prompts(sandbox)[0]
    assert (f'- issue #71 "The groundwork": approved, PR #{ground["pr"]}, branch {ground["branch"]}'
            in intake_prompts(sandbox)[1])

    # Its issue is in the queue again, held by the dependency like any other declared one.
    entry = queue_entry(f, 70)
    assert entry["job"] is None and entry["held"] == job["id"] and entry["requires"] == [71]
    assert [b["kind"] for b in entry["blocked_by"]] == ["approved"]
    await f.watch_tick()
    await settle(f)
    assert job["stage"] == "on-hold" and len(intake_prompts(sandbox)) == 2
    assert queue_entry(f, 70)["held"] == job["id"] and len(f.store.jobs) == 2
    assert f.slots_used() == 0

    # Once the groundwork merges, the same job goes back to intake by itself and is built.
    await f.merge(ground["id"])
    await settle(f)
    assert ground["stage"] == "merged", ground.get("error")
    await f.watch_tick()
    await settle(f)
    assert job["stage"] == "approved", job.get("error")
    assert len(f.store.jobs) == 2 and len(intake_prompts(sandbox)) == 3
    assert (f.job_dir(job) / "intake-1.md").read_text().startswith("DECISION: WAIT")
    assert "> Depends on #71" in (f.job_dir(job) / "issue.md").read_text()
    # The factory's own edit of the description isn't an edit that un-approves the issue.
    assert not any("changed after labelling" in c["body"] for c in sandbox.gh()["issues"]["70"]["comments"])
    texts = [a["text"] for a in job["activity"]]
    assert "intake WAIT; on hold until #71 has merged; added `Depends on #71` to the issue" in texts
    assert "back to intake: what it was waiting for has merged" in texts


async def test_run_on_a_held_issue_builds_it_without_waiting(sandbox):
    f = sandbox.factory()
    job, ground = await held_behind_an_approved_job(sandbox, f)
    assert job["stage"] == "on-hold"

    assert (await f.run_issue(70))["id"] == job["id"]
    await settle(f)
    assert job["stage"] == "approved", job.get("error")
    assert ground["stage"] == "approved"
    assert "The operator started this job without waiting for #71. Don't decide WAIT again" in intake_prompts(sandbox)[2]
    # The line is already on the issue, so a second hold wouldn't add it twice.
    assert sandbox.gh()["issues"]["70"]["body"].count("Depends on #71") == 1


async def test_held_job_ends_when_its_issue_leaves_the_queue(sandbox):
    f = sandbox.factory()
    job, _ = await held_behind_an_approved_job(sandbox, f)
    sandbox.set_labels(70, [])
    await f.refresh_issues()
    assert job["stage"] == "rejected"
    assert "left the queue" in (f.job_dir(job) / "rejection.md").read_text()
    assert all(i["number"] != 70 for i in f.issues)


async def test_intake_wait_for_work_that_is_not_unmerged_decides_again_then_asks(sandbox):
    sandbox.add_issue(72, "Thinks it must wait")
    sandbox.add_issue(73, "Closed long ago", labels=())
    sandbox.close_issue(73)
    sandbox.scenario(intake=[{"decision": "WAIT", "waits_for": [73, 999, 72]}, {}])
    f = sandbox.factory()
    job = await f.run_issue(72)
    await settle(f)
    # A closed issue and a number that isn't an issue can't merge: intake is told so and decides again.
    assert job["stage"] == "approved", job.get("error")
    assert "Your last decision was WAIT for #73, #999, but none of that is unmerged work" in intake_prompts(sandbox)[1]
    gh = sandbox.gh()
    assert gh["issues"]["72"]["body"] == "Please add it." and "WAIT" not in gh["issues"]["72"]["comments"][0]["body"]
    assert (f.job_dir(job) / "intake-1.md").read_text().startswith("DECISION: WAIT")

    # An intake that keeps waiting for nothing is the one case that goes to a person.
    sandbox.add_issue(74, "Waits for ever")
    sandbox.scenario(intake=[{"decision": "WAIT", "waits_for": [73]}])
    stuck = await f.run_issue(74)
    await settle(f)
    assert stuck["stage"] == "needs-info", stuck.get("error")
    issue = sandbox.gh()["issues"]["74"]
    assert "factory:needs-info" in issue["labels"]
    assert issue["comments"][-1]["body"].startswith(f"{MARKER}\n### Factory intake: NEEDS-INFO\n\nIntake keeps deciding to wait for #73")
    # It is counted as its own kind of request, apart from intake's own questions.
    assert [(r["step"], r["stage"], r["cause"]) for r in stuck["requests"]] == [("intake", "needs-info", "wait-repeated")]
    sandbox.scenario(intake=[{}])
    await f.answer(stuck["id"], "Build it as it is.")
    await settle(f)
    assert stuck["stage"] == "approved", stuck.get("error")


def head(sandbox, ref: str = "HEAD") -> str:
    return sh(sandbox.repo, "git", "rev-parse", ref).strip()


def origin_main(sandbox) -> str:
    return sh(sandbox.origin, "git", "rev-parse", "main").strip()


async def test_intake_is_told_what_the_base_has_that_its_checkout_lacks(sandbox):
    # A clean checkout is brought up to date before intake reads it, so there is nothing to tell.
    new = sandbox.push_from_elsewhere("landed.txt", "merged on GitHub\n", "Add the groundwork (#99)")
    sandbox.add_issue(75, "Read with a clean checkout")
    sandbox.scenario(intake=[{"decision": "REJECT"}])
    f = sandbox.factory()
    await f.run_issue(75)
    await settle(f)
    assert "behind origin/main" not in intake_prompts(sandbox)[0]
    assert head(sandbox) == new and (sandbox.repo / "landed.txt").read_text() == "merged on GitHub\n"

    # A checkout the factory can't update (a change of the operator's is in the way): intake gets the list.
    sandbox.push_from_elsewhere("landed.txt", "changed again\n", "Change the groundwork (#100)")
    (sandbox.repo / "landed.txt").write_text("the operator's edit\n")
    notes, _ = f.bus.subscribe(lambda e: e["type"] == "notice")
    await f.refresh_issues()
    said = notices(notes)
    assert len(said) == 1 and "landed.txt" in said[0] and "1 commit behind" in said[0]
    await f.refresh_issues()
    assert notices(notes) == []  # said once
    assert head(sandbox) == new and (sandbox.repo / "landed.txt").read_text() == "the operator's edit\n"
    sandbox.add_issue(76, "Read with a stale checkout")
    await f.run_issue(76)
    await settle(f)
    prompt = intake_prompts(sandbox)[1]
    assert "Your working directory is 1 commit behind origin/main" in prompt
    assert prompt.count("Change the groundwork (#100)") == 1 and "Add the groundwork" not in prompt
    assert notices(notes) == []


async def test_a_refresh_fast_forwards_the_checkout_and_leaves_its_files_alone(sandbox):
    f = sandbox.factory()
    sandbox.push_from_elsewhere("first.txt", "1\n")
    await f.refresh_issues()
    assert head(sandbox) == origin_main(sandbox) and (sandbox.repo / "first.txt").read_text() == "1\n"

    # Uncommitted and untracked files the incoming commit doesn't touch stay as they are.
    (sandbox.repo / "README.md").write_text("my edit\n")
    (sandbox.repo / "notes.txt").write_text("scratch\n")
    sandbox.push_from_elsewhere("second.txt", "2\n")
    notes, _ = f.bus.subscribe(lambda e: e["type"] == "notice")
    await f.refresh_issues()
    assert head(sandbox) == origin_main(sandbox) and (sandbox.repo / "second.txt").exists()
    assert (sandbox.repo / "README.md").read_text() == "my edit\n"
    assert (sandbox.repo / "notes.txt").read_text() == "scratch\n"
    assert notices(notes) == []


async def test_a_refresh_leaves_local_commits_and_another_branch_alone(sandbox):
    f = sandbox.factory()
    notes, _ = f.bus.subscribe(lambda e: e["type"] == "notice")
    (sandbox.repo / "mine.txt").write_text("local\n")
    sh(sandbox.repo, "git", "add", "mine.txt")
    sh(sandbox.repo, "git", "commit", "-q", "-m", "local work")
    local = head(sandbox)
    sandbox.push_from_elsewhere("theirs.txt", "remote\n")
    await f.refresh_issues()
    await f.refresh_issues()
    assert head(sandbox, "main") == local and not (sandbox.repo / "theirs.txt").exists()
    said = notices(notes)
    assert len(said) == 1 and "commits that origin/main lacks" in said[0] and "1 commit behind" in said[0]

    # On another branch: main's ref is brought up to date; HEAD, its branch and the files are not touched.
    sh(sandbox.repo, "git", "reset", "-q", "--hard", "HEAD~1")
    sh(sandbox.repo, "git", "switch", "-q", "-c", "other")
    (sandbox.repo / "README.md").write_text("on other\n")
    before = head(sandbox)
    sandbox.push_from_elsewhere("more.txt", "more\n")
    await f.refresh_issues()
    assert sh(sandbox.repo, "git", "branch", "--show-current").strip() == "other" and head(sandbox) == before
    assert (sandbox.repo / "README.md").read_text() == "on other\n" and not (sandbox.repo / "more.txt").exists()
    assert head(sandbox, "refs/heads/main") == origin_main(sandbox)
    assert notices(notes) == []


async def test_an_unreachable_origin_is_no_error(sandbox):
    url = sh(sandbox.repo, "git", "remote", "get-url", "origin").strip()
    sandbox.push_from_elsewhere("theirs.txt", "remote\n")
    before = head(sandbox)
    sh(sandbox.repo, "git", "remote", "set-url", "origin", str(sandbox.repo.parent / "missing.git"))
    try:
        f = sandbox.factory()
        notes, _ = f.bus.subscribe(lambda e: e["type"] == "notice")
        await f.refresh_issues()
        sandbox.add_issue(77, "Offline")
        sandbox.scenario(intake=[{"decision": "REJECT"}])
        job = await f.run_issue(77)
        await settle(f)
        assert job["stage"] == "rejected" and not job.get("error")
        assert notices(notes) == [] and head(sandbox) == before
    finally:
        sh(sandbox.repo, "git", "remote", "set-url", "origin", url)


async def test_sync_checkout_off_only_fetches(sandbox):
    f = sandbox.factory(sync_checkout=False)
    before = head(sandbox)
    sandbox.push_from_elsewhere("landed.txt", "x\n", "Add the groundwork (#99)")
    await f.refresh_issues()
    assert head(sandbox) == before
    sandbox.add_issue(78, "Read with the setting off")
    sandbox.scenario(intake=[{"decision": "REJECT"}])
    await f.run_issue(78)
    await settle(f)
    assert head(sandbox) == before and not (sandbox.repo / "landed.txt").exists()
    prompt = intake_prompts(sandbox)[0]
    assert "Your working directory is 1 commit behind origin/main" in prompt and "Add the groundwork (#99)" in prompt


async def test_an_update_to_the_factory_s_own_code_asks_for_a_restart_once(sandbox):
    f = sandbox.factory()
    f.package_dir = sandbox.repo / "pkg"
    notes, _ = f.bus.subscribe(lambda e: e["type"] == "notice")
    sandbox.push_from_elsewhere("pkg/mod.py", "x = 1\n")
    await f.refresh_issues()
    said = notices(notes)
    assert len(said) == 1 and "Restart" in said[0]
    sandbox.push_from_elsewhere("other.txt", "o\n")
    await f.refresh_issues()
    sandbox.push_from_elsewhere("pkg/mod.py", "x = 2\n")
    await f.refresh_issues()
    assert notices(notes) == [] and head(sandbox) == origin_main(sandbox)


async def test_a_refresh_during_intake_updates_the_checkout_after_it(sandbox):
    f = sandbox.factory()
    before = head(sandbox)
    async with f._intake_checkout():  # an intake run is reading the checkout
        sandbox.push_from_elsewhere("theirs.txt", "remote\n")
        await asyncio.wait_for(f.refresh_issues(), 30)
        assert head(sandbox) == before and f._checkout_pending
    await settle(f)  # the pending update runs once the intake run is over
    assert head(sandbox) == origin_main(sandbox) and (sandbox.repo / "theirs.txt").exists()
