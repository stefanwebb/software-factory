"""GitHub's API limits: conditional reads that cost nothing, slower polling near the limit, and pauses at it."""

from __future__ import annotations

import asyncio
import re
import time

import pytest
from fastapi.testclient import TestClient

from conftest import settle
from software_factory import budget as budget_mod
from software_factory.budget import BACKOFF, LOW_INTERVAL, LOW_POLL, MARGIN, MAX_BACKOFF, Budget, RateLimited, patient
from software_factory.hub import Hub
from software_factory.server import create_app
from test_queue import Ticks


def headers(left: int, reset: float, resource: str = "core") -> dict[str, str]:
    return {"x-ratelimit-limit": "5000", "x-ratelimit-remaining": str(left), "x-ratelimit-reset": str(int(reset)),
            "x-ratelimit-resource": resource}


class Clock:
    """A clock that moves only when someone sleeps on it."""

    def __init__(self, now: float = 1000.0):
        self.now, self.slept = now, []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


# ---- the budget --------------------------------------------------------------------------------------------------


def test_low_is_a_tenth_of_either_limit_until_it_resets():
    clock = Clock()
    b = Budget(clock)
    assert not b.low()
    b.seen(headers(500, 2000))
    assert not b.low()
    b.seen(headers(499, 2000, "graphql"))
    assert b.low()
    clock.now = 2000
    assert not b.low()  # a new hour: the old reading says nothing
    assert b.seen({}) is None and b.seen({"x-ratelimit-limit": "many"}) is None


def test_the_graphql_limit_is_asked_about_once_in_a_while():
    clock = Clock()
    b = Budget(clock)
    assert b.ask_due() and not b.ask_due()
    clock.now += budget_mod.READING_AGE
    assert b.ask_due()


async def test_a_refusal_pauses_until_the_reset_and_is_said_once():
    clock, said = Clock(), []
    b = Budget(clock, clock.sleep)
    b.on_pause = said.append
    assert b.refused(headers(0, 1100)) == 1100 + MARGIN
    clock.now += 5
    b.refused(headers(0, 1100))  # others were refused at the same time
    b.refused()
    assert said == [1100 + MARGIN] and b.left() == 100 and b.paused() == 5
    await b.wait()
    assert b.left() == 0 and b.paused() == 105 and max(clock.slept) <= budget_mod.WAKE
    clock.now += 50
    assert b.paused() == 105  # only pauses count
    b.refused({"retry-after": "30"})
    assert said[1:] == [clock.now + 30 + MARGIN]


def test_a_refusal_without_a_time_backs_off_until_a_call_works():
    clock = Clock()
    b = Budget(clock)
    waits = []
    for _ in range(6):
        b.refused(headers(4000, 2000, "graphql"))  # a secondary limit: plenty is left of the hourly one
        waits.append(b.left())
        clock.now += b.left()
    assert waits == [BACKOFF, 2 * BACKOFF, 4 * BACKOFF, 8 * BACKOFF, MAX_BACKOFF, MAX_BACKOFF]
    b.ok()
    b.refused()
    assert b.left() == BACKOFF


# ---- reading GitHub ----------------------------------------------------------------------------------------------


async def test_an_unchanged_answer_is_read_for_free_and_a_changed_one_is_read_again(sandbox):
    sandbox.add_issue(1, "One")
    gh = sandbox.factory().gh
    first = await gh.list_issues("factory")
    assert [(i["number"], i["title"], i["author"], i["labels"]) for i in first] == [
        (1, "One", {"login": "alice"}, [{"name": "factory"}])]
    assert "-H" not in sandbox.gh_calls()[-1]
    first[0]["title"] = "changed by the caller"
    assert (await gh.list_issues("factory"))[0]["title"] == "One"
    etag = sandbox.gh_calls()[-1][sandbox.gh_calls()[-1].index("-H") + 1]
    assert etag.startswith("If-None-Match: ")

    sandbox.add_issue(2, "Two", author=None)
    again = await gh.list_issues("factory")
    assert [(i["number"], i["author"]) for i in again] == [(2, None), (1, {"login": "alice"})]
    await gh.list_issues("factory")
    assert sandbox.gh_calls()[-1][-1] != etag


