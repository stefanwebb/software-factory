# software-factory

An issue-driven software factory: a Python orchestrator (FastAPI) that runs
headless Claude Code agents through intake → spec → build → review → approve
→ merge and opens one PR per GitHub issue. The repo's lint and tests run as
the PR's checks on GitHub; approved jobs merge one at a time, and a merger
agent fixes a branch that conflicts or whose checks fail. This repo is also
built by the factory itself. Read `DESIGN.md` for how it works and why.

## Setup and checks

- Fresh checkout: `uv sync`
- Lint: `uv run ruff check src tests --select F,E9`
- Tests for what you changed: `uv run pytest -q tests/test_<area>.py`, or one test with `-k <name>`.
  The whole suite takes minutes (`uv run pytest -q`), so run it only for a wide change (shared helpers,
  `conftest.py`, the fake CLIs). Every pull request runs all of it on GitHub (`.github/workflows/ci.yml`):
  lint, and one job per group of tests, in parallel. `tests/conftest.py` (`GROUPS`) says which file is in
  which group, and `uv run pytest -q --group merge` runs one group. A new test file that isn't listed runs
  with `units`; a new group needs its own job in the workflow (a test checks that they match).
- Tests marked `@pytest.mark.extended` are slower edge cases: CI runs them on main, nightly and on request,
  not on pull requests. Mark a test that way only when a faster test covers the core of what it checks.
- Look at a UI change in a real page: `uv run python scripts/demo_server.py --port <your port>` serves the
  web UI on throwaway data (a scratch repo, the fake CLIs, its own `$FACTORY_HOME`). Then load
  `http://127.0.0.1:<port>/#/r/repo` (and `/graph`, `/pipeline`, `/usage`, `/tests`, `/feedback`,
  `#/settings`) in the headless browser your prompt gives you: take a screenshot and open it. The page keeps
  an event stream open, so `--dump-dom` never finishes on it: for its DOM and to interact (click a button,
  type, open a dialog), use `browser run`, e.g. `browser run goto <url> wait '<selector>' click '<selector>'
  screenshot $TMPDIR/after.png dom`. A phone-sized window (`--window-size=390,844`, also accepted by `run`)
  shows the phone layout. Stop the server when done.
- Run the UI: `uv run factory serve`. It returns once the server is up (and starts the menu bar icon on a Mac);
  stop both with `uv run factory stop`, or use `--foreground` to keep the server in the terminal until Ctrl-C.
  One server serves every repository on the machine's list
  (`factory repos`); started inside a repo, it adds that repo first. Don't point a second server at a
  repo another server is running jobs for: starting up marks its running jobs as interrupted. To check
  the UI, use `scripts/demo_server.py` instead.

## Layout

- `src/software_factory/factory.py`: the orchestrator and pipeline steps, the merge queue and the wait for
  a PR's checks
- `store.py`: `job.json` and the legal stage transitions
- `claude.py`: building and streaming the `claude -p` command; turning
  events into display items; usage
- `roles.py`: per-role tools, permission rules, JSON schemas, Markdown renderers
- `prompts/*.md`: the agent prompts (`_common.md` goes into every agent)
- `sandbox.py`: per-run `srt` sandbox profiles and environments for agents; local ports and the headless
  browser for the roles in `[sandbox] loopback`
