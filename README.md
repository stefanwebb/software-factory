# <img src="docs/favicon.svg" alt="" width="36" height="36" align="absmiddle"> software-factory

An issue-driven software factory for any GitHub repository. Label an issue
`factory`, turn on **Auto-refresh** in the web UI, and a pipeline of headless
Claude Code agents decides whether the issue is worth building, writes a
spec, builds it in its own git worktree, reviews it, and opens a pull request
that closes the issue. Your lint and tests run as the pull request's checks on
GitHub, and the factory merges a PR only after they pass. Every PR description
carries a live table of the job's token usage and API-equivalent spend.

The orchestrator is plain Python: a FastAPI server that runs the pipeline as a
state machine and starts one `claude -p` process per agent step. You watch
every session stream live in the browser.

```
issues labelled `factory`
        │
        ▼
intake ─────── WAIT       → builds on unmerged work: on hold until that has merged
        │      NEEDS-INFO → last resort: asks the author on the issue, waits for a reply
        │      REJECT     → says why on the issue, removes the label, closes it as not planned
        ▼ ACCEPT, maybe rescoped; settles open questions itself and records them as
        │ assumptions; rates risk + surfaces → picks reviewers
spec-writer → spec.md
        ▼
builder → commits in .worktrees/<job>; the orchestrator pushes and opens a draft PR
        ▼            ▲  (each round starts with the latest base merged into the branch)
reviewers ─ CHANGES ─┘  code (+ ux & ui for UI changes, + security), in parallel,
        ▼ all PASS      while GitHub runs the PR's checks
approver ── APPROVE  → PR ready + labelled factory:approved (or auto-merge)
        │   ESCALATE → PR ready, question posted, labelled factory:needs-human
        ▼ you press Merge (or auto-merge)
merge → one PR at a time: the latest base merged in, the PR's checks passed, then merged;
        a merger agent fixes a conflict or a failing check
```

## Requirements

