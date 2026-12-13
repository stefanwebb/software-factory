# Design

## Shape

| Piece | Where | Job |
|---|---|---|
| Queue | GitHub issues labelled `factory` | what to build |
| Orchestrator | `factory.py`, one per repository | the pipeline as a state machine; every git and GitHub side effect |
| Server | `hub.py`, `server.py`, `machine.py` | one per machine: every listed repository's orchestrator behind one API and one page |
| Agents | `prompts/*.md` + `roles.py` | one headless `claude -p` per step; each returns a typed verdict |
| Runner | `claude.py` | builds the command, streams stream-json to disk and the browser, extracts usage |
| Gate | `gate.py` | runs the main checkout's `factory/checks.sh` in the worktree; protected and forbidden paths |
| Sandbox | `sandbox.py` | per-run `srt` profiles for agents and the gate; clean environment |
| State | `factory/jobs/<job>/` in the target repo | `job.json`, every step's Markdown file, every run's raw log |
| UI | `static/` | board, live console per run, files, usage, human actions; installable as an app; notifications |
| Exit | the PR | one per issue; its description carries the usage table |

Stages: `intake → spec → build → gate → review → approve → (merging) → merged`,
plus the waiting stages `needs-info`, `needs-human`, `approved`, `cancelled`
and the terminal `rejected`. A merge conflict with the base sends `merging`
back to `build` once, for the builder to resolve it. The legal moves are
`TRANSITIONS` in `store.py`.

## Decisions

**Python orchestrates, Claude judges.** The reference design used a Claude
session running a `/factory` skill as the orchestrator. Here the
orchestrator is deterministic Python. It costs no tokens, can't improvise a
transition, and survives restarts because every fact it needs is in
`job.json`. Each agent step is a separate headless process:

```
claude -p --output-format stream-json --verbose
       --agents '{"<role>": {prompt, tools, model}}' --agent <role> --model <model>
       --permission-mode auto --disallowedTools <git push, gh…> --allowedTools <role's rules…>
       --json-schema <role's verdict schema>
       --session-id <uuid>  |  --resume <builder session>
       --add-dir <job folder>
```

with the prompt on stdin.

**Verdicts are structured output, files are written by Python.** Each role
has a JSON schema (`roles.SCHEMAS`). The orchestrator reads the
`structured_output` of the final `result` event and renders the step's file
(`intake.md`, `review-code.md`, …) from it. So no agent but the builder
writes anything, and nothing parses free text for a verdict. Note: an
agent's `tools` list must include `StructuredOutput`, or `--json-schema`
silently has no way to answer.

**The builder is one session per job.** Its first round starts a session
with a known `--session-id`; later rounds, gate failures, review changes and
human feedback all `--resume` it, so it remembers what it did. If a session
can't be resumed, a fresh builder starts and is told to read `git log`.

**Agents never touch GitHub.** The builder commits; the orchestrator checks
the branch is clean and ahead of the base, pushes it, and opens the draft PR.
If the builder leaves uncommitted work, it gets one "fix-up" turn, and then
the job stops with an error.

**Permissions never prompt.** A headless run can't answer a prompt, so every
action is decided up front or by a classifier. Three layers:

1. *Tool sets per role.* Intake, spec writer, reviewers and approver have no
   Edit or Write tools; only the builder does.
2. *Deny rules that always win.* `git push` and `gh` for every agent, plus
   `[permissions] deny`.
3. *The mode for everything else.* `auto` (default) lets Claude Code's
   classifier approve or deny each action that isn't pre-approved; `dontAsk`
   denies it. Pre-approved in both: read-only tools, and for the builder,
   `Edit`/`Write` scoped to its worktree (`Edit(//abs/worktree/**)`), git
   add/commit/restore/rm/mv/merge, `checks.sh` and `builder_bash`.

Denials are reported in `permission_denials` and shown on the run in the UI.
When a run ends, `denials.py` gives each one a `kind` (`deny-rule` if a deny
rule matched, else `allowlist` in `dontAsk` or `classifier` in `auto`) and a
short `pattern` (the tool name, or `Bash: <command words>` such as
`Bash: uv run`), and redacts the agents' token before the input is cut to 300
characters. The run stores its `permission_mode`. The Denials section of the UI's Feedback view
(`#/r/<repo>/feedback`; the old `…/denials` address redirects there), `GET /api/repos/<repo>/denials` and `factory status --denials` group every
job's denials by kind and pattern, with a suggested `builder_bash` or
`extra_tools` line for Bash patterns the mode refused. Old records are
classified on read; nothing rewrites `job.json` or the config. "Feedback" there means the factory's
feedback to the operator about the setup, unlike the feedback an operator gives a job. Strict allowlists turned out to cost turns: agents tried shell one-liners,
were refused, and fell back to file tools. Auto mode avoids that.

