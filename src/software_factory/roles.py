"""Agent roles: their prompts, tools, permission rules and output schemas.

Agents return their verdicts as structured output (`--json-schema`). The
orchestrator writes each step's markdown file from it, so only the builder
and the merger write anything, and only inside the job's worktree.
"""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path
from urllib.parse import urlparse

from .claude import AgentSpec
from .config import Config, ConfigError
from .sandbox import WRITERS

REVIEWERS = ("code", "security", "ux", "ui")
ROLES = ("intake", "spec-writer", "builder", *(f"reviewer-{r}" for r in REVIEWERS), "approver", "merger")

# ---- Output schemas ---------------------------------------------------------


def _str(desc: str) -> dict:
    return {"type": "string", "description": desc}


def _enum(*values: str) -> dict:
    return {"type": "string", "enum": list(values)}


def _obj(**props: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "properties": props, "required": list(props)}


SUMMARY = {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 5,
           "description": "3 to 5 short bullets a human can skim: what happened in this step and why"}
FOLLOW_UPS = {"type": "array", "maxItems": 3,
              "items": _obj(title=_str("A short imperative issue title."),
                            body=_str("What to do, where (files) and why, readable on its own.")),
              "description": "Work worth doing that is not part of this job; usually empty. Not for blocking problems."}

SCHEMAS: dict[str, dict] = {
    "intake": _obj(
        decision=_enum("ACCEPT", "WAIT", "NEEDS-INFO", "REJECT"),
        risk=_enum("low", "medium", "high"),
        surfaces={"type": "array", "items": _enum("ui", "security"), "uniqueItems": True},
        rescoped={"type": "boolean", "description": "true when scope differs from what the issue asked for"},
        summary=SUMMARY,
        scope=_str("For ACCEPT: the brief the spec writer follows, specific about behaviour, and what is left out. Otherwise empty."),
        assumptions={"type": "array", "items": {"type": "string"},
                     "description": "For ACCEPT: each open question you settled yourself instead of asking, as one "
                                    "line: the question, then the answer you chose and why. Empty when there was none."},
        waits_for={"type": "array", "items": {"type": "integer"},
                   "description": "For WAIT: the numbers of the issues whose unmerged work this one builds on. Otherwise empty."},
        why=_str("Two or three sentences on the decision, citing the code you looked at."),
        questions={"type": "array", "items": {"type": "string"},
                   "description": "For NEEDS-INFO: the fewest questions that unblock the work. Otherwise empty."},
    ),
    "spec-writer": _obj(
        title=_str("Short imperative title for the pull request, under 70 characters."),
        summary=SUMMARY,
        spec=_str("The spec in Markdown, with the sections the prompt lists. No top-level heading."),
    ),
    "builder": _obj(
        status=_enum("READY", "BLOCKED"),
        summary=SUMMARY,
        changes=_str("Markdown: the files changed and what each change does."),
        acceptance={"type": "array", "items": _obj(criterion=_str("The criterion"),
                                                   met={"type": "boolean"},
                                                   evidence=_str("The command and its result, or what you observed"))},
        validation=_str("Markdown: the commands you ran and whether each passed."),
        log=_str("Markdown: what you did this round, and how you handled each review finding or feedback point."),
        blocked=_str("For BLOCKED: exactly what blocks you. Otherwise empty."),
        follow_ups=FOLLOW_UPS,
    ),
    "reviewer": _obj(
        verdict=_enum("PASS", "CHANGES"),
        summary=SUMMARY,
        findings={"type": "array", "items": _obj(location=_str("path:line"),
                                                 problem=_str("The problem and the fix you want"))},
        notes=_str("Non-blocking observations, or empty."),
        follow_ups=FOLLOW_UPS,
    ),
    "approver": _obj(
        decision=_enum("APPROVE", "ESCALATE"),
        summary=SUMMARY,
        why=_str("Two or three sentences."),
        criteria={"type": "array", "items": _obj(criterion=_str("The acceptance criterion"),
                                                 met={"type": "boolean"},
                                                 how=_str("How you know"))},
        for_human=_str("For ESCALATE: the exact decision or check needed from a human, and the files to look at. Otherwise empty."),
        follow_ups=FOLLOW_UPS,
    ),
    "merger": _obj(
        status=_enum("READY", "BLOCKED"),
        summary=SUMMARY,
        changes=_str("Markdown: the files changed and why. Empty when nothing changed."),
        log=_str("Markdown: what was wrong (the conflict or the failing check and its cause) and what you did about it."),
        blocked=_str("For BLOCKED: exactly what blocks you, and the decision a human must make. Otherwise empty."),
    ),
}


