"""Agent roles: their prompts, tools, permission rules and output schemas.

Agents return their verdicts as structured output (`--json-schema`). The
orchestrator writes each step's markdown file from it, so only the builder
needs to write anything, and only inside its worktree.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path

from .claude import AgentSpec
from .config import Config, ConfigError

REVIEWERS = ("code", "security", "ux", "ui")
ROLES = ("intake", "spec-writer", "builder", *(f"reviewer-{r}" for r in REVIEWERS), "approver")

# ---- Output schemas ---------------------------------------------------------


def _str(desc: str) -> dict:
    return {"type": "string", "description": desc}


def _enum(*values: str) -> dict:
    return {"type": "string", "enum": list(values)}


def _obj(**props: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "properties": props, "required": list(props)}


SUMMARY = {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 5,
           "description": "3 to 5 short bullets a human can skim: what happened in this step and why"}

SCHEMAS: dict[str, dict] = {
    "intake": _obj(
        decision=_enum("ACCEPT", "NEEDS-INFO", "REJECT"),
        risk=_enum("low", "medium", "high"),
        surfaces={"type": "array", "items": _enum("ui", "security"), "uniqueItems": True},
        rescoped={"type": "boolean", "description": "true when scope differs from what the issue asked for"},
        summary=SUMMARY,
        scope=_str("For ACCEPT: the brief the spec writer follows, specific about behaviour, and what is left out. Otherwise empty."),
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
        log=_str("Markdown: what you did this round, and how you handled each gate failure, review finding or feedback point."),
        blocked=_str("For BLOCKED: exactly what blocks you. Otherwise empty."),
    ),
    "reviewer": _obj(
        verdict=_enum("PASS", "CHANGES"),
        summary=SUMMARY,
        findings={"type": "array", "items": _obj(location=_str("path:line"),
                                                 problem=_str("The problem and the fix you want"))},
        notes=_str("Non-blocking observations, or empty."),
    ),
    "approver": _obj(
        decision=_enum("APPROVE", "ESCALATE"),
        summary=SUMMARY,
        why=_str("Two or three sentences."),
        criteria={"type": "array", "items": _obj(criterion=_str("The acceptance criterion"),
                                                 met={"type": "boolean"},
                                                 how=_str("How you know"))},
        for_human=_str("For ESCALATE: the exact decision or check needed from a human, and the files to look at. Otherwise empty."),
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
GIT_WRITE = ["Bash(git add *)", "Bash(git commit *)", "Bash(git restore *)", "Bash(git rm *)", "Bash(git mv *)"]


def _abs_rule(tool: str, path: Path) -> str:
    """A permission rule for everything under an absolute path (`//` marks absolute)."""
    return f"{tool}(//{str(path).lstrip('/')}/**)"


def agent_spec(config: Config, role: str, model: str, worktree: Path | None) -> AgentSpec:
    perms = config["permissions"]
    if role == "intake":
        tools, allowed = list(READ), list(READ)
    elif role == "builder":
        assert worktree is not None
        tools = [*READ, "Edit", "Write", "Bash"]
        allowed = [*READ, _abs_rule("Edit", worktree), _abs_rule("Write", worktree), *GIT_READ, *GIT_WRITE,
                   "Bash(bash factory/checks.sh)", f"Bash(bash {config.paths.checks})",
                   *(f"Bash({p})" for p in perms.get("builder_bash", []))]
    else:
        tools, allowed = [*READ, "Bash"], [*READ, *GIT_READ]
    allowed += list(perms.get("extra_tools", []))
    mode = perms.get("mode", "auto")
    if mode not in PERMISSION_MODES:
        raise ConfigError(f"[permissions] mode must be one of {', '.join(PERMISSION_MODES)}, not {mode!r}")
    return AgentSpec(role=role, system_prompt=system_prompt(config, role), model=model, tools=tools,
                     allowed=allowed, schema=schema_for(role), budget=config.budget(role),
                     permission_mode=mode, disallowed=[*DENY, *perms.get("deny", [])])


# ---- Structured output → the step's Markdown file ---------------------------


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {s}" for s in items) or "- (none)"


def intake_md(o: dict) -> str:
    out = [f"DECISION: {o['decision']}", f"RISK: {o['risk']}",
           f"SURFACES: {', '.join(o['surfaces']) or 'none'}", f"RESCOPED: {'yes' if o['rescoped'] else 'no'}",
           "", "## Summary", _bullets(o["summary"])]
    if o["decision"] == "ACCEPT":
        out += ["", "## Scope", o["scope"].strip()]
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


def review_md(o: dict) -> str:
    findings = "\n".join(f"{i}. `{f['location']}` {f['problem']}" for i, f in enumerate(o["findings"], 1)) or "None."
    out = [f"VERDICT: {o['verdict']}", "", "## Summary", _bullets(o["summary"]), "", "## Findings", findings]
    if o["notes"].strip():
        out += ["", "## Notes", o["notes"].strip()]
    return "\n".join(out) + "\n"


def decision_md(o: dict) -> str:
    criteria = "\n".join(f"{i}. {c['criterion']}: {'met' if c['met'] else 'NOT met'}. {c['how']}"
                         for i, c in enumerate(o["criteria"], 1)) or "(none listed)"
    out = [o["decision"], "", "## Summary", _bullets(o["summary"]), "", "## Why", o["why"].strip(),
           "", "## Acceptance criteria", criteria]
    if o["decision"] == "ESCALATE":
        out += ["", "## For the human", o["for_human"].strip() or "(not given)"]
    return "\n".join(out) + "\n"
