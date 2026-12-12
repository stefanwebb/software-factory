# software-factory

An issue-driven software factory for any GitHub repository. Label an issue
`factory`, press **Run queue** in the web UI, and a pipeline of headless
Claude Code agents decides whether the issue is worth building, writes a
spec, builds it in its own git worktree, runs your checks, reviews it, and
opens a pull request that closes the issue. Every PR description carries a
live table of the job's token usage and API-equivalent spend.

The orchestrator is plain Python: a FastAPI server that runs the pipeline as a
state machine and starts one `claude -p` process per agent step. You watch
every session stream live in the browser.

```
issues labelled `factory`
        │
        ▼
intake ─────── NEEDS-INFO → asks the author on the issue, waits for a reply
        │      REJECT     → says why on the issue, removes the label
        ▼ ACCEPT, maybe rescoped; rates risk + surfaces → picks reviewers
spec-writer → spec.md
        ▼
builder → commits in .worktrees/<job>; the orchestrator pushes and opens a draft PR
        ▼            ▲
gate ──── FAIL ──────┤  your factory/checks.sh, plus protected and forbidden path checks
        ▼ PASS       │
reviewers ─ CHANGES ─┘  code (+ ux & ui for UI changes, + security), in parallel
        ▼ all PASS
approver ── APPROVE  → PR ready + labelled factory:approved (or auto-merge)
         └─ ESCALATE → PR ready, question posted, labelled factory:needs-human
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
factory init            # writes factory/config.toml, factory/checks.sh, labels, .gitignore
bash factory/checks.sh  # must pass on your default branch
git add factory .gitignore && git commit -m "Add the software factory" && git push
claude setup-token      # once: a login token for the sandboxed agents
factory token           # paste it; saved to ~/.software-factory/oauth-token (0600)
factory doctor          # prerequisites, plus a self-test of the sandbox
factory serve --open    # http://localhost:8765
```

There is one server per machine. `factory init` puts the repository on its
list, and every repository on the list shows up in the same page, which you
can install as a desktop app. It notifies you when a job needs you.

`factory init` guesses your checks from `pyproject.toml`, `package.json`,
`Cargo.toml`, `go.mod` or a `Makefile`. Edit `factory/checks.sh` until it runs
your real lint, typecheck, test and build commands and exits non-zero on any
failure. Then label an issue `factory` and press **Run queue**.

`factory init --agents` also copies the agent prompts into `factory/agents/`
so you can tailor them (say, what the security reviewer should watch for in
your stack). A project's copy overrides the packaged default, prompt by
prompt.

## Commands

```
factory init [--agents] [--force] [--no-labels]   set up the current repo
factory serve [--port N] [--open]                 this machine's one server and its web UI
factory add [PATH] | remove NAME | repos          the repositories that server serves
factory status                                    jobs, stages, tokens and cost
factory doctor [--checks]                         check claude, gh, origin, config, sandbox
factory token                                     save the agents' login token (stdin or prompt)
```

## The web UI

- **Run queue** drains every open `factory` issue, `concurrency` jobs at a
  time, and resumes jobs that were interrupted. Each queued issue also has
  its own **Run** button.
- **Live** shows every run of the selected job: intake, spec writer, each
  build round, gate, every reviewer, the approver. Click one to stream its
  output: assistant text, tool calls and results, the structured verdict,
  denied permissions, and the final cost line. "Follow latest" jumps to each
  new run.
- **Files** shows what each step wrote: `intake.md`, `spec.md`, `build.md`,
  `round-N/checks.md`, `round-N/review-*.md`, `decision.md`.
- **Usage** breaks tokens and cost down per run and model.
- **Actions** appear when a job waits on you: answer intake's questions,
  send feedback to the builder for another round, reject the job, or
  cancel/resume a running one.

You approve by merging the PR on GitHub. The factory notices on the next
queue refresh and marks the job merged; closing the PR without merging
rejects the job. You can also give feedback on the PR itself: comments,
reviews and inline comments from your own `gh` login start another round on
the next refresh, and the factory replies on the PR once it's pushed.

## Configuration

`factory/config.toml` (all keys optional; defaults shown in the file `init` writes):

| Key | Default | |
|---|---|---|
| `concurrency` | 2 | jobs running at once |
| `max_rounds` | 3 | build → gate → review rounds before a human is asked |
| `base_branch` | detected | branch jobs start from and PRs target |
| `merge_method` | `squash` | for auto-merge |
| `auto_merge` | `false` | merge APPROVEd PRs (after syncing and re-gating) |
| `protected_paths` | checks, config, agents | files no job may modify |
| `forbidden_paths` | `.claude/` | files no job may add, modify, delete or rename |
| `[models]` | fable / opus | model per fixed role |
| `[routing]`, `[surface_reviewers]` | | reviewers and their models by risk and surface |
| `[budget]` | none | per-role `--max-budget-usd` cap |
| `[permissions] mode` | `auto` | `auto` (classifier) or `dontAsk` (strict allowlist) |
| `[permissions] builder_bash` | `[]` | extra Bash patterns pre-approved for the builder, e.g. `"npm *"` |
| `[permissions] extra_tools` | `[]` | extra rules pre-approved for every agent, for tools it already has, e.g. `"Bash(make *)"` |
| `[permissions] deny` | `[]` | extra rules denied for every agent |
| `[mcp] config` | none | MCP servers file for agents (`.mcp.json` format), read from the main checkout |
| `[mcp.tools]` | none | MCP tools per role, e.g. `builder = ["mcp__context7"]`; listed tools are pre-approved |
| `[sandbox] enabled` | `true` | run agents and checks inside `srt` |
| `[sandbox] allowed_domains` | PyPI, npm | hosts reachable besides Anthropic's API |
| `[sandbox] read`, `write` | toolchains, caches | home-folder paths sandboxed processes may read / write |
| `[sandbox] env` | `[]` | environment variables passed through; all others are dropped |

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
- Agents and the gate's checks run inside Anthropic's sandbox runtime. They
  can't read your home folder beyond the repo and toolchains. The builder
  writes only its worktree and the git objects it commits, and other agents
  write nothing. The network reaches only Anthropic's API and package
  registries (no GitHub). Each gets a clean environment and its own Claude
  config in the job folder. A branch whose commits contain the agents' token
  is never pushed. Without `srt` or the token, the factory refuses to run
  agents rather than run them unsandboxed.
- Agents get only the MCP servers in `[mcp] config`, and only the roles and
  tools `[mcp.tools]` names. `--strict-mcp-config` is always passed, so a
  `.mcp.json` committed on a branch, or your own MCP setup, never loads.
  Local servers run inside the agent's sandbox. A remote server's host is
  opened only for the roles that use it.
- The gate runs the main checkout's `checks.sh`, so a branch can't weaken
  the checks it's judged by, and fails any branch touching `protected_paths`
  or `forbidden_paths`. Reviewers and the approver take repo guidance from
  the base, and no agent loads project or local Claude Code settings.
- The server binds to localhost and refuses cross-origin or non-JSON writes.

See [DESIGN.md](DESIGN.md) for how it works and why, and the full documentation in
[`docs/`](docs/) (a Mintlify site: `cd docs && npx mint dev`).

## Development

```bash
uv sync
uv run pytest        # runs the whole pipeline against fake claude/gh CLIs and a local git origin
```

## License

MIT. The pipeline design is inspired by
[ZazenCodes' software factory v2](https://github.com/zazencodes/zazencodes-season-3/tree/main/src/software-factory-claude-code-v2);
the code and prompts here are written independently.