def schema_for(role: str) -> dict:
    return SCHEMAS["reviewer" if role.startswith("reviewer-") else role]


# ---- Prompts ----------------------------------------------------------------


def prompt_text(config: Config, name: str) -> str:
    """A role prompt: the project's factory/agents/<name>.md if present, else the packaged default."""
    override = config.paths.agents / f"{name}.md"
    if override.exists():
        return override.read_text()
    return resources.files("software_factory").joinpath(f"prompts/{name}.md").read_text()


def system_prompt(config: Config, role: str) -> str:
    return prompt_text(config, role).strip() + "\n\n" + prompt_text(config, "_common").strip() + "\n"


# ---- Tools and permissions --------------------------------------------------

READ = ["Read", "Grep", "Glob"]
GIT_READ = ["Bash(git diff *)", "Bash(git log *)", "Bash(git show *)", "Bash(git status *)",
            "Bash(git branch --show-current)", "Bash(git rev-parse *)"]
# Agents never push or talk to GitHub, whatever the permission mode.
DENY = ["Bash(git push)", "Bash(git push *)", "Bash(gh)", "Bash(gh *)"]
PERMISSION_MODES = ("auto", "dontAsk")
GIT_WRITE = ["Bash(git add *)", "Bash(git commit *)", "Bash(git restore *)", "Bash(git rm *)", "Bash(git mv *)",
             "Bash(git merge *)"]


def _abs_rule(tool: str, path: Path) -> str:
    """A permission rule for everything under an absolute path (`//` marks absolute)."""
    return f"{tool}(//{str(path).lstrip('/')}/**)"


def mcp_config(config: Config) -> Path | None:
    """The [mcp] servers file, read from the main checkout."""
    rel = config.data.get("mcp", {}).get("config", "")
    if not rel:
        return None
    path = (config.paths.repo / rel).resolve()
    if not path.is_file():
        raise ConfigError(f"[mcp] config {rel!r} doesn't exist")
    return path


def mcp_tools(config: Config, role: str) -> list[str]:
    """The MCP tools [mcp.tools] gives this role: `mcp__<server>` or `mcp__<server>__<tool>`."""
    table = config.data.get("mcp", {}).get("tools", {})
    if unknown := [r for r in table if r not in ROLES]:
        raise ConfigError(f"[mcp.tools] has unknown roles: {', '.join(unknown)} (roles: {', '.join(ROLES)})")
    tools = list(table.get(role, []))
    if bad := [t for t in tools if not t.startswith("mcp__") or not t.split("__")[1]]:
        raise ConfigError(f"[mcp.tools] {role}: not MCP tool names: {', '.join(bad)} (use mcp__<server>[__<tool>])")
    return tools


def mcp_hosts(path: Path, tools: list[str]) -> list[str]:
    """Hosts of the remote servers these tools belong to, for the sandbox's network allowlist."""
    try:
        servers = json.loads(path.read_text()).get("mcpServers", {})
    except (OSError, ValueError, AttributeError) as e:
        raise ConfigError(f"[mcp] config {path}: {e}") from e
    names = {t.split("__")[1] for t in tools}
    if missing := sorted(names - set(servers)):
        raise ConfigError(f"[mcp.tools] names servers that aren't in {path.name}: {', '.join(missing)}")
    return sorted({host for name in names if (host := urlparse(servers[name].get("url", "")).hostname)})