async def test_a_labelled_pull_request_is_not_a_queued_issue(sandbox):
    sandbox.add_issue(1, "One")
    n = sandbox.add_outside_pr("hand", "x.txt", "x\n", labels=["factory"])
    gh = sandbox.factory().gh
    assert [i["number"] for i in await gh.list_issues("factory")] == [1]
    assert await gh.open_prs() == {n}


async def test_a_full_page_is_followed_by_the_next_even_when_unchanged(sandbox):
    for n in range(1, 101):
        sandbox.add_issue(n, f"Issue {n}")
    gh = sandbox.factory().gh
    assert len(await gh.list_issues("factory")) == 100
    # An older issue gets the label: the first page stays exactly as it was.
    sandbox.add_issue(0, "Issue 0")
    assert [i["number"] for i in await gh.list_issues("factory")][-2:] == [1, 0]


async def test_a_failed_read_is_an_error_and_keeps_the_last_answer(sandbox):
    sandbox.add_issue(1, "One")
    gh = sandbox.factory().gh
    await gh.list_issues("factory")
    sandbox.set_queue_list_fails(True)
    with pytest.raises(Exception, match="queue list failed"):
        await gh.list_issues("factory")
    sandbox.set_queue_list_fails(False)
    assert len(await gh.list_issues("factory")) == 1


async def test_a_refresh_reads_open_prs_in_one_call(sandbox):
    f = sandbox.factory()
    jobs = []
    for n in (1, 2):
        sandbox.add_issue(n, f"Feature {n}")
        jobs.append(await f.run_issue(n))
        await settle(f)
    assert [j["stage"] for j in jobs] == ["approved", "approved"], [j.get("error") for j in jobs]
    before = len(sandbox.gh_calls())
    await f.refresh_issues()
    calls = [" ".join(c) for c in sandbox.gh_calls()[before:]]
    assert len([c for c in calls if "/pulls?" in c]) == 1 and not [c for c in calls if c.startswith("pr view")], calls

    with sandbox.change_gh() as state:
        state["prs"][str(jobs[0]["pr"])]["state"] = "MERGED"
        state["prs"][str(jobs[1]["pr"])]["state"] = "CLOSED"
    await f.refresh_issues()
    assert [j["stage"] for j in jobs] == ["merged", "rejected"]


# ---- near the limit, and at it -----------------------------------------------------------------------------------


def limit(sandbox, calls: int, **fields) -> None:
    with sandbox.change_gh() as state:
        state.update({"limited": calls, **fields})


def said(events) -> list[str]:
    out = []
    while not events.empty():
        event = events.get_nowait()
        if event["type"] == "notice":
            out.append(event["text"])
    return out


async def test_near_the_limit_checks_are_rarer_and_come_back(sandbox):
    f = sandbox.factory(watch={"interval": 0, "issues_interval": 7})
    ticks = Ticks(f)
    with sandbox.change_gh() as state:
        state["graphql_left"] = 400
    f.set_auto(True)
    await ticks.wait()
    assert ticks.slept == [LOW_INTERVAL]
    auto = f.snapshot()["auto"]
    assert (auto["slow"], auto["interval"], auto["issues_interval"]) == (True, LOW_INTERVAL, 0)
    assert f._poll_wait() == f.config.ci["poll"] * LOW_POLL

    f.gh.budget._asked = float("-inf")  # time to ask again
    with sandbox.change_gh() as state:
        state["graphql_left"] = 4999
    await ticks.next()
    assert ticks.slept[-1] == 7
    auto = f.snapshot()["auto"]
    assert (auto["slow"], auto["interval"], auto["issues_interval"]) == (False, 60, 7)
    assert f._poll_wait() == f.config.ci["poll"]
    await f.shutdown()


