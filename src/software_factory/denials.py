"""Refused tool calls: why each was refused (`kind`), a short grouping key (`pattern`),
and every job's denials grouped by pattern for the Denials view.

    deny-rule   a `deny` rule (roles.DENY or [permissions] deny) matched the call
    allowlist   the run was in dontAsk mode and nothing pre-approved the call
    classifier  the run was in auto mode and Claude Code's classifier refused it

Pure functions: nothing here writes job.json or factory/config.toml.
"""

from __future__ import annotations

import fnmatch
import json
import posixpath
import re
import shlex
from typing import Any, Iterable

from . import roles

SECOND_WORD = {"git", "gh", "uv", "uvx", "npm", "npx", "pnpm", "yarn", "pip", "pip3", "poetry", "cargo", "go",
               "docker", "bun", "deno", "python", "python3"}
SEGMENT = re.compile(r"&&|\|\||;|\|")
ENV_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
RULE = re.compile(r"([^()\s]+)(?:\((.*)\))?", re.S)
COMMAND = re.compile(r'"command":\s*"((?:[^"\\]|\\.)*)')
REDACTED = "[redacted]"
MIN_FRAGMENT = 8


def rules(config: Any) -> list[str]:
    """The deny rules every agent runs with."""
    return [*roles.DENY, *config["permissions"].get("deny", [])]


def _command(tool_input: Any) -> str:
    cmd = tool_input.get("command") if isinstance(tool_input, dict) else None
    return cmd if isinstance(cmd, str) else ""


def _segments(command: str) -> list[str]:
    return [s.strip() for s in SEGMENT.split(command)]


def _drop_env(words: list[str]) -> list[str]:
    i = 0
    while i < len(words) and ENV_ASSIGN.match(words[i]):
        i += 1
    return words[i:]


def _rule_matches(rule: Any, tool: str, tool_input: Any) -> bool:
    if not isinstance(rule, str) or not (m := RULE.fullmatch(rule.strip())):
        return False
    name, spec = m.group(1), m.group(2)
    if name != tool:
        return False
    if spec is None:
        return True
    spec = spec.strip()
    if not spec:
        return False
    if tool == "Bash":
        prefix = None
        if spec.endswith(":*"):
            prefix = spec[:-2].strip()
        elif spec.endswith(" *"):
            prefix = spec[:-2].strip()
        target = " ".join(spec.split()) if prefix is None else " ".join(prefix.split())
        for seg in _segments(_command(tool_input)):
            norm = " ".join(_drop_env(seg.split()))
            if norm == target or (prefix is not None and norm.startswith(target + " ")):
                return True
        return False
    if not isinstance(tool_input, dict):
        return False
    value = next((tool_input[k] for k in ("file_path", "path", "url") if isinstance(tool_input.get(k), str)), None)
    if value is None:
        return False
    if spec.startswith("//"):
        spec = spec[1:]
    return fnmatch.fnmatchcase(value, spec)


def matches_deny(tool: str, tool_input: Any, rules: Iterable[str]) -> bool:
    """True when one of the deny rules matches this call."""
    return any(_rule_matches(r, tool, tool_input) for r in rules)


def pattern(tool: Any, tool_input: Any, rules: Iterable[str] = ()) -> str:
    """The grouping key: the tool name, or `Bash: <command words>` for Bash."""
    if not isinstance(tool, str) or not tool:
        return "unknown"
    if tool != "Bash":
        return tool
    segments = [s for s in _segments(_command(tool_input)) if s]
    if not segments:
        return "Bash"
    rules = list(rules)
    seg = next((s for s in segments if matches_deny("Bash", {"command": s}, rules)), segments[0])
    try:
        words = shlex.split(seg)
    except ValueError:
        words = seg.split()
    words = _drop_env(words)
    if not words or not (first := posixpath.basename(words[0])):
        return "Bash"
    key = [first]
    if first in SECOND_WORD and len(words) > 1:
        second = words[1]
        if first in ("python", "python3"):
            if second == "-m":
                key += words[1:3]
        elif not second.startswith("-"):
            key.append(second)
    return "Bash: " + " ".join(key)


