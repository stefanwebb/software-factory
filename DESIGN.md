# Design

## Shape

| Piece | Where | Job |
|---|---|---|
| Queue | GitHub issues labelled `factory` | what to build |
| Orchestrator | `factory.py`, one per repository | the pipeline as a state machine; every git and GitHub side effect |
| Server | `hub.py`, `server.py`, `machine.py` | one per machine: every listed repository's orchestrator behind one API and one page |
| Agents | `prompts/*.md` + `roles.py` | one headless `claude -p` per step; each returns a typed verdict |
| Runner | `claude.py` | builds the command, streams stream-json to disk and the browser, extracts usage |
| Path rules | `pathrules.py` | protected and forbidden paths, checked before every push; escalate paths, checked at approve |
| Checks | the pull request's checks on GitHub | the repo's lint and tests, as Actions workflows or commit statuses; the merge step waits for them |
| Sandbox | `sandbox.py` | per-run `srt` profiles for agents; clean environment |
| Leftovers | `reap.py` | ends the processes a run left running, when it ends or at the next startup |
| State | `factory/jobs/<job>/` in the target repo | `job.json`, every step's Markdown file, every run's raw log |
| UI | `static/` | board, live console per run, files, usage, human actions; installable as an app; notifications |
| Editor | `vscode/` | the VS Code extension: the board in an editor tab, and a button that starts the server |
| Exit | the PR | one per issue; its description carries the usage table |

Stages: `intake → spec → build → review → approve → merging → merged`,
plus the waiting stages `needs-info`, `on-hold`, `needs-human`, `approved`,
`cancelled`, `paused` and the terminal `rejected`. `on-hold` is the one waiting stage
that waits for another job and not for a person. There is no gate stage: a job saved at `gate` by
an older version loads as `review`. `merging` goes back to `build` only when
the operator wrote feedback on the PR that no round has seen; a conflict or a
failing check at the merge step is the merger agent's to fix, without another
review. The legal moves are `TRANSITIONS` in `store.py`.

## Decisions

**Python orchestrates, Claude judges.** The reference design used a Claude
session running a `/factory` skill as the orchestrator. Here the
orchestrator is deterministic Python. It costs no tokens, can't improvise a
transition, and survives restarts because every fact it needs is in
`job.json`. Each agent step is a separate headless process:

```
claude -p --output-format stream-json --verbose
       --agents '{"<role>": {prompt, tools, model}}' --agent <role> --model <model>
       [--fallback-model <[fallback_models] for the role>]
       --permission-mode auto --disallowedTools <git push, gh…> --allowedTools <role's rules…>
       --json-schema <role's verdict schema>
       --session-id <uuid>  |  --resume <builder session>
       --add-dir <job folder>
```

with the prompt on stdin.

**Verdicts are structured output, files are written by Python.** Each role
has a JSON schema (`roles.SCHEMAS`). The orchestrator reads the
`structured_output` of the final `result` event and renders the step's file
(`intake.md`, `review-code.md`, …) from it. So no agent but the builder and
the merger writes anything, and nothing parses free text for a verdict. Note: an
agent's `tools` list must include `StructuredOutput`, or `--json-schema`
silently has no way to answer.

**The builder is one session per job.** Its first round starts a session
with a known `--session-id`; later rounds (review changes, human feedback)
all `--resume` it, so it remembers what it did. If a session can't be
resumed, a fresh builder starts and is told to read `git log`. The merger
has its own session per job, kept the same way (`merger_session`).

**Agents never touch GitHub.** The builder commits; the orchestrator checks
the branch (the right branch, a clean tree, commits ahead of the base, no
change under `protected_paths` or `forbidden_paths`, no commit holding the
agents' token), pushes it, and opens the draft PR. If the builder leaves
uncommitted work or touches a protected or forbidden path, it gets one
"fix-up" turn, and then the job stops with an error; such a branch is never
pushed. The merger's work goes through the same checks before its push: one
fix-up turn, then `needs-human`.

**Permissions never prompt.** A headless run can't answer a prompt, so every
action is decided up front or by a classifier. Three layers:

1. *Tool sets per role.* Intake, spec writer, reviewers and approver have no
   Edit or Write tools; only the builder and the merger do.
2. *Deny rules that always win.* `git push` and `gh` for every agent, plus
   `[permissions] deny`.
3. *The mode for everything else.* `auto` (default) lets Claude Code's
   classifier approve or deny each action that isn't pre-approved; `dontAsk`
   denies it. Pre-approved in both: read-only tools, and for the builder and
   the merger, `Edit`/`Write` scoped to the job's worktree
   (`Edit(//abs/worktree/**)`), git add/commit/restore/rm/mv/merge and
   `builder_bash`.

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

The Feedback view's second section, Requests for input, counts how often each step stopped a job for a
person. `store.move` is where that is recorded: every move to `needs-info` or `needs-human` must name a
fixed `cause` (listed in `input_requests.py`) and appends `{at, step, stage, round, cause}` to the job's
`requests`, with the stage the job left as the step. Jobs created before the list existed never get it,
so they are counted as left out rather than partly; nothing parses `activity` to backfill them.
`GET /api/repos/<repo>/requests` counts them by step and cause, with one row per running stage that can
move to `needs-info` or `needs-human` in `TRANSITIONS`.

**Agents run in an OS sandbox.** Permission rules only match tool calls and
command patterns, and the builder and the merger run tests that a builder
wrote. So with `[sandbox] enabled` (the default) every agent run is wrapped
in Anthropic's sandbox runtime: `srt --settings <run>.json -c '<cmd>'`
(Seatbelt on macOS, bubblewrap on Linux). `sandbox.py` writes a profile per
run into `factory/jobs/<job>/sandbox/`:

| Process | Reads in your home folder | Writes | Network |
|---|---|---|---|
| builder, merger | the repo, toolchains (`read`), the claude binary | the job's worktree; the common git dir's `objects`, `refs`, `logs`, `packed-refs`; the worktree's git dir; caches (`write`) | Anthropic API + `allowed_domains` |
| other agents | the same | nothing but their Claude config and `$TMPDIR` | Anthropic API + `allowed_domains` |

The orchestrator no longer runs the repo's checks, so there is no profile for
them: the full suite runs on GitHub's runners, not on this machine.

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

**Local ports are opt-in per role, and all or nothing.** By default no agent
can bind a port or connect to localhost, so none can start a dev server or
load a page. `[sandbox] loopback` lists the roles that may (srt's
`allowLocalBinding`). Checking a UI change in a real page needs it.
A listed role also gets a headless browser when one is installed (`[sandbox]
browser`, or the `chrome-headless-shell` that Playwright installs): the
factory writes `<job folder>/sandbox/browser`, a script that starts Chromium
as one process (`--single-process --no-zygote --in-process-gpu --no-sandbox`).
Multi-process Chromium can't start inside the sandbox: its helper processes
find each other through a Mach service on macOS, which Seatbelt refuses. As
one process it loads a URL and prints the DOM or saves a screenshot, each
call is killed after 60 seconds, and it reaches only what the agent's
sandbox reaches: pages on this machine, not the internet or the home folder.
`browser run`, which clicks and types through a few steps, needs a Python
inside the sandbox: `[sandbox] python`, else the factory's own. Its folders
are made readable only when that doesn't open the home folder (not the home
folder, above it, or directly in it). Without such a Python the roles keep
the plain browser and lose only `run`, which is reported rather than
silently dropped; a `[sandbox] python` that doesn't qualify is a
configuration error, so the factory's own Python never stands in for it.
The cost is real and stated in the docs: srt can't narrow loopback to one
port, so a listed role can reach every service listening on this machine's
loopback. That includes the factory's own server, whose API accepts writes
from loopback, so an agent in a listed role could start, merge or reject
jobs or change settings, or reach a local database or dev tool. That is why
it is off by default and per role. This repository turns it on for the
builder and the UX and UI reviewers. `[sandbox] unix_sockets` lists socket
paths every role may connect to (macOS only filters by path). Verified on
macOS with srt 0.0.83: binding a port, loading a page from the agent's own
dev server, and screenshots. Driving Blender through an MCP server or Unity
through its CLI rests on the same two settings and has not been tested.