async def test_at_the_limit_checks_stop_until_it_resets(sandbox):
    sandbox.add_issue(1, "One")
    f = sandbox.factory(watch={"interval": 0})
    ticks = Ticks(f)
    clock = Clock(time.time())
    f.gh.budget.clock = clock
    reset = int(clock.now) + 20
    limit(sandbox, 1, limit_reset=reset)
    events, _ = f.bus.subscribe()
    f.set_auto(True)
    await ticks.wait()
    assert f.snapshot()["auto"]["paused_until"] == reset + MARGIN and not f.store.jobs
    notices = said(events)
    assert len(notices) == 1 and re.search(r"API limit .* wait until \d\d:\d\d:\d\d", notices[0]), notices

    calls = len(sandbox.gh_calls())
    assert 0 < ticks.slept[-1] <= budget_mod.WAKE
    assert await f.watch_tick() is False  # a job that ends asks for a check too
    assert len(sandbox.gh_calls()) == calls
    clock.now = reset + MARGIN
    await ticks.next()
    assert f.store.by_issue(1) and f.snapshot()["auto"]["paused_until"] is None and said(events) == []
    await settle(f)
    await f.shutdown()


async def test_a_click_is_told_about_the_limit_at_once(sandbox):
    sandbox.add_issue(1, "One")
    f = sandbox.factory()
    limit(sandbox, 1)
    with pytest.raises(RateLimited, match=r"GitHub's API limit is used up until \d\d:\d\d:\d\d; try again then"):
        await f.run_issue(1)
    assert f.blocked == {} and not f.store.jobs
    f.gh.budget.until = 0
    assert await f.run_issue(1)  # nothing is wrong with the issue
    await settle(f)


def test_the_server_answers_429_with_the_plain_message(sandbox):
    f = sandbox.factory()
    with TestClient(create_app(f), base_url="http://localhost:8765") as client:
        limit(sandbox, 1)
        r = client.post("/api/repos/repo/queue/refresh", json={})
        assert r.status_code == 429 and r.json()["error"].startswith("GitHub's API limit is used up until ")
        assert client.get("/api/repos/repo/state").json()["auto"]["paused_until"]


async def test_a_limit_while_checking_the_label_does_not_block_the_issue(sandbox):
    sandbox.add_issue(1, "One")
    f = sandbox.factory()
    history = f.gh.issue_history

    async def refused(*args):
        limit(sandbox, 1)
        return await history(*args)
    f.gh.issue_history = refused
    with pytest.raises(RateLimited):
        await f.run_issue(1)
    assert f.blocked == {}


async def test_a_job_waits_out_the_limit_and_goes_on(sandbox):
    sandbox.add_issue(1, "One")
    f = sandbox.factory()
    b = f.gh.budget
    clock = Clock(time.time())
    b.clock, b.sleep = clock, clock.sleep
    intake = f._intake

    async def limited_after(job):
        limit(sandbox, 2)  # GitHub refuses the step's next call, and the first one after the pause
        await intake(job)
    f._intake = limited_after
    job = await f.run_issue(1)
    assert patient.get() is False  # only the job's own task waits
    await settle(f)
    assert job["stage"] == "approved" and not job["error"], job.get("error")
    assert b.paused() >= 2 * BACKOFF and sandbox.gh()["limited"] == 0


async def test_a_pause_does_not_use_up_the_wait_for_checks(sandbox):
    f = sandbox.factory()
    clock = Clock()
    f.gh.budget.clock = clock
    started = f._poll_clock()
    f.gh.budget.refused(headers(0, clock.now + 3600))
    clock.now = f.gh.budget.until
    # Only the budget's clock moved here. On a real one the hour also passes on the monotonic clock, and cancels out.
    assert -3606 < f._poll_clock() - started < -3600


async def test_every_repository_shares_one_budget(sandbox):
    f, g = sandbox.factory(), sandbox.factory()
    hub = Hub.of(f, "one")
    hub.adopt("two", g)
    assert f.gh.budget is g.gh.budget is hub.budget
    events, _ = hub.bus.subscribe()
    f.gh.budget.refused()
    sent = []
    while not events.empty():
        sent.append(events.get_nowait())
    assert [(e["type"], e.get("repo")) for e in sent] == [("notice", None), ("auto", "one"), ("auto", "two")]
    assert all(e["auto"]["paused_until"] == hub.budget.until for e in sent[1:])