def agent_spec(config: Config, role: str, model: str, worktree: Path | None) -> AgentSpec:
    perms = config["permissions"]
    if role == "intake":
        tools, allowed = list(READ), list(READ)
    elif role in WRITERS:
        assert worktree is not None
        tools = [*READ, "Edit", "Write", "Bash"]
        allowed = [*READ, _abs_rule("Edit", worktree), _abs_rule("Write", worktree), *GIT_READ, *GIT_WRITE,
                   *(f"Bash({p})" for p in perms.get("builder_bash", []))]
    else:
        tools, allowed = [*READ, "Bash"], [*READ, *GIT_READ]
    allowed += list(perms.get("extra_tools", []))
    mcp_path, hosts = None, []
    if mcp := mcp_tools(config, role):
        mcp_path = mcp_config(config)
        if mcp_path is None:
            raise ConfigError(f"[mcp.tools] gives {role} MCP tools, but [mcp] config names no servers file")
        hosts = mcp_hosts(mcp_path, mcp)
        tools, allowed = [*tools, *mcp], [*allowed, *mcp]
    mode = perms.get("mode", "auto")
    if mode not in PERMISSION_MODES:
        raise ConfigError(f"[permissions] mode must be one of {', '.join(PERMISSION_MODES)}, not {mode!r}")
    return AgentSpec(role=role, system_prompt=system_prompt(config, role), model=model, tools=tools,
                     allowed=allowed, schema=schema_for(role), budget=config.budget(role),
                     permission_mode=mode, disallowed=[*DENY, *perms.get("deny", [])],
                     mcp_config=mcp_path, mcp_hosts=hosts, fallback_models=config.fallback_models(role, model))


# ---- Structured output → the step's Markdown file ---------------------------


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {s}" for s in items) or "- (none)"


def intake_md(o: dict) -> str:
    out = [f"DECISION: {o['decision']}", f"RISK: {o['risk']}",
           f"SURFACES: {', '.join(o['surfaces']) or 'none'}", f"RESCOPED: {'yes' if o['rescoped'] else 'no'}",
           "", "## Summary", _bullets(o["summary"])]
    if o["decision"] == "ACCEPT":
        out += ["", "## Scope", o["scope"].strip()]
        if assumptions := [a.strip() for a in o.get("assumptions") or [] if a.strip()]:
            out += ["", "## Assumptions",
                    "Intake settled these itself instead of asking. To change one, comment on the pull request: "
                    "the factory takes that as feedback for another round.", "", *(f"{i}. {a}" for i, a in enumerate(assumptions, 1))]
    if o["decision"] == "WAIT":
        out += ["", "## Waits for", _bullets([f"#{n}" for n in o.get("waits_for") or []])]
    out += ["", "## Why", o["why"].strip()]
    if o["decision"] == "NEEDS-INFO":
        out += ["", "## Questions", *(f"{i}. {q}" for i, q in enumerate(o["questions"], 1))]
    return "\n".join(out) + "\n"


def issue_comment(o: dict) -> str:
    """What intake posts on the issue: everything below the header, for the author."""
    return intake_md(o).split("\n\n", 1)[1]


def spec_md(o: dict) -> str:
    return f"# Spec: {o['title']}\n\n## Summary\n{_bullets(o['summary'])}\n\n{o['spec'].strip()}\n"


def build_md(o: dict, title: str, log: list[str]) -> str:
    criteria = "\n".join(f"{i}. [{'x' if c['met'] else ' '}] {c['criterion']}: {c['evidence']}"
                         for i, c in enumerate(o["acceptance"], 1)) or "(none listed)"
    out = [f"STATUS: {o['status']}", "", f"# Build: {title}", "", "## Summary", _bullets(o["summary"])]
    if o["status"] == "BLOCKED":
        out += ["", "## Blocked", o["blocked"].strip() or "(no reason given)"]
    out += ["", "## Changes", o["changes"].strip() or "(none)", "", "## Acceptance criteria", criteria,
            "", "## Validation", o["validation"].strip() or "(none)", "", "## Log", *log]
    return "\n".join(out) + "\n"