**A run's leftover processes end with it.** An agent may start a dev server in the background
and forget it, and since `claude` runs in its own session, ending `claude` doesn't reach a server
that called `setsid`. So `reap.py` ends what a run left running, every time the run ends: it
finishes, fails, is cancelled, is paused after its step or is stopped with the server. Each run
gets a random `FACTORY_RUN_MARK` in its environment. While the run goes, its process tree
(`claude` and its descendants) is sampled about once a second, and the pid and start time of
each member is kept on the run (`run["processes"]`) with the mark. When the run ends, a process
counts as the run's when its environment holds exactly that mark, or its pid and start time
match a sample, or it is in the process group or session of, or descends from, such a process.
A working directory in the worktree, a listening port or a command name is never proof, so a
server the operator started in the worktree is left alone. Pid 1, the factory itself, its
group and session, and other users' processes are never matched. Each process gets SIGTERM,
then SIGKILL after 5 seconds if it's still running, each signal by pid and only after its start
time is read again, so a reused pid is skipped. What was ended shows on the run
(`ended_processes`: each command's first five words, redacted) and in the job's activity. An
environment is only asked whether it holds the mark: none of its text is logged or stored.
Process tables come from `/proc` on Linux and from libproc and `sysctl(KERN_PROCARGS2)` on macOS,
not `ps`, which is setuid there and refused by some sandboxes. macOS lets the factory read only its
own user's environments, and a process an Apple binary starts and detaches within one sample, with
an environment that can't be read, can be missed. On Linux, srt runs bwrap with `--unshare-pid
--die-with-parent`: when a sandboxed run exits, the kernel kills everything left in its PID
namespace (SIGKILL, with no SIGTERM first), so sandboxed runs there aren't sampled
(`Sandbox.pid_namespace`). They still carry the mark and are swept by it when they end and at
startup, as a backstop in case srt or a configured `[sandbox] binary` stops using a PID namespace.
Unsandboxed runs on Linux and all runs on macOS are sampled too.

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
agent. The factory won't push a branch that touches `forbidden_paths`
(`.claude/` among them by default), so a branch can't add such a file either.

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

**The pull request's checks decide whether it works, and they run on GitHub.**
The orchestrator used to run the repo's `factory/checks.sh` itself: a gate
after every build round, before any reviewer, and again before a merge. The
builder ran the same script before it finished. As this repo's test suite
grew, that came to about 70% of a job's machine time: the whole suite, run by
the builder, the gate and the merge gate. So the gate step is gone. The
repo's lint and tests are the pull request's checks (GitHub Actions
workflows, or any commit status), where a suite can be split into jobs that
run in parallel on GitHub's runners. The builder runs the linter and the
tests that cover what it changed, not the whole suite. The orchestrator
pushes the round and the reviewers start at once, while GitHub runs the
checks. Nothing waits for them until the merge step, which reads the checks
of the exact commit it is about to merge (`[ci] required`, `poll`, `timeout`,
`none_after`) and merges only when every one has passed; skipped checks
count as passed. "Every reported check passed" can be true too early: another
app's check can report and pass before a workflow's own checks exist (on this
repo's pull requests the docs preview's check reports, as skipped, within
seconds). So `[ci] wait_for` names the checks that must have reported before
a pass counts, and one that never reports ends the wait as a timeout. Without
names, a pass on a commit the merge step has just pushed counts only after
`[ci] settle` seconds. This repo names every pull-request job of its
workflow, and a unit test keeps the two lists in step. A PR with no checks
at all goes to a human unless `[ci] required = false`, which merges without
looking. What this gives up: a
reviewer may now read a branch whose tests fail, and that failure is found
at the merge step, not before review.

What the gate also did still happens, before every push: the orchestrator
won't push a branch that modifies or deletes a protected path, or adds,
modifies, deletes or renames a forbidden one (`forbidden_paths`, `.claude/`
and `.github/workflows/*` by default; rename detection off, so a move in or
out counts). Protected paths still let a branch add files, so a job can add
an agent under `factory/agents/`. `factory/checks.sh` was a protected path.
The workflows that took its place are forbidden paths, not protected ones,
for two reasons: they are what a branch is judged by, and GitHub runs a
workflow as soon as a branch that has it is pushed, new ones included, before
anyone has looked. Protecting them would still let a job add one.

**Every build round starts from the latest base.** Before an `initial`,
`changes` or `feedback` round, the orchestrator merges `origin/<base>` into
the job's branch. A clean merge is a merge commit and nothing for the builder
to do. A conflict is named in the builder's task (the paths, the base ref)
and resolving it is the first part of that round; a builder that can't keep
both sides reports BLOCKED. Before this, a conflict was found only at merge
time, after approval, and cost a whole extra round of build, gate, review
and approve. Now a conflict that exists when a round starts is resolved in
that round, and the reviewers read the branch with that base merged in. One
that appears later, at the merge step, goes to the merger. A replay doesn't
sync: it stays on the commit the original started from.

**Approved jobs merge one at a time.** The merge step (`merging`) is a queue
per repository: `merge_queue` holds the jobs in order of arrival and one
holds the turn. A job waiting for its turn holds no concurrency slot. Each
merge then sees the base as the last one left it, which is what makes "the
checks passed on this commit" mean something when several jobs finish
together. For the job whose turn it is: start a feedback round if the
operator wrote on the PR since the last round; merge the latest base into
the branch; push; wait for the PR's checks on that head commit; fetch the
base again, and if it moved while the checks ran, sync and check again, up
to 3 times, then hand the job to a human; check for PR feedback once more;
mark the PR ready and merge with `gh pr merge --match-head-commit`, so
GitHub merges exactly the commit whose checks passed. A small window remains
between that last fetch and GitHub performing the merge; only branch
protection that requires branches to be up to date closes it fully. The
order is arrival order, except that a job whose issue declares `Depends on
#N` waits until #N's job has merged (`requires` on the job, read when it is
created). If that job isn't on its way (it waits on a human, stopped with an
error, or was cancelled), the dependent is set aside as `approved` with
`merge_after` and a PR comment, and merges by itself once #N merges. On the
board it sits in the Merging column with the merging and waiting jobs, not in
Waiting on you: it waits for #N, not for a person, so it raises no
notification either.
Pressing Merge on a job that was set aside is the operator saying not to
wait: the job gets `merge_unordered` and merges without its prerequisites
holding it back. A feedback round clears both fields. Issues that depend on
each other in a cycle hold nothing back.

**Pull requests made outside the factory can join the merge queue.** With a
branch rule that requires PRs to be up to date, a PR merged by hand races the
factory: every factory merge puts it behind again, and each update costs a run
of the checks. `factory queue-pr <n>` puts it in the same queue (`pr-<n>` in
`merge_queue`), so it takes its turn: the base merged into its branch when it
is behind, its checks waited for, then the merge. It is no job: no stages, no
slot, no rounds. No merger agent fixes it, since nobody asked the factory to
change that branch. A conflict or a failing check gives it back to its author
(Waiting on you, and a comment on the PR) and the queue goes on. Adding one
merges code no agent reviewed, so only a program run by this computer's user
may: the request carries a token from a file only that user can read, which the
agents' sandbox can't, and which works while the page is shared on the tailnet,
when the server can't tell a local request by its address.

**A merger agent gets approved PRs over the line.** When the branch conflicts
with the base at the merge step, or the PR's checks fail, the orchestrator
starts the `merger` role (`[models] merger`) in the job's worktree, with the
builder's tools and sandbox profile: it edits, commits and runs `git merge`,
and never pushes or calls GitHub. It is given the conflicting paths, or
`round-N/ci-<k>.md` and `ci-<k>-failed.log` (the failed Actions jobs' output,
fetched with `gh run view --log-failed`). When it finishes, the orchestrator
checks the branch as it does a builder's, pushes, waits for the checks again
and merges, with no new review or approval: the change was approved, and the
merger's prompt limits it to the smallest fix. That is the trade: a fix made
after approval is read by nobody before it merges, only posted on the PR
(`### Factory: merge fix <k>`) and kept in `round-N/merge-fix-<k>.md`. The
bounds are `[merge] fix_attempts` per merge (2 by default; 0 turns the
merger off), then `needs-human`; a BLOCKED merger goes to `needs-human` at
once. It is one agent run per problem inside the one queue, with one session
per job resumed across attempts, not one long session across pull requests,
so a merger remembers only its own job and its cost is recorded on that job.

**Failed checks are re-run before the merger starts.** Many failures at the
merge step have nothing to do with the branch: a flaky test, a runner that
lost its network, a cancelled job. So when the checks fail and every failed
check is a GitHub Actions job, the orchestrator runs `gh run rerun <id>
--failed` for each failed run and waits again on the same commit, up to
`[ci] reruns` times per head commit (1 by default) within one merge step. A
new head (a merger fix, or the base merged in) gets its own re-runs, and
they don't count against `[merge] fix_attempts`. GitHub can still show the
old failure just after a re-run is requested. A re-run job gets a new job
link, so a failed check whose name and link match one that was re-run counts
as unfinished; that avoids reading attempt numbers from the API. If the
re-run never shows within `[ci] timeout`, the verdict is FAIL, not TIMEOUT:
the earlier failure stands and goes to the merger, so a wrong guess about
links costs one timeout, not a human. A failed commit status from another
service, or a re-run request that fails, means no re-run at all. The failed
wait's `ci-<k>.md` ends with `## Re-run`; the wait after it writes the next
`<k>`.

**A job whose checks fail only as the base's do is held, not handed to a
human.** When the base branch's own checks are broken, every PR that merges
it in fails the same way, and the merger can't fix that in the branch. So
when the checks still fail after the re-runs, the orchestrator reads the
checks of the exact base commit the branch was synced with
(`GitHub.commit_checks`, GraphQL `statusCheckRollup` on that commit), waiting
up to `[ci] timeout` while any is still running, and splits the PR's failed
checks by exact name (`base_failures`). If every one also fails on the base,
the job is held: it stays `merging` with phase `base`, gives up its turn and
holds no slot, keeps its place in `merge_queue` (`_merge_next` skips it), and
posts one `### Factory: waiting for the base's checks` comment the first time
(`base_hold_commented`). No merger runs, and nothing goes to `needs-human`.
It looks again whenever the queue changes and every `[ci] poll` seconds, and
tries again (from the sync, waiting for its turn) once the base on origin has
moved, or the held checks pass on the held commit. In that second case the
PR's head is unchanged and its checks still show the old failure, so its
failed Actions jobs are re-run once more, outside `[ci] reruns`. A job seeing
the base move lets every job held on the older commit go at once, so they
take their turns in arrival order. When only some failures are the base's,
the merger runs and its message names them as not the branch's to fix; when
the base has no checks, the read fails or its checks never finish, the merge
step goes on as if it hadn't looked. The hold lives in memory
(`merge_hold` on the job), like `merge_phase`; `[merge] fix_attempts` is
counted across holds. Each queue refresh also reads the base branch's checks
into the repository's state (`base_checks`), keeping the last result marked
`stale` when a read fails. This only works if the checks also run on pushes
to the base branch.

**Humans approve by merging.** `auto_merge` is off by default: APPROVE marks
the PR ready and labels the issue `factory:approved`. An approved PR can then
be merged with the Merge button in the UI, which sends the job to the merge
step described above, or merged on GitHub directly, where the factory waits
for nothing. ESCALATE posts the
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
wrote what and when), and `merging` checks when the job's turn comes and
again after the checks pass, just before merging, starting a feedback round
in place of the merge if there is any. Once a PR feedback round is pushed, the builder's log is posted back on
the PR. A PR merged on GitHub at any
point ends its job on the next queue refresh; a PR closed without merging
ends it as `rejected`, without commenting.

**Some paths always need a human.** `escalate_paths` lists files (CI config,
lockfiles, Dockerfiles, migrations by default) whose change the orchestrator
sends to `needs-human` at the approve step, whatever the approver decides and
even with `auto_merge`. Whether a branch touches such a file is a fact, so
Python checks it after the approver runs, with rename detection off so a file
moved in or out still counts; the approver's judgement covers what a path
can't express. The forced `decision.md` lists the matching files under
`## For the human` and keeps the approver's own decision under
`## Approver's view`. Unlike `protected_paths`, these files may change: the
branch is pushed and only the merge waits for a person. That person's
**Approve & merge** (offered only when the approve step escalated, for
`escalate_paths` or the approver's ESCALATE) records who approved which
commit in `approval` and sends the job through the normal merge step, with no
further review. The approval belongs to that branch: every feedback round and
any later move to `needs-human` clears it. Because the merger may still edit
the branch, a job a person approved has the merger's work checked again: the
result is compared with git's own merge of the pre-merger head and the base
(`git merge-tree`), so what the base brings in cleanly doesn't count and any
conflict resolution does. If a changed file matches `escalate_paths`, the
merger's commits are pushed and the job goes back to `needs-human` from the
merge step, where only Feedback or Reject remain. Just before merging, the
merge step also checks that the head it merges still contains the approved
commit (is it, or descends from it). If the branch was rewritten or replaced
after the approval, it doesn't merge: the job goes back to `needs-human`
(`approved-commit-gone`), again with only Feedback or Reject.

**Restarts and failures.** Jobs in a running stage when the server stops are
marked interrupted. If the server died without ending what a run left running,
startup ends it: for each run it marks interrupted, it finds the processes by
the mark and samples kept on the run, as at a run's end, and ends them all with
one grace period (older runs, with nothing kept, are left alone). A step that fails (agent error, budget cap, git refusal)
leaves the job in its stage with `error` set, and **Resume** reruns that
step. Review resumes only the reviewers whose file is missing. Cancel kills
the job's process group and parks it as `cancelled`, remembering where to
resume. Pause doesn't kill anything: it sets `pause_requested`, and when the
running step moves the job on, `_drive` parks it as `paused` with
`resume_stage` set to the stage it would have started next, so no work or
tokens are lost and the slot is freed. A step that ends in a waiting stage or
with an error drops the request; a shutdown keeps it. `merging` can't be
paused, but `store.pause` checks the move from the step that ran, so a pause
during approve holds the job before merging.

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
lookup that fails all keep blocking. Auto-refresh's checks (on the timer,
after a job finishes) and the start that follows filing a follow-up skip a blocked issue without using a slot, and doesn't restart a
blocked `needs-info` or `on-hold` job. The queue is ordered prerequisites first, lowest
number on ties, so with no declarations it is still issue-number order.
Issues that require each other in a cycle raise one notice, and those edges
are ignored. Run on a single issue overrides a block (the UI asks first): a
person who chooses to start it early knows something the declaration doesn't.
A merge on GitHub starts the dependent at Auto-refresh's next check; with
Auto-refresh off, nothing starts it but Run. The same declarations order the
merge queue: a job copies them into `requires` when it is created (and again
when intake puts it on hold, below), and its
merge waits for those issues' jobs (see "Approved jobs merge one at a time").

**Intake waits instead of asking when an issue builds on unmerged work.**
A request for input is where a job stops moving: it does nothing until a
person comes back, so the factory should ask as little as it safely can. One
kind of question isn't a person's to answer at all: "this needs the code from
#N, which isn't merged; what should I do?" The answer is "wait for #N", and
the dependency mechanism above already knows how. So intake has a fourth decision, `WAIT`, with the issue numbers in
`waits_for`. `_hold` appends a `Depends on #N` line to the issue's body (a
`gh issue edit` by the operator's account, so `unapproved_edits` doesn't count
it), comments `### Factory intake: WAIT`, sets `requires` on the job and moves
it to `on-hold`. From then on the issue is an ordinary blocked issue: its
queue entry has `job: null` and `held: <job id>`, the board shows it in the
Queue column, and `_fill` sends the same job back to intake once nothing
blocks it. The WAIT decision is kept as `intake-<k>.md`, as an earlier
question would be. Run on the issue (`resume`) is the operator saying not to
wait, and intake's next prompt says so. An on-hold job whose issue is closed
or unlabelled is ended as rejected at the next refresh, since nothing would
ever restart it.

Intake could not have made this decision before, because it has only Read,
Grep and Glob in the main checkout: it saw neither other jobs nor what had
merged on `origin/<base>`. So its prompt now carries the store's unfinished
jobs (issue, title, stage, PR, branch) as quoted data.

For what has merged, the orchestrator keeps the main checkout itself up to
date (`sync_checkout`, on by default). The factory merges into
`origin/<base>`, but the operator's checkout used to stay where it was last
pulled, so intake judged issues against old files, and a server that runs
from the checkout didn't see merged code on disk. After a merge, at the end
of each queue refresh and before each intake run, `gitops.update_checkout`
fetches and fast-forwards the local `<base>`: `merge --ff-only` when it is
checked out, `fetch origin <base>:<base>` when another branch is. That is
all it does there: no merge commit, rebase, reset, stash, branch switch or
push, because the checkout is the operator's. Uncommitted and untracked
files stay as they are. When the operator's own commits or files are in the
way, or a merge or rebase is in progress, it leaves the checkout alone and
says once per reason what to fix. One update runs at a time, and none starts
while an intake run reads the checkout: a refresh or merge that arrives then
is remembered and runs when the last intake run ends. When an update changes
the factory's own package, it says once that the server should be restarted;
it never restarts itself.

The fast-forward can't always happen, so after it, intake's prompt also
lists up to 20 subjects of the commits on `origin/<base>` that the checkout
still lacks, as quoted data. With the default setting and a clean checkout
that list is empty. A replay never touches the checkout and gets no commit
list: it judges the commit the original started from.

What can go wrong, and what bounds it. Intake's prompt names the other jobs
only by title, stage, PR and branch, so it can wait for the wrong thing, and
an on-hold job notifies nobody: a wrong WAIT is a silent delay until someone looks at
the queue. `_hold` therefore only waits for work that can still merge
(`HOLD_KINDS`: an issue in the queue, approved or not, or an open issue
outside it). For anything else (merged, closed, rejected, or a number that
is not an issue, such as a pull request's) intake is told so and decides
again, once. An intake that still says WAIT for nothing, or that has said
WAIT more than `MAX_WAITS` (3) times for one job, is the only case that
falls back to `needs-info`, with a question the factory writes. Two costs
remain: each hold is an extra intake run, and the factory now edits an
issue's description, which it never did before. The line it adds is built
from validated integers only. An open issue outside the queue is accepted as
something to wait for although the factory will never build it; a person has
to label it, merge its work or press Run.

**Intake settles open questions itself.** The other source of questions was
intake's `NEEDS-INFO`, which the old prompt allowed whenever only the author
could make a decision that blocked the work and the code didn't settle it.
A question stops the job until a person comes back to it, and that wait
usually costs more than a choice that turns out wrong: everything the factory
builds is reviewed, the PR waits for a human merge by default, and a merged
change can be changed or reverted. So the prompt now
makes `NEEDS-INFO` a last resort (the request can't be understood at all, or
needs a fact nobody can reasonably choose: an account, a credential, which of
two unrelated things is meant). Otherwise intake takes the most sensible
reading, preferring the safer, smaller, easier-to-undo option that matches
how the project does similar things, and writes each choice in a new output
field, `assumptions`: the question, the answer chosen, and why. They go into
`intake.md` under `## Assumptions` and into the ACCEPT comment on the issue.
The spec writer is told to write the spec to them and not reopen them, and
the approver not to escalate over one but to name them in its summary, so
the same question doesn't come back further down the pipeline and stop the
job there. An assumption picks between readings of what was asked.
It must not add work.

The trade is plain: a job can now be built on a reading the author didn't
mean, and nobody is asked first. What makes that acceptable is that the
choice is written where a person will see it (the issue, `intake.md`, the
approver's summary) and that feedback on the PR or the job overrides the
spec. With `auto_merge` on, a wrong assumption can merge before anyone reads
it; that is the setting's existing risk, not a new one, but this change
leans on it harder. A comment on the issue is not a way to overrule one once
the job is past intake: `issue.md` is rewritten only when intake runs again.
This is a prompt change plus a field. Nothing in Python stops intake from
asking, and nothing checks that an assumption is a small one.

**The operator can reorder the queue.** Dragging a Queue card, or its Move
up/Move down buttons, posts the column's new order to
`POST …/queue/order`, and the server keeps it in `factory/queue-order.json`
(a JSON array of issue numbers, written atomically, deleted when empty,
gitignored like `factory/jobs/`). It lives on the server, not in the browser,
because Auto-refresh's checks read it: they run without a
page open, other windows must agree, and it has to survive a restart.
`refresh_issues` puts the saved issues that are still queued first, in saved
order, then everything else in start order, and prunes numbers that got a
job or left the queue. `_fill` is unchanged, so a card dropped above its
prerequisite still waits: the order says what to try first, dependencies say
what may start. Saving the order makes no GitHub call; it reorders the
issues the last refresh read, and is refused until a refresh has happened,
so it can't wipe a saved order by seeing nothing queued.

**Auto-refresh is the one way the queue starts by itself.** Each repository
has an on/off state, a toggle in the top bar (`POST …/queue/auto`). It replaced a
button that re-read the queue, one that worked through it once and stopped,
and a timer that could be set only at startup: three overlapping ways to say
"keep the queue moving". While it is on, one
background task runs a check at once and then every interval after the last
check finished, and `_finished` runs a check in the background whenever a job
stops, so a freed slot is filled without waiting for the timer. A check is
`_fill` under the lock: it refreshes the queue, notices PRs merged on GitHub,
reopens `needs-info` jobs whose author replied and `on-hold` jobs whose
dependencies have merged, and starts new jobs up to `concurrency`. A check
never restarts a job with `error` set, including jobs marked interrupted at
startup: a timer that retried failures would keep paying for a broken job, so
only a human's Resume retries one. Checks record no actor. While it is off,
nothing new starts unless someone presses Run on an issue, but jobs that exist
always run to their end. Turning it off doesn't interrupt a check in progress
(it finishes, then the loop exits); a sleeping loop is cancelled at once, and
there is never more than one loop. Jobs cancelled by `shutdown` start no check.

A full check makes several GitHub calls, so its interval can't shrink far enough
for a newly labelled issue to start promptly. `[watch] issues_interval` (0:
off, at least 5) adds **quick checks** to the same loop, between full checks:
`_quick_fill`, under the same lock, makes one call (the queued issue list),
rebuilds the queue with `_rebuild_queue` (shared with `refresh_issues`) and
starts jobs for issues that have none. It reads no PRs, takes no feedback,
touches no `needs-info` or `on-hold` job, restarts nothing and doesn't move
`checked_at`; with nothing new it publishes nothing. Answers about required
issues outside the queue are kept in `_outside` between checks: a full check
reads them afresh, a quick check looks up only ones it hasn't seen. The loop
measures the full interval from the end of its own full check on
`watch_clock` (monotonic), so quick checks never delay a full one: the last
wait is shortened. A failed check of either kind pauses quick checks until
one succeeds, and a failing quick check gives one notice per run of failures.
An interval at or above the full one has no effect and shows as 0 in `auto`.
Filing a follow-up runs no check: it only runs a quick check's start loop
(`_start_queued`) on the queue it already holds (see follow-ups below).

**Polling costs nothing while nothing changes.** `gh issue list` makes two
GraphQL calls, so a list every 7 seconds spent about a fifth of an account's
5,000 points an hour, per repository. Whatever is polled is now read over REST by
`GitHub._read`, which sends the last answer's ETag: "304 Not Modified" isn't
counted. REST has a limit of its own, so this also leaves the GraphQL one to
the calls that change things. Three details matter. A full page is always
followed by a look at the next one, since an unchanged page doesn't say that
another was added. One list of open PRs replaces a read per PR; only a PR
missing from it is looked up. And a check's workflow is named through the
workflow list, because a run's own `name` is its title when the workflow sets
`run-name`, and `[ci] wait_for` matches names. The merge gate itself
(`pr_checks`) still reads GitHub's own roll-up for the PR with `gh pr view`:
only the merge at the head of the line polls it.

**The API limit belongs to the account.** So the hub gives its repositories one
`Budget` (`budget.py`). It reads what is left from the headers of GitHub's
answers, and every five minutes asks for the GraphQL limit, which `gh`'s own
commands don't show (`gh api rate_limit` disagreed with the headers, so it isn't
used). Below a tenth of either limit, polling slows down. A refused call starts a
pause until the reset time, or a growing one when GitHub gives none (its
secondary limits). Who waits differs: a job's task is `patient`, a context
variable, so its calls wait and are made again instead of stopping the job with
an error, and the clock for `[ci] timeout` stands still; a check or a click
holds the factory's lock or a person's attention, so it fails at once and says
when to try again. A refusal never counts against an issue: it doesn't mark one
as unapproved.

The state is per repository, in `factory/auto-refresh.json` (`{"on": bool}`,
written atomically, gitignored), so it survives a restart and every window
agrees: each change and each successful check publishes an `auto` event. With
nothing saved, `[watch] interval` > 0 means on. `factory serve --watch` (on) or
`--watch 0` (off) overrides the saved state for one run without writing it.
The interval comes from `--watch N`, else `[watch] interval`, else 60; it is a
whole number of seconds, at least 30, so the factory doesn't hammer GitHub,
and anything else is refused at startup rather than adjusted. A check that
fails (no network, `gh` logged out) becomes a notice in the UI, and the next
check runs as usual. Opening or reloading the page still re-reads the queue
once (`POST …/queue/refresh`), which starts nothing.

**Replay measures a change against a past job.** Every job records the
commit its worktree started from (`base_sha`). `factory replay <job>` re-runs
that job's `issue.md` from `base_sha` with today's prompts and config, then
writes a report comparing the two runs. A replay must never push, merge or
touch GitHub, but it should exercise the same pipeline code as a real job. So
isolation comes from stand-ins, not `if replay` checks in the steps:
`ReplayFactory` (`replay.py`) overrides small `Factory` hooks (the job folder,
`base_ref`, the base sync, worktree creation, push, remote-branch deletion, merge), and a
`RecordingGitHub` writes every would-be GitHub write to `skipped.jsonl`. Its
low-level `_gh` raises, so a call nobody thought of fails loudly instead of
reaching GitHub. Comparisons that real jobs make against `origin/<base>`
(commits ahead, protected paths, the leak scan, the agents' base line) go
through `base_ref`, which for a replay is `base_sha`, because `origin/<base>`
has moved on since the original ran.

**Agents suggest follow-ups; the operator files them from the board.** Agents notice work outside
their job, and a note in a round log or a review's `notes` is soon lost. So
the builder, reviewers and approver return a `follow_ups` list (at most three,
usually none) in their structured output. The orchestrator keeps the items on
the job and in `follow-ups.md`, skipping titles the job already has, and the
board lists the open ones under **Next steps**. **File issue** makes
the server call `gh issue create` with the title, a quoted body and the queue
label, record the issue on the follow-up and put it in the queue at once. No
link has to fit a URL, so the body isn't capped below GitHub's own limit.
**Open issue** keeps the older path for a suggestion worth editing first: it
opens GitHub's new-issue page pre-filled with the same title, body and label
(a link capped at 8000 characters), changes nothing on the board, and nothing
is filed until the operator submits that page. The
factory never files a suggestion by itself: an agent's text would otherwise
become a labelled issue, and so the factory's next job, with no human reading
it first. The click on the board is that human step. A follow-up is filed at
most once (a lock, and a filed one can't be restored). The factory already
knows the new issue's number, URL, title, body, label and author (the
operator's login, read before the create), so no GitHub call follows the
create: `_rebuild_queue` adds the issue last in the queue from what was sent,
and the Queue column shows it at once, whether Auto-refresh is on or off. A
required issue that would need a lookup counts as unknown until the next check
reads it. With Auto-refresh on, filing then runs the quick check's start loop
(`_start_queued`): the issues ahead start first, the new one starts if a slot is
still free, and nothing is reopened or restarted. GitHub's issue list lags
behind a create, so checks keep a filed issue queued until the list has shown
it once; from then on the list alone decides. If it never does within
`FILED_KEEP` (5 minutes on `watch_clock`), it leaves the queue with one notice.
GitHub's label event can lag too: for an issue filed less than
`LABEL_TIME_GRACE` (2 minutes) ago, an unknown label time is `LabelPending`, a
quiet refusal that sets no blocked reason, so the next check tries again; after
that, it blocks as for any issue, so the approval check still fails closed. Run
during the grace answers 409. Both are kept in memory only: after a restart the
issue arrives from GitHub's list like any other, with no grace. One click is a thin review, though, so the body starts with a hidden
`<!-- software-factory:follow-up -->` marker. `issue_markdown` then gives the
issue an "Agent-written" section in `issue.md`, and intake's prompt treats
such issues as untrusted: it checks their claims, gives a vague one the
narrowest reading still worth building (recorded as an assumption) or
rejects it, and rejects changes to the factory's own guardrails unless the
operator asked for them. It used to ask rather than guess. Asking was dropped
here too, for the same reason as for any issue: a question stops the job.
The narrowest reading, not the most sensible one, is what keeps the lower
trust. The marker can only lower trust, so anyone may add it. Follow-ups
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
second `factory serve` must never start one, whatever port it is given. An OS
lock (`flock` on `server.lock` in the machine folder) enforces this: `serve`
takes it before any repository loads and holds it until it exits, and writes
its pid, host, port and address into the file, with a `flags` record of the
`--host`, `--port`, `--tailnet` and `--watch` it was given (as given, not
resolved from config.toml), so the menu bar icon can start it again the same
way after an update. A second `serve` that can't
take it reads the port from the file, waits (up to about 30 seconds) for that
server to answer `/api/ping`, has it re-read the list, prints its address and
exits. The old check for a factory answering on the port stays, for servers
from before the lock. The lock's descriptor is close-on-exec, so an agent or
`tailscale serve` the server started never keeps it; a crash frees it. The file
is never deleted, so what it says may be stale: readers confirm with the ping.
`factory serve` runs the server in the background unless given `--foreground`.
The starter takes the lock itself, before it starts anything,
so of two starts at once the loser only hands over as above. While holding it,
the starter writes a record without a pid, moves `server.log` to `server.log.1`
(only the lock's holder ever rotates, so a running server's log is never moved),
and spawns the server in its own session writing to a new `server.log`, passing
the locked descriptor to it (a hidden `--lock-fd`): flock belongs to the open
file, so the lock passes to the child without a moment unheld. `factory stop`
signals only the process that holds the lock, by the pid it wrote, never a pid
from a file nobody holds; it sends SIGINT, as Ctrl+C would, waits until the
lock is free and the process gone, and never kills.

**The menu bar icon is a client, in its own process.** `factory serve` (or
`factory menubar` alone) puts an icon in the macOS menu bar that says whether the server is up, how many jobs
have a step running, and whether a job needs a person (amber) or something is
broken (red). It is a separate, detached process, not part of the server, so
it can say "off" when the server is stopped or has crashed, and start it
again. It knows only the server's HTTP API: it finds the port in
`server.lock`, confirms it with `/api/ping`, follows `/api/events` and keeps
its own copy of the hub snapshot, and acts through the same routes as the page
(merge, Auto-refresh) or by running `factory serve --background --no-menubar`
and `factory stop --yes --keep-menubar`. It follows the stream without `notify=1`, so it never
counts as an open page: the server keeps sending its own desktop notifications,
and the icon sends none. When the stream ends, or is silent for 15 seconds
(the server pings every 5), it goes off and reads `server.lock` again, so a
server that comes back on another port is found. One icon runs per machine,
held by its own `flock` on `menubar.lock`, passed to the detached child as the
server's lock is; the child writes its pid there once the icon is up, which is
what `factory menubar` waits for (and what an icon waits for when it hands the
same descriptor on to its successor after an update). PyObjC is an optional extra, imported only by
`menubar_app.py`, the thin AppKit layer; what the icon and menu say is worked
out in `menubar.py`, which imports no PyObjC and is tested anywhere. Its
**About Software Factory** item opens the standard macOS About panel (one,
non-modal) with the running commit's short hash and date, the author and a
link; when the server's `/api/ping` reports another `commit`, it shows both.
The date is looked up on a worker thread the first time About is chosen.

**To the user, the icon is the factory.** So `factory serve` starts the icon
once the server answers (a foreground server, from a thread it never waits
on), its **Quit Factory** stops the server and then quits, and `factory stop`
ends the icon too. `stop` finds the icon the way it finds the server: only when
another process holds `menubar.lock` does it send SIGTERM to the pid written
there, then wait for the lock to be free; it never signals a pid from a lock
nobody holds, and an icon that won't go is only a warning. The icon's own stops
(Quit Factory, and the restart after an update) pass a hidden `--keep-menubar`,
and its Start passes `--no-menubar`, so a restart never ends the icon or starts
a second one. Only Quit Factory stops the server from the icon: a crash, a
signal or a server ended with Ctrl+C leaves it running and showing "off".
Tests set `$FACTORY_MENUBAR` to a stand-in, so no test starts a real icon.

**The icon checks GitHub for a newer commit of the factory.** `updates.py`
(no PyObjC) reads the head of `main` of `stefanwebb/software-factory` with
`gh` and classes the icon's commit and the connected server's against it with
GitHub's compare: the same commit or `identical` is current, `behind` is out
of date, and `ahead`, `diverged` or a commit GitHub doesn't know (404/422) is
local work, which is never an update. A server that gives no commit counts as
behind. It compares the commits the two processes started from, never the
files of a checkout: `gitops.update_checkout` fast-forwards the files after a
merge while the server and the icon keep running the code they loaded, so the
files would say "up to date" about processes that aren't. The icon checks
once at start and on each connect to a server (a reconnect counts), on a
worker thread, one check at a time with at most one more queued; there is no
timer. A failed check (no `gh`, offline, signed out, rate-limited) changes
nothing and writes one line to `menubar.log`. The menu then shows exactly one
of **Check for updates…** or **Update to `<hash>`…**; an update only the
server needed stops showing once that server has gone. Both items check again
first.

**The icon installs an update only on an install it knows how to update.**
`selfupdate.py` (no PyObjC) works out once, at start, which kind of install is
running: a `uv tool` install of the GitHub repository with no pinned revision
(`direct_url.json` has a commit and no `requested_revision`, and `sys.prefix`
holds a `uv-receipt.toml` with that one requirement, unpinned), a checkout of
`main` whose `origin` is the GitHub repository and that runs from its own
`.venv`, or anything else. Anything else never shows **Update to…**: its dialog
says to update the install the way it was made. On the two others a newer
commit is offered behind an **Update** / **Cancel** confirmation that says what
happens to the server and its running jobs. The install runs on a worker thread,
one at a time, with the menu's Start and Quit Factory disabled: `uv tool upgrade
software-factory`, or `gitops.update_checkout` (fast-forward only, so nothing is
ever stashed or overwritten) and `uv sync --extra menubar`. When it worked and a
server was connected, the icon reads `server.lock`, runs `factory stop --yes
--keep-menubar`, and only if that stopped the server, `factory serve
--background --no-menubar` with the
lock's `flags` (or, for a server from before `flags`, its host and port). A stop
that fails leaves the server running; nothing is ever killed. The icon
remembers the installed commit so the same update isn't offered again, and, as
it keeps running the code it loaded, then hands over to a new icon on the
installed code: it starts the same detached child `factory menubar` starts,
passing it its own locked descriptor on `menubar.lock` (never released, so no
`factory menubar` started meanwhile can take it) and the last dialog to show,
and waits for the child's pid in the lock. Once it is there the old icon exits
with `os._exit`, not through Quit or `terminate_`, so the handover never touches
the server. If the child can't start, exits or isn't up in time, the old icon
ends it, writes its own pid back, keeps the lock and its dialog asks to restart
it by hand. Start, Stop and Quit stay disabled until the handover ends.

**The running commit is found once, at start.** `__version__` never changes,
so `revision.py` (no PyObjC; the server and the icon share it) says which
commit is running: a git install's `vcs_info.commit_id` from its
`direct_url.json`, else the `HEAD` of the checkout of this repository the
package sits in (its folder must be `<root>/src/software_factory` and the
root's `pyproject.toml` must name `software-factory`, so a factory installed
in another project's `.venv` never reports that project's `HEAD`), else
unknown. It is worked out at start and kept, because a checkout's `HEAD` moves
on while an old process keeps running the code it loaded: asking again later
would name code that isn't running.

**Installable, and only as a window.** A manifest, icons and a service worker
make the page installable as a desktop app. The service worker does one thing:
when a navigation fails because the server isn't running, it answers with a
cached page that says so and how to start it. It caches nothing else, because
a stale board is worse than none. The page still has no build step: the icons
are committed PNGs drawn by `scripts/make_icons.py`. They draw the logo, a
factory between curly braces, large in its tile: about 80% of the tile's width,
and in the maskable icon a little smaller, inside its safe circle.

**A phone gets the same page.** The page narrows in steps: at 1300, 1100 and 900 CSS px a desktop window loses
stats and stacks the job view; at 600 (a phone held upright), and at 900 wide and 500 tall (one turned sideways),
controls grow to a 44px tap target and the layout becomes a phone's. Anything wider than the screen (the board's
columns, tables, the graph and pipeline diagrams) scrolls inside its own container: the document never scrolls
sideways, so the top bar and the view tabs stay put and a phone never zooms out to fit.

**The editor gets the same page.** VS Code frames the page in an editor tab with `?embed=vscode` in the query;
navigation changes only the hash, so the mode lasts without storage. Embedded, the page drops the top bar for one
row of controls, skips the phone rules, notifications and the service worker, and takes the editor's theme colours
over `postMessage`. That channel is narrow on purpose: the page accepts messages only from its parent with a
`vscode-webview://` origin, reads them only as checked colours, and posts back (an outside link to open) only to the
origin of the last message it accepted. The browser and the editor run the same code, so a fix to one is a fix to
both. Questions are asked in the page rather than with `confirm`, which a webview silently answers "no".
The frame is the extension in `vscode/`: it points the iframe straight at the server found through `server.lock` and
`/api/ping`, with no proxy, and starts the server with `factory serve --background` only when someone presses Start,
so the server never lives and dies with the editor. Line comments written in the editor's diff of a job stay in the
extension (its `globalState`) until the job's page sends them with feedback: the server sees them only then, in the
feedback request, and the page asks for the comments of the job it shows rather than being told.

**Someone is told when a job needs them, once.** A job "needs you" when it
enters `needs-info`, `needs-human` or `approved`, or stops with an error
(`notify.needs_you`, mirrored by `needsYou` in the page; a test holds the two
together). An `on-hold` job doesn't: it waits for another job. An open page announces it with the browser's Notification API and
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
  can't be read, the issue isn't built either. The factory's own edit, the
  `Depends on #N` line added on an intake WAIT, is made by the operator's
  account and so doesn't count. The job records `label_at`,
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
  user`), and the factory won't push a branch that touches `forbidden_paths`.
- The factory merges a PR only after every check on the commit it merges has
  passed (`[ci] required`), and never pushes a branch that adds or changes
  a workflow (`.github/workflows/*` is in `forbidden_paths`). A merge made on GitHub itself
  is outside this; branch protection with required checks covers it.
- `[sandbox] loopback` is off by default. A role listed there can reach every
  service on this machine's loopback, the factory's own API included.
- The server binds to localhost, checks the `Host` header, and refuses writes
  that aren't JSON or come from another origin. The Settings view's writes
  (`POST /api/repos`, `/api/repos/remove`, `/api/settings`) also need a loopback
  `Host` and a loopback peer address, whatever `--host` allows: they decide
  where the server listens and which folders agents run in, and once `--host`
  opens the server up, a remote client can send any `Host` it likes.
- `factory serve --tailnet` shares the page on the machine's Tailscale tailnet by running a foreground
  `tailscale serve <port>` (never `funnel`, never `--bg`) as a child it stops on exit; a port already served is
  left alone. Sharing counts as started only when `tailscale serve status --json` lists the port, at the top level
  or under a `Foreground.<session>` (where a foreground serve shows up); the child's output is shown, never parsed.
  `start()` waits up to `SHARE_WAIT` for that; otherwise the share is pending, and the server prints
  `tailnet: not shared yet:` with what Tailscale said (such as the link to enable Serve) and a notice. A watcher
  thread then reports a later success (prints the address, starts answering the tailnet name, notice) or the
  child exiting (one line, stops answering it, notice); notices from that thread go through `Hub.announce`, which
  hops onto the server's loop. Where sharing stands (pending with Tailscale's lines, shared, or stopped with the
  reason) is also kept as `tailnet` in the hub snapshot, so a page opened later still shows it as a banner: a
  notice reaches only the pages connected at the time. The `Host` check then accepts exactly one more name, the machine's own tailnet
  name, only while sharing is confirmed; the binding, `allow_remote` and the `Origin` check don't change. Any
  Tailscale failure prints one line and serving carries on locally. With Funnel turned on anywhere in `tailscale serve status` it refuses to share, and the server refuses
  any request carrying Tailscale's `Tailscale-Funnel-Request` header, so the page never reaches the public internet.
  `tailscale serve` is a proxy on this machine, so what comes from the tailnet arrives from a loopback address
  with whatever `Host` its sender chose, and would pass for local. From the moment a share exists, pending or
  not, and for the rest of the server's life (`tailnet_locked`, held independently of the tailnet `Host`), the
  Settings view's writes are therefore refused from everywhere, this machine included: `factory add`, `factory remove` and
  `~/.software-factory/config.toml` still work.