- Python 3.11+ and [uv](https://docs.astral.sh/uv/) (or pip)
- [Claude Code](https://code.claude.com) logged in (`claude --version`)
- An authenticated [`gh`](https://cli.github.com/) that can push to the repo
  and manage its labels
- A repo whose default branch exists on `origin`
- For the sandbox (on by default): Node and Anthropic's sandbox runtime,
  `npm install -g @anthropic-ai/sandbox-runtime` (on Linux also `bubblewrap`,
  `socat` and `ripgrep`)

## Install into a project

```bash
cd your-project
uv tool install git+https://github.com/stefanwebb/software-factory   # or: uv add --dev ...
factory init            # writes factory/config.toml, a starter .github/workflows/ci.yml, labels, .gitignore
git add factory .github/workflows .gitignore && git commit -m "Add the software factory" && git push
claude setup-token      # once: a login token for the sandboxed agents
factory token           # paste it; saved to ~/.software-factory/oauth-token (0600)
factory doctor          # prerequisites, plus a self-test of the sandbox
factory serve --open    # http://localhost:8765, in the background; `factory stop` stops it
```

There is one server per machine. `factory init` puts the repository on its
list, and every repository on the list shows up in the same page, which you
can install as a desktop app. It notifies you when a job needs you.

On a Mac, `factory serve` also adds an icon to the menu bar that shows whether the server is up, how many jobs are
running and whether one needs you; its **Quit Factory** stops the server and the icon. It also checks GitHub for a newer commit of the factory, at start and when it
connects to a server, and its menu shows **Update to `<hash>`…** when there is one, or **Check for updates…**.
On a `uv tool` install like the one below, or a checkout of `main`, it installs the update after you confirm and
restarts a running server in the background, and restarts itself. It needs the `menubar` extra:

```bash
uv tool install --reinstall 'software-factory[menubar] @ git+https://github.com/stefanwebb/software-factory'
```

`factory init` guesses your checks from `pyproject.toml`, `package.json`,
`Cargo.toml`, `go.mod` or a `Makefile` and writes them into a starter GitHub
Actions workflow, `.github/workflows/ci.yml`. A repository that already has a
workflow keeps its own. Edit the workflow until it runs your real lint,
typecheck, test and build commands on every pull request: the factory merges a
PR only after its checks pass. Then label an issue `factory` and turn on
**Auto-refresh**.

`factory init --agents` also copies the agent prompts into `factory/agents/`
so you can tailor them (say, what the security reviewer should watch for in
your stack). A project's copy overrides the packaged default, prompt by
prompt.

## Commands

```
factory init [--agents] [--force] [--no-labels]   set up the current repo
factory serve [--port N] [--open] [--tailnet]     this machine's one server, its web UI and menu bar icon
              [--foreground] [--no-menubar]       (in the background unless --foreground)
factory stop [--yes]                              stop the server and the menu bar icon
factory add [PATH] | remove NAME | repos          the repositories that server serves
factory menubar                                   only the macOS menu bar icon with the factory's state
factory status                                    jobs, stages, tokens and cost
factory queue-pr N [--wait] [--remove]            merge a PR made outside the factory in its merge queue
factory doctor                                    check claude, gh, origin, config, PR checks, sandbox
factory token                                     save the agents' login token (stdin or prompt)
```

## The web UI

- **Auto-refresh**, one toggle per repository, checks the queue on a timer
  and whenever a job frees a slot, and starts open `factory` issues,
  `concurrency` jobs at a time. While it is off, nothing new starts by
  itself; jobs under way run to their end. Each queued issue also has its own
  **Run** button.
- **Live** shows every run of the selected job: intake, spec writer, each
  build round, every reviewer, the approver, each wait for the PR's checks
  and any merger run. Click one to stream its
  output: assistant text, tool calls and results, the structured verdict,
  denied permissions, and the final cost line. "Follow latest" jumps to each
  new run.
- **Files** shows what each step wrote: `intake.md`, `spec.md`, `build.md`,
  `round-N/review-*.md`, `decision.md`, `round-N/ci-*.md`.
- **Usage** breaks tokens and cost down per run and model.
- **Actions** appear when a job waits on you: answer intake's questions,
  send feedback to the builder for another round, reject the job, or
  cancel/resume a running one.

Intake is built not to wait for you. Where an issue leaves a choice open, it
picks the safer, smaller reading and records it as an assumption in
`intake.md` and on the issue; overrule one with feedback on the job or its
PR. When an issue builds on another issue's unmerged work, intake puts the
job on hold: the factory adds `Depends on #N` to the issue, shows it in the
queue again, and restarts the job once #N has merged. **Run** on the issue
starts it without waiting.

You approve by merging. Press **Merge PR** on an approved job and the factory
puts it in the merge queue: one PR at a time, it merges the latest base into
the branch, waits for the PR's checks and merges. The board's **Merging**
column shows what is merging now and what waits behind it. A merger agent fixes a
conflict or a failing check, and what it can't fix comes back to you. Or merge
the PR on GitHub yourself: the factory notices on the next queue refresh and
marks the job merged; closing the PR without merging rejects the job. You can also give feedback on the PR itself: comments,
reviews and inline comments from your own `gh` login start another round on
the next refresh, and the factory replies on the PR once it's pushed.

To see the board in a VS Code editor tab, and start the server from there, install the
VS Code extension with `factory vscode` (see [`vscode/`](vscode/README.md)).

## Configuration

`factory/config.toml` (all keys optional; defaults shown in the file `init` writes):

| Key | Default | |
|---|---|---|
| `concurrency` | 2 | jobs running at once |
| `max_rounds` | 3 | build → review rounds before a human is asked |
| `base_branch` | detected | branch jobs start from and PRs target |
| `sync_checkout` | `true` | fast-forward your checkout's base branch to origin's after a merge, on refresh and before intake (never anything else) |
| `merge_method` | `squash` | how the merge step merges |
| `auto_merge` | `false` | send APPROVEd PRs to the merge step without waiting for you |
| `protected_paths` | config, agents, MCP servers | files no job may modify or delete |
| `forbidden_paths` | `.claude/`, `.github/workflows/*` | files no job may add, modify, delete or rename |
| `[ci] required` | `true` | merge only after every check on the PR's head commit has passed; a PR with no checks goes to a human |
| `[ci] timeout` | 1800 | seconds to wait for the checks before a human is asked (also `poll`, `none_after`, `settle`) |
| `[ci] wait_for` | `[]` | check names that must have reported before a pass counts, e.g. `"CI / checks"`; name yours when other apps post checks on your PRs |
| `[merge] fix_attempts` | 2 | merger agent attempts per merge at a conflict or failing checks; 0 turns the merger off |
| `[models]` | fable / opus | model per fixed role (intake, spec-writer, builder, approver, merger) |
| `[routing]`, `[surface_reviewers]` | | reviewers and their models by risk and surface |
| `[budget]` | none | per-role `--max-budget-usd` cap |
| `[fallback_models]` | `intake = ["opus"]` | per-role models to fall back to, in order, passed as `--fallback-model` |
| `[permissions] mode` | `auto` | `auto` (classifier) or `dontAsk` (strict allowlist) |
| `[permissions] builder_bash` | `[]` | extra Bash patterns pre-approved for the builder and the merger, e.g. `"npm *"` |
| `[permissions] extra_tools` | `[]` | extra rules pre-approved for every agent, for tools it already has, e.g. `"Bash(make *)"` |
| `[permissions] deny` | `[]` | extra rules denied for every agent |
| `[mcp] config` | none | MCP servers file for agents (`.mcp.json` format), read from the main checkout |
| `[mcp.tools]` | none | MCP tools per role, e.g. `builder = ["mcp__context7"]`; listed tools are pre-approved |
| `[sandbox] enabled` | `true` | run agents inside `srt` |
| `[sandbox] allowed_domains` | PyPI, npm | hosts reachable besides Anthropic's API |
| `[sandbox] read`, `write` | toolchains, caches | home-folder paths sandboxed processes may read / write |
| `[sandbox] env` | `[]` | environment variables passed through; all others are dropped |
| `[sandbox] loopback` | `[]` | roles that may bind local ports and connect to this machine's loopback (a dev server, a headless browser); see Safety |
| `[sandbox] browser` | Playwright's, if installed | the headless Chromium those roles get |
| `[sandbox] python` | the factory's own | the Python 3.8+ that `browser run` uses; not in or directly in the home folder |
| `[sandbox] unix_sockets` | `[]` | Unix socket paths every role may connect to |

## Cost

Each `claude -p` run reports per-model tokens and `costUSD` in its final
event; the factory records them per run and keeps a table in the PR
description up to date after every step. That's Claude Code's API list-price
figure: on a subscription it measures usage, not your bill. Runs that are
cancelled or crash before finishing report tokens without a price.

## Safety

- Only issues labelled `factory` run; labels need triage or write access.
- Issue text reaches agents only as quoted data in `issue.md`, never in a
  prompt; only comments by the issue author and the operator are included.
- Agents run headless with `--permission-mode auto` by default: Claude Code's
  classifier approves or denies each action that isn't pre-approved, and
  denials show on the run in the UI. Set `[permissions] mode = "dontAsk"`
  for a strict allowlist instead. Intake, spec writer, reviewers and approver
  have no Edit/Write tools. `git push` and `gh` are denied for every agent in
  either mode: the orchestrator does those.
- Agents run inside Anthropic's sandbox runtime. They can't read your home
  folder beyond the repo and toolchains. The builder and the merger write
  only the job's worktree and the git objects they commit, and other agents
  write nothing. The network reaches only Anthropic's API and package
  registries (no GitHub). Each gets a clean environment and its own Claude
  config in the job folder. A branch whose commits contain the agents' token
  is never pushed. Without `srt` or the token, the factory refuses to run
  agents rather than run them unsandboxed.
- `[sandbox] loopback` is off by default. A role listed there can bind local
  ports and reach every service listening on this machine's loopback, not
  just its own dev server. That includes the factory's own server, whose API
  accepts writes from loopback, so an agent in such a role could start, merge
  or reject jobs or change settings. It can't be narrowed to one port. Read
  `docs/security/sandbox.mdx` before turning it on.
- Agents get only the MCP servers in `[mcp] config`, and only the roles and
  tools `[mcp.tools]` names. `--strict-mcp-config` is always passed, so a
  `.mcp.json` committed on a branch, or your own MCP setup, never loads.
  Local servers run inside the agent's sandbox. A remote server's host is
  opened only for the roles that use it.
- Your lint and tests run as the pull request's checks on GitHub, and the
  factory merges a PR only after every check on the commit it is about to
  merge has passed. It won't push a branch that touches `protected_paths`
  or `forbidden_paths`. The workflows are forbidden paths, so a branch can't
  add or change the workflows it's judged by. Reviewers and the approver take repo
  guidance from the base, and no agent loads project or local Claude Code
  settings.
- The server binds to localhost and refuses cross-origin or non-JSON writes.

See [DESIGN.md](DESIGN.md) for how it works and why, and the full documentation in
[`docs/`](docs/) (a Mintlify site: `cd docs && npx mint dev`).

## Development

```bash
uv sync
uv run ruff check src tests --select F,E9
uv run pytest -q                 # everything: the whole pipeline against fake claude/gh CLIs and a local git origin
uv run pytest -q --group merge   # one group; CI runs each group as its own job (.github/workflows/ci.yml)
```

## License

MIT. The pipeline design is inspired by
[ZazenCodes' software factory v2](https://github.com/zazencodes/zazencodes-season-3/tree/main/src/software-factory-claude-code-v2);
the code and prompts here are written independently.
