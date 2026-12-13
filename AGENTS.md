# software-factory

An issue-driven software factory: a Python orchestrator (FastAPI) that runs
headless Claude Code agents through intake → spec → build → gate → review →
approve and opens one PR per GitHub issue. This repo is also built by the
factory itself. Read `DESIGN.md` for how it works and why.

## Setup and checks

- Fresh checkout: `uv sync`
- All checks (what the gate runs): `bash factory/checks.sh`
  - `uv run ruff check src tests --select F,E9`
  - `uv run pytest -q`
- Hostile-input tests (skipped by default; run before a release):
  `uv run pytest -q --hostile tests/test_hostile.py`
- Run the UI: `uv run factory serve`. One server serves every repository on the machine's list
  (`factory repos`); started inside a repo, it adds that repo first. Don't point a second server at a
  repo another server is running jobs for: starting up marks its running jobs as interrupted.

## Layout

- `src/software_factory/factory.py`: the orchestrator and pipeline steps
- `store.py`: `job.json` and the legal stage transitions
- `claude.py`: building and streaming the `claude -p` command; turning
  events into display items; usage
- `roles.py`: per-role tools, permission rules, JSON schemas, Markdown renderers
- `prompts/*.md`: the agent prompts (`_common.md` goes into every agent)
- `sandbox.py`: per-run `srt` sandbox profiles and environments for agents and the gate
- `machine.py`: what belongs to the machine, not a repo: the list of repositories and the server's settings
- `hub.py`: one `Factory` per listed repository, on one event bus; `notify.py`: desktop notifications
- `deps.py`: `Depends on #N` declarations between queued issues, cycles, start order
- `followups.py`: agents' suggested follow-ups: recording, de-duplication, `follow-ups.md`, the new-issue link
- `gate.py`, `gitops.py`, `github.py`, `costs.py`, `server.py`, `cli.py`
- `static/`: the vanilla-JS UI (no build step, no frameworks), installable as an app: `manifest.webmanifest`,
  `sw.js` (only ever serves `offline.html` when the server is down) and `icons/` (drawn by `scripts/make_icons.py`)
- `templates/`: what `factory init` writes into a target repo
- `docs/`: the Mintlify documentation site (`cd docs && npx mint dev` to preview);
  update it when behaviour it describes changes
- `tests/`: pytest; `tests/fake_bin/{claude,gh}` simulate the CLIs, and
  `conftest.py` builds a sandbox repo with a local bare `origin` and gives each test its own machine folder;
  `fake_bin/srt` records each sandbox profile and runs the command unsandboxed, and `fake_bin/notify` records
  desktop notifications instead of showing them; `fake_bin/tailscale` records its calls and plays connected,
  disconnected, already-serving or failing (`$FAKE_TAILSCALE`) for `factory serve --tailnet`

## Conventions

- Python 3.11+, standard library plus FastAPI/uvicorn only. Type hints,
  `from __future__ import annotations`, f-strings, line length about 120.
- Every GitHub call goes through `github.py` (bodies via stdin). Every git
  call that changes state goes through `gitops.py`. Agents never push:
  `roles.DENY` denies `git push` and `gh` in every permission mode.
- Stage changes go through `store.move`; add new transitions to `TRANSITIONS`.
- New behaviour gets a test. Pipeline behaviour is tested end to end in
  `tests/test_pipeline.py` with the fake CLIs. Extend `fake_bin/claude`'s
  scenario options instead of mocking internals.
- UI code builds DOM with `h()`/`fill()`; never `innerHTML` with data (issue
  titles are untrusted).
- Agent prompts are original text under MIT; don't paste text from other
  projects' prompts.