def classify(tool: str, tool_input: Any, mode: str, rules: Iterable[str]) -> str:
    """Why the call was refused: deny-rule, allowlist or classifier."""
    if matches_deny(tool, tool_input, rules):
        return "deny-rule"
    return "allowlist" if mode == "dontAsk" else "classifier"


def redact(text: str, secrets: Iterable[str]) -> str:
    """Replace each secret, and a trailing prefix of one (a truncated secret), with [redacted]."""
    for secret in secrets:
        if not secret:
            continue
        text = text.replace(secret, REDACTED)
        for n in range(len(secret) - 1, MIN_FRAGMENT - 1, -1):
            if text.endswith(secret[:n]):
                text = text[:-n] + REDACTED
                break
    return text


def _classified(tool: Any, tool_input: Any, mode: str, rules: list[str]) -> dict:
    try:
        return {"kind": classify(tool, tool_input, mode, rules), "pattern": pattern(tool, tool_input, rules)}
    except Exception:
        return {"kind": "unknown", "pattern": tool if isinstance(tool, str) and tool else "unknown"}


def record(tool_name: Any, tool_input: Any, mode: str, rules: list[str], secrets: Iterable[str]) -> dict:
    """A denial as stored on a run; the input is redacted before it is cut to 300 characters."""
    return {"tool": tool_name, "input": redact(json.dumps(tool_input), secrets)[:300],
            **_classified(tool_name, tool_input, mode, rules)}


def _old_input(text: Any) -> Any:
    if not isinstance(text, str):
        return {}
    try:
        return json.loads(text)
    except ValueError:
        pass
    if m := COMMAND.search(text):
        try:
            return {"command": json.loads(f'"{m.group(1)}"')}
        except ValueError:
            return {"command": m.group(1)}
    return {}


def normalise(denial: dict, run_mode: str, rules: list[str]) -> dict:
    """A stored denial with `kind` and `pattern`, computed for records saved before they existed."""
    if denial.get("kind") and denial.get("pattern"):
        return denial
    computed = _classified(denial.get("tool"), _old_input(denial.get("input")), run_mode, rules)
    return {**denial, "kind": denial.get("kind") or computed["kind"],
            "pattern": denial.get("pattern") or computed["pattern"]}


def suggestion(group: dict) -> str | None:
    """A config line that would allow the pattern, or None."""
    if group["kind"] not in ("classifier", "allowlist") or not group["pattern"].startswith("Bash: "):
        return None
    words = group["pattern"].removeprefix("Bash: ")
    if group["roles"] and all(r == "builder" for r in group["roles"]):
        return f'add "{words} *" to [permissions] builder_bash'
    return f'add "Bash({words} *)" to [permissions] extra_tools'


def aggregate(jobs: Iterable[dict], mode: str, rules: list[str], secrets: Iterable[str]) -> list[dict]:
    """Every run's denials across the jobs, grouped by (kind, pattern), most frequent first."""
    secrets = list(secrets)
    groups: dict[tuple[str, str], dict] = {}
    for job in jobs:
        for run in job.get("runs", []):
            when = run.get("ended") or run.get("started") or ""
            for d in run.get("denials") or []:
                if not isinstance(d, dict):
                    continue
                d = normalise(d, run.get("permission_mode") or mode, rules)
                g = groups.setdefault((d["kind"], d["pattern"]), {
                    "pattern": d["pattern"], "kind": d["kind"], "count": 0, "_jobs": set(), "_roles": set(),
                    "example": "", "example_job": None, "last": None})
                g["count"] += 1
                g["_jobs"].add(job.get("id"))
                if run.get("agent"):
                    g["_roles"].add(run["agent"])
                if g["last"] is None or when >= g["last"]:
                    g.update(example=d.get("input") or "", example_job=job.get("id"), last=when)
    out = []
    for g in groups.values():
        g["jobs"], g["roles"] = len(g.pop("_jobs")), sorted(g.pop("_roles"))
        g["example"] = redact(str(g["example"]), secrets)
        g["suggestion"] = suggestion(g)
        out.append(g)
    return sorted(out, key=lambda g: (-g["count"], g["pattern"], g["kind"]))