- `pathrules.py`: protected, forbidden and escalate paths
- `machine.py`: what belongs to the machine, not a repo: the list of repositories and the server's settings
- `menubar.py`: the macOS menu bar icon that `factory serve` starts, a client of the server in its own process: the icon
  and menu worked out from the server's state, following its events, the actions (no PyObjC); `menubar_app.py`:
  its thin AppKit layer, the only module that imports PyObjC; `updates.py`: the icon's check for a newer factory
  commit on GitHub, and what its dialogs say; `selfupdate.py`: which kind of install is running, and installing an
  update from the menu (`uv tool upgrade`, or a checkout's fast-forward and `uv sync`)
- `hub.py`: one `Factory` per listed repository, on one event bus; `notify.py`: desktop notifications
- `deps.py`: `Depends on #N` declarations between queued issues, cycles, start order
- `followups.py`: agents' suggested follow-ups: recording, de-duplication, `follow-ups.md`, the filed issue's body and the new-issue link
- `budget.py`: what is left of GitHub's API limits, shared by every repository: slower polling near a limit, a
  pause at it. Anything polled is read with `GitHub._read`, which costs nothing while the answer is unchanged
- `gitops.py`, `github.py`, `costs.py`, `server.py`, `cli.py`, `verifications.py` (the Tests view's data)
- `.github/workflows/ci.yml`: this repo's checks. A job can't change it (`protected_paths`)
- `scripts/demo_server.py`: the web UI on throwaway data, for looking at a UI change
- `static/`: the vanilla-JS UI (no build step, no frameworks), installable as an app: `manifest.webmanifest`,
  `sw.js` (only ever serves `offline.html` when the server is down) and `icons/` (drawn by `scripts/make_icons.py`)
- `vscode/`: the VS Code extension that shows the board in an editor tab (plain CommonJS, no dependencies, no build
  step); `extension.js` is the only module that uses the `vscode` API, `lib/update.js` reads its build's fingerprint
  and runs `factory vscode` for its Update offer, and `tests/test_vscode.py` runs it under node with a stand-in
  `vscode` module. The wheel ships the folder as `software_factory/vscode_extension`
- `vsix.py`: locating the factory's copy of the VS Code extension, its fingerprint, and building and installing the
  `.vsix`, for `factory vscode`, `doctor` and `/api/ping`
- `templates/`: what `factory init` writes into a target repo (its config, and a starter CI workflow)
- `docs/`: the Mintlify documentation site (`cd docs && npx mint dev` to preview);
  update it when behaviour it describes changes
- `tests/`: pytest; end-to-end runs are in `test_pipeline.py` (intake to approval), `test_merge.py` (the
  merge step), `test_feedback.py`, `test_queue.py` and `test_followups.py`; `tests/fake_bin/{claude,gh}`
  simulate the CLIs (the fake `gh` also plays a PR's checks: see its docstring), and
  `conftest.py` builds a sandbox repo with a local bare `origin` and gives each test its own machine folder;
  `fake_bin/srt` records each sandbox profile and runs the command unsandboxed, and `fake_bin/notify` records
  desktop notifications instead of showing them; `fake_bin/tailscale` records its calls and plays connected,
  disconnected, already-serving or failing (`$FAKE_TAILSCALE`) for `factory serve --tailnet`; its `serve-pending`
  mode waits for Serve to be enabled (`<log>.enable`), `<log>.exit` makes a running `serve` exit, and
  `<log>.funnel` turns Funnel on in a started `serve`'s status; `fake_bin/uv` (`$FACTORY_UV`) records the menu bar
  icon's `uv` calls and installs nothing (`$FAKE_UV_FAIL` makes it fail); `fake_bin/menubar` (`$FACTORY_MENUBAR`, set
  for every test) stands in for the menu bar icon that `serve` starts: it records its starts and holds `menubar.lock`
  (`$FAKE_MENUBAR_FAIL` makes it fail, `$FAKE_MENUBAR_IGNORE_TERM` makes it ignore SIGTERM); `fake_bin/code` stands in
  for VS Code's `code`, recording each `--install-extension` call and the `.vsix`'s contents (`$FAKE_CODE_EXTENSIONS`
  unpacks it as VS Code would, `$FAKE_CODE_FAIL` makes it fail)

## Conventions

- Python 3.11+, standard library plus FastAPI/uvicorn only. Type hints,
  `from __future__ import annotations`, f-strings, line length about 120.
  Exception, approved by the operator: PyObjC (`pyobjc-framework-Cocoa`), a macOS-only dependency, imported only
  by `menubar_app.py`.
- Every GitHub call goes through `github.py` (bodies via stdin). Every git
  call that changes state goes through `gitops.py`. Agents never push:
  `roles.DENY` denies `git push` and `gh` in every permission mode.
- Stage changes go through `store.move`; add new transitions to `TRANSITIONS`.
- New behaviour gets a test. Pipeline behaviour is tested end to end with
  the fake CLIs, in the file for its area (see Layout). Extend the fakes'
  options (`fake_bin/claude`'s scenario, `fake_bin/gh`'s `ci` settings)
  instead of mocking internals.
- UI code builds DOM with `h()`/`fill()`; never `innerHTML` with data (issue
  titles are untrusted).
- Agent prompts are original text under MIT; don't paste text from other
  projects' prompts.