def merge_fix_md(o: dict, problem: str) -> str:
    """round-N/merge-fix-<k>.md: what the merger did about a conflict or failing checks."""
    out = [f"STATUS: {o['status']}", "", "## Problem", problem.strip(), "", "## Summary", _bullets(o["summary"])]
    if o["status"] == "BLOCKED":
        out += ["", "## Blocked", o["blocked"].strip() or "(no reason given)"]
    out += ["", "## Changes", o["changes"].strip() or "(none)", "", "## Log", o["log"].strip() or "(none)"]
    return "\n".join(out) + "\n"


def ci_md(verdict: str, head: str, checks: list[dict], seconds: int, log: str | None,
          missing: list[str] = (), rerun: str | None = None, note: str | None = None) -> str:
    """round-N/ci-<k>.md: what the pull request's checks said about one commit. `rerun` is the `## Re-run`
    section (what was done about failed jobs); `note` an extra summary line."""
    count = {state: sum(c["state"] == state for c in checks) for state in ("pass", "fail", "skip", "pending")}
    if verdict == "NONE":
        summary = f"No check was reported for {head[:7]} after {seconds}s"
    else:
        summary = (f"{len(checks)} check{'s' if len(checks) != 1 else ''} on {head[:7]} after {seconds}s: "
                   f"{count['pass']} passed, {count['fail']} failed, {count['skip']} skipped"
                   + (f", {count['pending']} unfinished" if count["pending"] else ""))
    out = [f"CI: {verdict}", f"COMMIT: {head}", "", "## Summary", f"- {summary}", *([f"- {note}"] if note else []),
           "", "## Checks",
           "\n".join(f"- {c['state']}: `{c['name']}`" + (f" {c['url']}" if c.get("url") else "")
                     for c in sorted(checks, key=lambda c: (c["state"] != "fail", c["name"]))) or "None."]
    if missing:
        out += ["", "## Never reported", *(f"- `{name}`" for name in missing)]
    if log:
        out += ["", "## Failed output", f"The failed checks' output is in {log}, next to this file."]
    if rerun:
        out += ["", "## Re-run", rerun]
    return "\n".join(out) + "\n"


def review_md(o: dict) -> str:
    findings = "\n".join(f"{i}. `{f['location']}` {f['problem']}" for i, f in enumerate(o["findings"], 1)) or "None."
    out = [f"VERDICT: {o['verdict']}", "", "## Summary", _bullets(o["summary"]), "", "## Findings", findings]
    if o["notes"].strip():
        out += ["", "## Notes", o["notes"].strip()]
    return "\n".join(out) + "\n"


def _criteria(o: dict) -> str:
    return "\n".join(f"{i}. {c['criterion']}: {'met' if c['met'] else 'NOT met'}. {c['how']}"
                     for i, c in enumerate(o["criteria"], 1)) or "(none listed)"


def decision_md(o: dict) -> str:
    out = [o["decision"], "", "## Summary", _bullets(o["summary"]), "", "## Why", o["why"].strip(),
           "", "## Acceptance criteria", _criteria(o)]
    if o["decision"] == "ESCALATE":
        out += ["", "## For the human", o["for_human"].strip() or "(not given)"]
    return "\n".join(out) + "\n"


def forced_decision_md(o: dict, hits: list[tuple[str, str, str]]) -> str:
    """decision.md when the branch changes files in escalate_paths: ESCALATE whatever the approver decided."""
    if o["decision"] == "ESCALATE":
        approver = f"The approver also escalated: {o['for_human'].strip() or '(not given)'}"
    else:
        approver = f"The approver's own decision was {o['decision']}; its assessment is below."
    out = ["ESCALATE", "", "## Summary",
           f"- Escalation forced by `escalate_paths`: {len(hits)} changed file(s) need a human",
           f"- Approver's decision: {o['decision']}", "",
           "## For the human",
           "Escalation forced by configuration: this branch changes files that match `escalate_paths` in "
           "factory/config.toml, so a human must decide whatever the approver says.", "",
           *(f"- `{status} {path}` (matches `{pattern}`)" for status, path, pattern in hits), "",
           approver, "",
           "## Approver's view", f"Decision: {o['decision']}", "",
           "### Summary", _bullets(o["summary"]), "", "### Why", o["why"].strip(), "",
           "### Acceptance criteria", _criteria(o)]
    return "\n".join(out) + "\n"
