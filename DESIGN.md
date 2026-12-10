# Design

## Shape

| Piece | Where | Job |
|---|---|---|
| Queue | GitHub issues labelled `factory` | what to build |
| Orchestrator | `factory.py`, served by `server.py` | the pipeline as a state machine; every git and GitHub side effect |
| Agents | `prompts/*.md` + `roles.py` | one headless `claude -p` per step; each returns a typed verdict |
| Runner | `claude.py` | builds the command, streams stream-json to disk and the browser, extracts usage |
| Gate | `gate.py` | runs the main checkout's `factory/checks.sh` in the worktree; protected paths |
| State | `factory/jobs/<job>/` in the target repo | `job.json`, every step's Markdown file, every run's raw log |
| UI | `static/` | board, live console per run, files, usage, human actions |
| Exit | the PR | one per issue; its description carries the usage table |

Stages: `intake → spec → build → gate → review → approve → (merging) → merged`,
plus the waiting stages `needs-info`, `needs-human`, `approved`, `cancelled`
and the terminal `rejected`. The legal moves are `TRANSITIONS` in `store.py`.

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
   add/commit/restore/rm/mv, `checks.sh` and `builder_bash`.

Denials are reported in `permission_denials` and shown on the run in the UI.
Strict allowlists turned out to cost turns: agents tried shell one-liners,
were refused, and fell back to file tools. Auto mode avoids that.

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
or deletes a protected path.

**Humans approve by merging.** `auto_merge` is off by default: APPROVE marks
the PR ready and labels the issue `factory:approved`. An approved PR can then
be merged with the Merge button in the UI, which syncs with the base and
re-runs the gate before merging, or merged on GitHub. ESCALATE posts the
approver's question on the PR and labels `factory:needs-human`. From either
state, feedback in the UI starts another round with a fresh round budget, and
reject closes the PR and removes the labels. A PR merged on GitHub at any
point ends its job on the next queue refresh.

**Restarts and failures.** Jobs in a running stage when the server stops are
marked interrupted. A step that fails (agent error, budget cap, git refusal)
leaves the job in its stage with `error` set, and **Resume** reruns that
step. Review resumes only the reviewers whose file is missing. Cancel kills
the job's process group and parks it as `cancelled`, remembering where to
resume.

## Guardrails

- The `factory` label is the trust boundary; `run_issue` refuses unlabelled issues.
- Issue text is quoted into `issue.md` with only author and operator comments,
  and never pasted into a prompt.
- One PR per issue; at most `max_rounds` rounds before a human is asked.
- The server binds to localhost, checks the `Host` header, and refuses writes
  that aren't JSON or come from another origin.
