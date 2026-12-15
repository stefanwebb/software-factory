"""Serve the web UI on throwaway data, to look at a UI change in a real page.

    uv run python scripts/demo_server.py --port 5100

Never start `factory serve` to check the UI: a second server on a repository
marks the first one's running jobs as interrupted. This script touches nothing
real. It builds a scratch repository with a local bare `origin`, runs a few
jobs through the pipeline with the test suite's fake `claude`, `gh` and `srt`
(tests/fake_bin), so the board has cards in several columns, and serves that.
Two jobs need a human: the approver escalated one (it offers Approve & merge)
and the builder was blocked on the other (it doesn't).
The base branch's own checks fail (`CI / tests`), and three approved jobs
start merging once the server is up: the first is held, waiting for the
base's checks, since its own checks fail only as the base's do; the second
waits for checks that stay pending for the whole session; the third waits for
its turn, and so does a pull request made outside the factory (`factory queue-pr`); another, which conflicts
with the base, waits on you. One job was paused during spec, so it waits before build, and once
the server is up another starts with a spec-writer that runs all session and
is asked to pause, so its card says it is pausing after spec.
Everything lives in a temporary folder (or --dir), and $FACTORY_HOME points
there too, so this machine's list of repositories and its settings are neither
read nor changed. Ctrl-C (or SIGTERM) stops it, and so does Shut down server… in #/settings, as Ctrl-C does.

The page is at http://127.0.0.1:<port>/ and the demo repository is `repo`:
its views are #/r/repo, #/r/repo/graph, #/r/repo/pipeline, #/r/repo/usage,
#/r/repo/tests and #/r/repo/feedback; #/settings is the machine's.

--issues-interval SECONDS sets the demo repository's [watch] issues_interval,
so the Auto-refresh stat shows both intervals once Auto-refresh is turned on.

--no-browser puts the builder and the UX and UI reviewers in the demo
repository's [sandbox] loopback, with a [sandbox] browser that doesn't exist,
so the board shows the warning that those roles have no headless browser.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import uvicorn  # noqa: E402

from conftest import FAKE_BIN, build_sandbox, settle  # noqa: E402
from software_factory.config import load  # noqa: E402
from software_factory.server import create_app  # noqa: E402

FOLLOW_UP = {"title": "Log how long each step took", "body": "Add it to costs.py, so slow steps show on the job."}


async def populate(sandbox, factory) -> None:
    """One job in each of the states a human sees (two that need a human: the approver's escalation and a blocked
    builder), three approved jobs to merge, one that intake put on hold, one
    paused before build, and three issues in the queue."""
    sandbox.scenario(intake=[{"decision": "NEEDS-INFO", "questions": ["Which file should it go in?"]}])
    sandbox.add_issue(1, "Add an export button")
    await factory.run_issue(1)
    await settle(factory)

    sandbox.scenario(intake=[{"risk": "medium", "surfaces": ["ui"]}], builder=[{"follow_ups": [FOLLOW_UP]}],
                     approver=[{"decision": "ESCALATE", "for_human": "Check the new page in a browser."}])
    sandbox.add_issue(2, "Add a settings page")
    await factory.run_issue(2)
    await settle(factory)

    sandbox.scenario(builder=[{"status": "BLOCKED", "blocked": "The spec asks for two export formats; which one?",
                               "_action": "none"}])
    sandbox.add_issue(14, "Export reports as PDF")
    await factory.run_issue(14)  # needs a human, but not from the approve step: no Approve & merge
    await settle(factory)

    sandbox.scenario(**{"reviewer-code": [{"verdict": "CHANGES", "findings": [
        {"location": "feature.txt:1", "problem": "Say what the feature does."}]}, {"verdict": "PASS"}]})
    sandbox.add_issue(3, "Fix the date format in reports")
    await factory.run_issue(3)
    await settle(factory)

    sandbox.scenario()
    sandbox.add_issue(4, "Tidy the README")
    job = await factory.run_issue(4)
    await settle(factory)
    await factory.merge(job["id"])
    await settle(factory)

    for number, title in ((8, "Add CSV export"), (9, "Show totals per repository")):
        sandbox.add_issue(number, title)
        await factory.run_issue(number)
    await settle(factory)
    sandbox.add_issue(11, "Check the import file's columns")
    await factory.run_issue(11)
    await settle(factory)

    sandbox.scenario(intake=[{"decision": "WAIT", "waits_for": [3], "why": "It changes the report code of #3."}])
    sandbox.add_issue(10, "Add a time zone to report dates")
    await factory.refresh_issues()
    await factory.run_issue(10)  # intake puts it on hold behind #3, which is approved but not merged
    await settle(factory)

    sandbox.scenario(**{"spec-writer": [{"_sleep": 1}, {}]})
    sandbox.add_issue(12, "Add a print stylesheet")
    job = await factory.run_issue(12)
    await spec_running(job)
    factory.pause(job["id"])  # spec finishes, then the job waits before build
    await settle(factory)

    sandbox.scenario()
    sandbox.add_issue(5, "Add dark mode")
    sandbox.add_issue(6, "Remember the theme", body="Depends on #5\n\nKeep the choice between visits.")
    sandbox.add_issue(7, "Speed up the first load")
    await factory.refresh_issues()


async def spec_running(job: dict) -> None:
    while not any(r["agent"] == "spec-writer" and r["status"] == "running" for r in job["runs"]):
        await asyncio.sleep(0.05)


def merge_on_start(app, sandbox, factory, held: str, job_ids: list[str]) -> None:
    """Once the server is up, start a job whose spec-writer runs all session and ask it to pause, then merge `held`
    until the base's failing checks hold it, then these approved jobs, in order, with checks that stay pending. They
    can't be started before the server: the merge queue lives in memory, and the server's startup marks a running
    job as interrupted."""
    serve = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        async with serve(app) as state:
            sandbox.scenario(**{"spec-writer": [{"_sleep": 10**6}]})
            sandbox.add_issue(13, "Add keyboard shortcuts")
            pausing = await factory.run_issue(13)
            await spec_running(pausing)
            factory.pause(pausing["id"])
            # A pull request made outside the factory and queued with `factory queue-pr` that conflicts with the
            # base: it is taken out of the queue and waits on you.
            clash = sandbox.add_outside_pr("hand-made-notes", "notes.txt", "mine\n")
            sandbox.advance_base("notes.txt", "theirs\n")
            await factory.queue_outside(clash)
            while factory.outside_status(clash)["status"] != "needs-you":
                await asyncio.sleep(0.05)
            await factory.merge(held)
            while held not in factory.merge_held and held in factory.tasks:
                await asyncio.sleep(0.1)
            # The checks of the next job to merge stay pending all session, so the Merging column keeps every card.
            sandbox.set_ci(ci_pending=10**9)
            for job_id in sorted(job_ids):
                await factory.merge(job_id)
            # And one that waits for its turn behind the jobs.
            await factory.queue_outside(sandbox.add_outside_pr("docs-typo", "TYPO.md", "fixed\n"))
            yield state

    app.router.lifespan_context = lifespan


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=5100, help="the port to serve on (default 5100)")
    parser.add_argument("--dir", type=Path, help="where to build the scratch data (default: a temporary folder)")
    parser.add_argument("--empty", action="store_true", help="serve the scratch repository with no jobs or issues")
    parser.add_argument("--issues-interval", type=int, default=0, metavar="SECONDS",
                        help="[watch] issues_interval for the served repository (default 0: no quick checks)")
    parser.add_argument("--no-browser", action="store_true",
                        help="give the served repository [sandbox] loopback roles but no headless browser")
    args = parser.parse_args()

    folder = (args.dir or Path(tempfile.mkdtemp(prefix="factory-demo-"))).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    if any(folder.iterdir()):
        parser.error(f"{folder} isn't empty")
    home = folder / "factory-home"
    home.mkdir()
    (home / "config.toml").write_text(f"[server]\nport = {args.port}\n")
    os.environ.update(FACTORY_HOME=str(home), FACTORY_NOTIFY=str(FAKE_BIN / "notify"),
                      FAKE_NOTIFY_LOG=str(folder / "notifications.jsonl"), FACTORY_MENUBAR=str(FAKE_BIN / "menubar"),
                      FAKE_MENUBAR_LOG=str(folder / "menubar.jsonl"))
    sandbox = build_sandbox(folder, os.environ.__setitem__)
    served = {"watch": {"interval": 0, "issues_interval": args.issues_interval}} if args.issues_interval else {}
    if args.no_browser:
        served["sandbox"] = {**load(sandbox.repo).data.get("sandbox", {}),
                             "loopback": ["builder", "reviewer-ux", "reviewer-ui"], "browser": str(folder / "no-browser")}
    factory = sandbox.factory(**served)
    if not args.empty:
        asyncio.run(populate(sandbox, factory))
        factory = sandbox.factory(**served)  # a fresh one for the server's own event loop
        # The base's own tests fail, and so does every PR's `CI / tests` that has that base merged in.
        sandbox.set_base_ci({"*": {"lint": "pass", "tests": "fail"}}, ci_from_base=True)
        asyncio.run(factory.refresh_issues())  # so the queue and the base's checks show without a click on Refresh
        factory.config.data["ci"] = {**factory.config.data.get("ci", {}), "timeout": 24 * 3600, "poll": 1}
    print(f"factory demo: http://127.0.0.1:{args.port}/#/r/repo  (data in {folder})", flush=True)
    app = create_app(factory)
    if not args.empty:
        merge_on_start(app, sandbox, factory, factory.store.by_issue(11)["id"],
                       [job["id"] for job in factory.store.jobs.values() if job["issue"] in (8, 9)])
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning",
                timeout_graceful_shutdown=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