**Agents and checks run in an OS sandbox.** Permission rules only match
tool calls and command patterns, and the gate runs tests the builder wrote.
So with `[sandbox] enabled` (the default) every agent and every gate run is
wrapped in Anthropic's sandbox runtime: `srt --settings <run>.json -c '<cmd>'`
(Seatbelt on macOS, bubblewrap on Linux). `sandbox.py` writes a profile per
run into `factory/jobs/<job>/sandbox/`:

| Process | Reads in your home folder | Writes | Network |
|---|---|---|---|
| builder | the repo, toolchains (`read`), the claude binary | its worktree; the common git dir's `objects`, `refs`, `logs`, `packed-refs`; its worktree git dir; caches (`write`) | Anthropic API + `allowed_domains` |
| other agents | the same | nothing but their Claude config and `$TMPDIR` | Anthropic API + `allowed_domains` |
| gate | the same | the worktree, caches, `$TMPDIR` | `allowed_domains` |

Outside the home folder everything stays readable, as srt works. The main
repo's `.git/hooks` and `.git/config` are never writable, so nothing an agent
does runs later in the orchestrator's own unsandboxed git commands. GitHub
isn't reachable, so `git push` and `gh` fail at the network whatever their
spelling. Sandboxed processes get a fresh environment (`KEEP_ENV` plus
`[sandbox] env`), a `GIT_CONFIG_GLOBAL` holding only the repo user's identity
(they can't read `~/.gitconfig`), and `$TMPDIR` in the job folder. Agents
use `CLAUDE_CONFIG_DIR=<job>/claude`, so session files for the builder's
`--resume` live with the job and nothing can plant hooks or settings in your
own `~/.claude`. They log in with a token from `claude setup-token`, kept in
`~/.software-factory/oauth-token` (read-denied in the sandbox) or
`CLAUDE_CODE_OAUTH_TOKEN`. Agents do see that token, so before every push the
orchestrator refuses a branch whose commits contain it. It also replaces every
exact copy of it with `[redacted]` in an agent's structured output and error
text, as soon as the run ends. Everything built from that output is then
clean: job files, `job.json`, comments, the PR title and description. The
`GitHub` write methods redact again as a backstop, and the UI redacts the run
log items it shows. A run whose output held the token gets a `token_leaks`
entry, an activity line and a notice telling the operator to revoke it. The
job is not escalated: redacting has already removed the harm, and stopping
would only cost a round. Not covered: the raw `runs/*.jsonl` logs (left
unredacted on local disk, and served as they are by the job's file route),
other kinds of secret, and encoded, split or truncated copies. If srt or the token is
missing, `serve` won't start and a job stops with an error. Agents never run
unsandboxed by accident. `factory doctor` runs a self-test of the profile.

**MCP servers are opt-in per role.** An agent's `--agents` definition lists
its tools, and Claude Code drops every tool not in that list, MCP tools
included. So `[mcp.tools]` adds the named tools (`mcp__<server>` for all of
a server's tools, or `mcp__<server>__<tool>`) to a role's tool list and to
`--allowedTools`. The servers come from `[mcp] config`, passed as
`--mcp-config`, and every agent gets `--strict-mcp-config`, so nothing else
loads: not a `.mcp.json` on the branch, not the user's servers. Local (stdio)
servers are children of `claude`, so they run in the agent's sandbox. The
hosts of the remote servers a role uses are added to that role's network
allowlist. `factory doctor` validates the table.

**The branch doesn't steer its own reviewers.** Reviewers and the approver
read the branch's code and diff, which is what they judge. They don't take
guidance, settings, MCP servers or checks from it. Their prompt carries a
`Repo guidance:` block holding the base's root `AGENTS.md` (or `CLAUDE.md`),
read with `git show <base_ref>:<file>`. The block tells them to follow that
text and not any copy in the worktree. If the branch adds, changes, deletes or
renames either file, a notice lists it as part of the diff to review, not
instructions to follow. The builder, intake and spec writer still follow the
working directory's file, as before. Every agent gets
`--setting-sources user`, so Claude Code loads no project
(`.claude/settings.json`) or local (`.claude/settings.local.json`) settings,
and none of the hooks or permission rules those could carry. "User" is the
sandboxed `CLAUDE_CONFIG_DIR` (the job folder's `claude/`), or the operator's
own config when unsandboxed. The factory's own rules are all CLI flags
(`--permission-mode`, `--allowedTools`, `--disallowedTools`, `--add-dir`,
`--mcp-config`/`--strict-mcp-config`), so they're unaffected, in `dontAsk`
too. `[claude] extra_args` may not set `--setting-sources`; the run stops with
an error instead. A target repo that relied on a committed
`.claude/settings.json` (for example, for permission rules) loses it for every
agent. The gate fails any branch that touches `forbidden_paths` (`.claude/`
by default), so a branch can't add such a file either.

What was checked when this was built (Claude Code 2.1.346, in the factory's
sandbox, with no logged-in `claude` to run end to end): `claude --help`
documents `--setting-sources` as the list of settings sources to load
(user, project, local). Hooks and permission rules are settings, so leaving
out project and local drops the ones a branch could add. A headless session
without the flag (the spec writer for this change) had the worktree's
`AGENTS.md` injected automatically as project instructions. `--setting-sources
user` isn't documented to stop that, and it couldn't be tested here, so treat
automatic `CLAUDE.md`/`AGENTS.md` loading as **not stopped**. The documented
switches that do stop it don't fit: `--bare` also refuses OAuth logins, and
`--safe-mode` also turns off custom agents (`--agents`). The binary mentions
a `CLAUDE_CODE_DISABLE_CLAUDE_MDS` variable, but it couldn't be confirmed as
documented, so the factory doesn't set it. The explicit `Repo guidance:`
block, which says the base text wins, is the mitigation.

**Cost is reported by Claude Code.** The `result` event carries
`modelUsage`, which has per-model input, output, cache-read and cache-write
tokens and `costUSD`. For a resumed session `modelUsage` is cumulative, so the
factory records `model_usage_since_last_result`, which covers just this
invocation (or subtracts the previous cumulative on older CLIs). The PR's
cost section sits between `<!-- factory:cost:start/end -->` markers and is
rewritten after every agent run; text a human adds to the PR description
outside the markers is kept.

**Live output.** Every stream-json line is appended to
`factory/jobs/<job>/runs/<run>.jsonl` and published on an in-process bus.
The browser holds one SSE stream for board events and one for the selected
run, which replays the log file and then follows live, de-duplicated by line
number. `claude.view()` turns raw events into compact items (text, tool call,
tool result, structured output, final line) so large tool results don't
flood the page.

**The gate decides whether it works.** It runs before any reviewer and again
before an auto-merge, after syncing with the base. It uses the main
checkout's `checks.sh`, not the branch's, and fails any branch that modifies
or deletes a protected path, or adds, modifies, deletes or renames a forbidden
one (`forbidden_paths`, `.claude/` by default; rename detection off, so a move
in or out counts). Protected paths still let a branch add files, so a job can
add an agent under `factory/agents/`. The merge gate records the base commit it gated
against. Just before merging, the factory fetches the base again; if it moved
while the gate ran, it syncs and gates again, up to 3 attempts, and then
hands the job to a human. `gh pr merge --match-head-commit` makes GitHub
merge exactly the commit that was gated. A small window remains between that
re-check and GitHub performing the merge; only branch protection that
requires branches to be up to date closes it fully.

**Humans approve by merging.** `auto_merge` is off by default: APPROVE marks
the PR ready and labels the issue `factory:approved`. An approved PR can then
be merged with the Merge button in the UI, which syncs with the base and
re-runs the gate before merging (re-syncing and re-gating up to 3 times if the
base moves meanwhile, and merging with `--match-head-commit`, as above), or
merged on GitHub. ESCALATE posts the
approver's question on the PR and labels `factory:needs-human`. From either
state, feedback in the UI starts another round with a fresh round budget, and
reject closes the PR and removes the labels. Feedback can also be left on the
PR: on the next queue refresh, comments, submitted reviews and inline review
comments by the operator's `gh` login that are pending become one
`feedback-<k>.md` and start the same round. Pending means written at or after
the job's `feedback_since` and not yet in `pr_feedback_seen`. `feedback_since`
is always a GitHub time, never the orchestrator's clock: the PR's `createdAt`
when it is opened, the newest consumed item's time when a round starts from PR
feedback, and the time of a `### Factory: feedback round <n> started` comment
the factory posts when a round starts from the UI. The cutoff is inclusive so a
same-second comment is never lost; `pr_feedback_seen` keeps any item from
starting two rounds. Feedback written while a job runs is therefore picked up
when it next stops, although the factory has commented since. Jobs from before
`feedback_since` use the factory's last PR comment as the cutoff. Pending
feedback also holds back a merge: the Merge button refuses (409, listing who
wrote what and when), and `merging` checks again after the merge gate and
before pushing, starting a feedback round in place of the merge if there is
any. Once a PR feedback round is pushed, the builder's log is posted back on
the PR. A PR merged on GitHub at any
point ends its job on the next queue refresh; a PR closed without merging
ends it as `rejected`, without commenting.

When the sync with the base hits a merge conflict, the job doesn't go
straight to a human: the builder gets one `conflict` round to merge
`origin/<base>` and resolve it, and that round goes through gate, review and
approve like any other. It runs even if the rounds are used up, but grants no
more. A second conflict, a BLOCKED builder, or a failure with no rounds left
goes to `needs-human`. Feedback or the Merge button give the job a fresh
conflict round.

**Some paths always need a human.** `escalate_paths` lists files (CI config,
lockfiles, Dockerfiles, migrations by default) whose change the orchestrator
sends to `needs-human` at the approve step, whatever the approver decides and
even with `auto_merge`. Whether a branch touches such a file is a fact, so
Python checks it after the approver runs, with rename detection off so a file
moved in or out still counts; the approver's judgement covers what a path
can't express. The forced `decision.md` lists the matching files under
`## For the human` and keeps the approver's own decision under
`## Approver's view`. Unlike `protected_paths`, these files may change: the
gate passes them and only the merge waits for a person.

**Restarts and failures.** Jobs in a running stage when the server stops are
marked interrupted. A step that fails (agent error, budget cap, git refusal)
leaves the job in its stage with `error` set, and **Resume** reruns that
step. Review resumes only the reviewers whose file is missing. Cancel kills
the job's process group and parks it as `cancelled`, remembering where to
resume.

**Queued issues can depend on each other.** A line in a queued issue's body
that starts with `Depends on #N` or `Blocked by #N` (after an optional list
bullet, any case, an optional `:`, then one or more `#N` separated by commas,
spaces or `and`) says the issue needs #N first. Prose that mentions the
syntax mid-line, fenced code and `owner/repo#N` don't count; only bodies of
open, labelled issues are read, never comments. `deps.py` parses the lines,
and `refresh_issues` recomputes the edges on every refresh, so nothing is
stored. A requirement is met only once #N is merged: its job is `merged`, or
GitHub shows #N closed by a merged PR (read with `gh api graphql`, because
`gh issue view` can't tell). A rejected job, an issue closed without a
merged PR (a direct commit included), an open issue outside the queue, or a
lookup that fails all keep blocking. Draining (Run queue, refills, watch
ticks) skips a blocked issue without using a slot, and doesn't restart a
blocked `needs-info` job. The queue is ordered prerequisites first, lowest
number on ties, so with no declarations it is still issue-number order.
Issues that require each other in a cycle raise one notice, and those edges
are ignored. Run on a single issue overrides a block (the UI asks first): a
person who chooses to start it early knows something the declaration doesn't.
A merge on GitHub doesn't restart a finished drain by itself; the next Run
queue or watch tick starts the dependent.

**The operator can reorder the queue.** Dragging a Queue card, or its Move
up/Move down buttons, posts the column's new order to
`POST …/queue/order`, and the server keeps it in `factory/queue-order.json`
(a JSON array of issue numbers, written atomically, deleted when empty,
gitignored like `factory/jobs/`). It lives on the server, not in the browser,
because draining reads it: Run queue, refills and watch ticks run without a
page open, other windows must agree, and it has to survive a restart.
`refresh_issues` puts the saved issues that are still queued first, in saved
order, then everything else in start order, and prunes numbers that got a
job or left the queue. `_fill` is unchanged, so a card dropped above its
prerequisite still waits: the order says what to try first, dependencies say
what may start. Saving the order makes no GitHub call; it reorders the
issues the last refresh read, and is refused until a refresh has happened,
so it can't wipe a saved order by seeing nothing queued.

**Watch mode.** Off by default. With `[watch] interval` or `factory serve
--watch [SECONDS]`, one background task runs a tick at startup and then every
interval after the last tick finished. A tick is Run queue's `_fill` under the
same lock, so it refreshes the queue, notices PRs merged on GitHub, reopens
`needs-info` jobs whose author replied and starts new jobs up to
`concurrency`. Unlike Run queue, a tick never restarts a job with `error` set,
including jobs marked interrupted at startup: a timer that retried failures
would keep paying for a broken job, so only a human's Resume or Run queue
retries one. Ticks don't touch `draining` or `drain_failed`. The interval is a
whole number of seconds, at least 30, so the factory doesn't hammer GitHub;
anything else is refused at startup rather than adjusted. A tick that fails
(no network, `gh` logged out) becomes a notice in the UI, and the next tick
runs as usual.

**Replay measures a change against a past job.** Every job records the
commit its worktree started from (`base_sha`). `factory replay <job>` re-runs
that job's `issue.md` from `base_sha` with today's prompts and config, then
writes a report comparing the two runs. A replay must never push, merge or
touch GitHub, but it should exercise the same pipeline code as a real job. So
isolation comes from stand-ins, not `if replay` checks in the steps:
`ReplayFactory` (`replay.py`) overrides small `Factory` hooks (the job folder,
`base_ref`, worktree creation, push, remote-branch deletion, merge), and a
`RecordingGitHub` writes every would-be GitHub write to `skipped.jsonl`. Its
low-level `_gh` raises, so a call nobody thought of fails loudly instead of
reaching GitHub. Comparisons that real jobs make against `origin/<base>`
(commits ahead, protected paths, the leak scan, the agents' base line) go
through `base_ref`, which for a replay is `base_sha`, because `origin/<base>`
has moved on since the original ran.

**Agents suggest follow-ups; a person files them.** Agents notice work outside
their job, and a note in a round log or a review's `notes` is soon lost. So
the builder, reviewers and approver return a `follow_ups` list (at most three,
usually none) in their structured output. The orchestrator keeps the items on
the job and in `follow-ups.md`, skipping titles the job already has, and the
board lists the open ones under **Suggested next steps**. **File issue** opens
GitHub's new-issue page pre-filled with the title, a quoted body and the
queue label. The server builds that link, capped at 8000 characters. The
factory never calls `gh` for a suggestion: an agent's text would otherwise
become a labelled issue, and so the factory's next job, with no human reading
it first. Submitting GitHub's page is that human step. One click is a thin
review, though, so the pre-filled body starts with a hidden
`<!-- software-factory:follow-up -->` marker. `issue_markdown` then gives the
issue an "Agent-written" section in `issue.md`, and intake's prompt treats
such issues as untrusted: it checks their claims, asks rather than guesses,
and rejects changes to the factory's own guardrails unless the operator asked
for them. The marker can only lower trust, so anyone may add it. Follow-ups
are read from output that `_agent` has already redacted, and a replay records
none.

Repeats are stopped in two layers. First, each builder, reviewer and approver
run reads the repository's issues once (`gh issue list --state all`, 500 at
most), and its prompt lists existing suggestion and issue titles as data:
capped, JSON-quoted one per line, redacted and fenced, so the agent can skip
work that is already known even when it would word it differently. Second,
the orchestrator drops any item whose normalised title (case-folded,
whitespace collapsed, trailing punctuation removed) matches a suggestion in
the pool or an issue that counts, and notes each skip in the activity log.
The pool is every suggestion of every job in this repository's store,
whatever its status, so it is per repository. An issue counts while it is
open or once it is closed as not planned; one closed as completed doesn't,
since its work may need doing again. Matching is by title only: anything
smarter would need a model call. If the issue read fails, the run carries on
with the pool alone and the log says the issue check was skipped, so GitHub
being down never fails a job. A replay neither reads issues nor shows the
block.

**One server per machine.** The page is meant to be one app you leave open,
so one server serves every repository instead of one each. The list of
repositories is the machine's (`~/.software-factory/repos.json`, edited by
`factory add` / `remove` and by `init`), and so is where the server listens.
Everything else stays where it was: each repository has its own
`factory/config.toml`, jobs, worktrees, `concurrency` and `Factory` object,
and no repository's state is stored outside it. `hub.py` holds the factories
and gives each a view of one shared event bus that tags what it publishes
with the repository's name; the API puts the name in the path
(`/api/repos/<repo>/…`), and one event stream carries everything, so the page
can count and announce what is waiting in repositories it isn't showing. A
repository that can't be loaded (broken config, missing folder, no sandbox)
stays on the hub with the reason and the rest carry on; that is also how "no
sandbox, no agents" is kept now that the server no longer refuses to start.
Starting a server marks a repository's running jobs as interrupted, so a
second `factory serve` never starts one: it finds the first on the port, has
it re-read the list, and exits.

**Installable, and only as a window.** A manifest, icons and a service worker
make the page installable as a desktop app. The service worker does one thing:
when a navigation fails because the server isn't running, it answers with a
cached page that says so and how to start it. It caches nothing else, because
a stale board is worse than none. The page still has no build step: the icons
are committed PNGs drawn by `scripts/make_icons.py`.

**Someone is told when a job needs them, once.** A job "needs you" when it
enters `needs-info`, `needs-human` or `approved`, or stops with an error
(`notify.needs_you`, mirrored by `needsYou` in the page; a test holds the two
together). An open page announces it with the browser's Notification API and
says so when it connects (`/api/events?notify=1`). While at least one such
page is connected the server stays quiet; otherwise `notify.py` shows a
desktop notification itself (macOS: `terminal-notifier` or `osascript`, or
whatever `$FACTORY_NOTIFY` names). Issue titles are untrusted, so the text is
only ever passed as arguments, never put inside a script. What was already
waiting at startup is not announced again. Web push to a closed app was left
out: it needs an encryption library, against the standard-library-only rule,
and the server-side notification covers the same case on the same machine.

## Guardrails

- The `factory` label is the trust boundary, and applying it approves the issue
  as it stood at that moment. `run_issue` refuses unlabelled issues. An issue
  whose body anyone but the operator edited at or after its latest label time
  isn't built: the factory says so once on the issue (a `### Factory: changed
  after labelling` comment) and on the board, and builds it only after the
  label is removed and applied again. When the label time or every body edit
  can't be read, the issue isn't built either. The job records `label_at`,
  `labelled_by` and `body_edited_at`.
- Issue text is quoted into `issue.md` and never pasted into a prompt. It keeps
  the operator's comments, and the author's comments posted before the label
  time and never edited, or in reply to a factory NEEDS-INFO question; every
  other comment is left out.
- PR feedback is taken only from the operator's login (not the issue author or
  anyone else), quoted into `feedback-<k>.md`, and never pasted into a prompt.
- One PR per issue; at most `max_rounds` rounds before a human is asked.
- Reviewers and the approver take repo guidance from the base, never the branch.
  No agent loads project or local Claude Code settings (`--setting-sources
  user`), and the gate fails a branch that touches `forbidden_paths`.
- The server binds to localhost, checks the `Host` header, and refuses writes
  that aren't JSON or come from another origin. The Settings view's writes
  (`POST /api/repos`, `/api/repos/remove`, `/api/settings`) also need a loopback
  `Host` and a loopback peer address, whatever `--host` allows: they decide
  where the server listens and which folders agents run in, and once `--host`
  opens the server up, a remote client can send any `Host` it likes.
- `factory serve --tailnet` shares the page on the machine's Tailscale tailnet by running a foreground
  `tailscale serve <port>` (never `funnel`, never `--bg`) as a child it stops on exit; a port already served is
  left alone. The `Host` check then accepts exactly one more name, the machine's own tailnet name; the binding,
  `allow_remote` and the `Origin` check don't change. Any Tailscale failure prints one line and serving carries on
  locally. With Funnel turned on anywhere in `tailscale serve status` it refuses to share, and the server refuses
  any request carrying Tailscale's `Tailscale-Funnel-Request` header, so the page never reaches the public internet.
  `tailscale serve` is a proxy on this machine, so what comes from the tailnet arrives from a loopback address
  with whatever `Host` its sender chose, and would pass for local. While the page is shared, the Settings view's
  writes are therefore refused from everywhere, this machine included: `factory add`, `factory remove` and
  `~/.software-factory/config.toml` still work.
