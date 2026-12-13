"""Run one agent as a headless Claude Code process and stream what it does.

Each run is

    claude -p --output-format stream-json --verbose
           --agents <one role> --agent <role> --model <model>
           --permission-mode auto|dontAsk
           [--fallback-model <[fallback_models] for the role>]
           --disallowedTools <never: git push, gh…> --allowedTools <pre-approved…>
           --json-schema <verdict schema> [--mcp-config <[mcp] config>] --strict-mcp-config
           --setting-sources user [<[claude] extra_args>]
           --session-id <new uuid> | --resume <builder session>

with the prompt on stdin. Every stream-json line is appended to the run's log
and handed to `emit`, which feeds the browser. The final `result` event gives
the structured verdict and the per-model token usage and cost.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .proc import terminate

if TYPE_CHECKING:
    from .sandbox import Launch

STREAM_LIMIT = 64 * 1024 * 1024
# Only user-scope settings: never .claude/settings(.local).json from the branch in the working directory.
SETTING_SOURCES = "user"


def child_env(**extra: str) -> dict[str, str]:
    """The environment for agents and checks: the factory's own venv and session don't leak in."""
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "VIRTUAL_ENV")}
    return env | extra


class AgentError(Exception):
    def __init__(self, message: str, outcome: RunOutcome | None = None):
        super().__init__(message)
        self.outcome = outcome


@dataclass
class AgentSpec:
    role: str
    system_prompt: str
    model: str
    tools: list[str]
    allowed: list[str]
    schema: dict
    budget: float | None = None
    permission_mode: str = "auto"
    disallowed: list[str] = field(default_factory=list)
    mcp_config: Path | None = None
    mcp_hosts: list[str] = field(default_factory=list)
    fallback_models: list[str] = field(default_factory=list)


@dataclass
class RunOutcome:
    session_id: str
    output: dict | None = None
    usage: dict[str, dict] = field(default_factory=dict)
    cumulative: dict[str, dict] = field(default_factory=dict)
    cost_usd: float = 0.0
    denials: list[dict] = field(default_factory=list)
    turns: int = 0
    error: str | None = None


def _usage(model_usage: dict) -> dict[str, dict]:
    return {
        model: {
            "input": int(u.get("inputTokens", 0)),
            "output": int(u.get("outputTokens", 0)),
            "cache_read": int(u.get("cacheReadInputTokens", 0)),
            "cache_write": int(u.get("cacheCreationInputTokens", 0)),
            "cost_usd": float(u.get("costUSD", 0.0)),
        }
        for model, u in (model_usage or {}).items()
    }


def _subtract(total: dict[str, dict], before: dict[str, dict]) -> dict[str, dict]:
    out = {}
    for model, u in total.items():
        prev = before.get(model, {})
        delta = {k: u[k] - prev.get(k, 0) for k in u}
        if any(delta.values()):
            out[model] = delta
    return out


def _tokens_from_messages(usages: dict[str, tuple[str, dict]]) -> dict[str, dict]:
    """Token counts (no price) from assistant messages, for runs that never sent a result."""
    out: dict[str, dict] = {}
    for model, u in usages.values():
        row = out.setdefault(model, {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "cost_usd": 0.0})
        row["input"] += u.get("input_tokens", 0)
        row["output"] += u.get("output_tokens", 0)
        row["cache_read"] += u.get("cache_read_input_tokens", 0)
        row["cache_write"] += u.get("cache_creation_input_tokens", 0)
    return out


def build_command(binary: str, spec: AgentSpec, session_id: str, resume: bool,
                  add_dirs: list[Path], extra_args: list[str]) -> list[str]:
    agent = {spec.role: {
        "description": f"Software factory {spec.role}",
        "prompt": spec.system_prompt,
        # --json-schema answers through the StructuredOutput tool, which an agent's
        # `tools` list would otherwise filter out.
        "tools": [*spec.tools, "StructuredOutput"],
        "model": spec.model,
    }}
    cmd = [binary, "-p", "--output-format", "stream-json", "--verbose",
           "--agents", json.dumps(agent), "--agent", spec.role, "--model", spec.model,
           "--permission-mode", spec.permission_mode, "--json-schema", json.dumps(spec.schema)]
    cmd += ["--resume", session_id] if resume else ["--session-id", session_id]
    for d in add_dirs:
        cmd += ["--add-dir", str(d)]
    if spec.budget is not None:
        cmd += ["--max-budget-usd", str(spec.budget)]
    if spec.fallback_models:
        cmd += ["--fallback-model", ",".join(spec.fallback_models)]
    if spec.mcp_config is not None:
        cmd += ["--mcp-config", str(spec.mcp_config)]  # variadic: ends at the next flag
    # Only the factory's MCP servers, ever: never a .mcp.json from the branch or the user's config.
    cmd += ["--strict-mcp-config"]
    cmd += ["--setting-sources", SETTING_SOURCES]
    cmd += list(extra_args)
    if spec.disallowed:
        cmd += ["--disallowedTools", *spec.disallowed]  # variadic: ends at the next flag
    cmd += ["--allowedTools", *spec.allowed]  # variadic, so it goes last
    return cmd


async def run_agent(
    *, binary: str, spec: AgentSpec, prompt: str, cwd: Path, session_id: str, resume: bool,
    add_dirs: list[Path], extra_args: list[str], emit: Callable[[dict], None], procs: set,
    outcome: RunOutcome, previous_cumulative: dict | None = None, launch: Launch | None = None,
) -> RunOutcome:
    """Run the agent to completion, filling `outcome` as it goes.

    Raises AgentError when the run fails, and lets CancelledError through when
    the job is cancelled; `outcome` then holds whatever usage was seen. With a
    `launch`, the run happens inside the sandbox runtime with its environment.
    """
    cmd = build_command(binary, spec, session_id, resume, add_dirs, extra_args)
    env = child_env()
    if launch is not None:
        cmd, env = launch.wrap(cmd), launch.env
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(cwd), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=env, limit=STREAM_LIMIT, start_new_session=True,
    )
    procs.add(proc)
    result: dict | None = None
    message_usage: dict[str, tuple[str, dict]] = {}
    stderr_tail: list[str] = []
    stderr_task: asyncio.Task | None = None
    record = emit

    async def read_stderr() -> None:
        assert proc.stderr
        while line := await proc.stderr.readline():
            text = line.decode(errors="replace").rstrip()
            stderr_tail.append(text)
            del stderr_tail[:-50]
            record({"type": "stderr", "text": text})

    try:
        assert proc.stdin and proc.stdout
        proc.stdin.write(prompt.encode())
        await proc.stdin.drain()
        proc.stdin.close()
        stderr_task = asyncio.create_task(read_stderr())
        while line := await proc.stdout.readline():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                record({"type": "stdout", "text": line.decode(errors="replace").rstrip()})
                continue
            record(event)
            if event.get("type") == "assistant":
                msg = event.get("message") or {}
                if msg.get("usage") and msg.get("id"):
                    message_usage[msg["id"]] = (msg.get("model", "unknown"), msg["usage"])
            elif event.get("type") == "result":
                result = event
        await stderr_task
        code = await proc.wait()
    except asyncio.CancelledError:
        await terminate(proc)
        if stderr_task:
            stderr_task.cancel()
        outcome.usage = _tokens_from_messages(message_usage)
        outcome.error = "cancelled"
        raise
    finally:
        procs.discard(proc)

    if result is None:
        outcome.usage = _tokens_from_messages(message_usage)
        outcome.error = f"claude exited {code} without a result: {' '.join(stderr_tail[-5:]) or 'no output'}"
        raise AgentError(outcome.error, outcome)

    outcome.cumulative = _usage(result.get("modelUsage") or {})
    if result.get("model_usage_since_last_result"):
        outcome.usage = _usage(result["model_usage_since_last_result"])
    elif resume and previous_cumulative:
        outcome.usage = _subtract(outcome.cumulative, previous_cumulative)
    else:
        outcome.usage = outcome.cumulative
    outcome.cost_usd = round(sum(u["cost_usd"] for u in outcome.usage.values()), 6)
    outcome.denials = result.get("permission_denials") or []
    outcome.turns = int(result.get("num_turns") or 0)
    outcome.output = result.get("structured_output")
    if result.get("is_error") or result.get("subtype") != "success":
        outcome.error = f"{result.get('subtype')}: {str(result.get('result') or '')[:500]}".rstrip(": ")
        raise AgentError(outcome.error, outcome)
    if not isinstance(outcome.output, dict):
        outcome.error = "the agent finished without structured output"
        raise AgentError(outcome.error, outcome)
    return outcome


# ---- Turning stream-json into compact items for the browser ----------------


def _clip(text: str, limit: int) -> str:
    text = text if isinstance(text, str) else json.dumps(text)
    return text if len(text) <= limit else text[:limit] + f"\n… ({len(text) - limit} more characters)"


def _tool_input(name: str, data: dict) -> str:
    for key in ("command", "file_path", "pattern", "path", "url", "query", "description"):
        if isinstance(data.get(key), str):
            extra = f"  ({data['description']})" if key == "command" and data.get("description") else ""
            return _clip(data[key], 600) + extra
    return _clip(json.dumps(data), 600)


def _result_text(content: Any) -> str:
    if isinstance(content, list):
        return "\n".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in content)
    return str(content or "")


def view(raw: dict) -> list[dict]:
    """Compact, display-ready items for one raw event. Unknown events show nothing."""
    kind = raw.get("type")
    if kind == "system" and raw.get("subtype") == "init":
        return [{"k": "system", "text": f"session {raw.get('session_id', '?')} · {raw.get('model', '?')} · "
                                        f"{raw.get('permissionMode', '?')} · tools: {', '.join(raw.get('tools') or [])}"}]
    if kind == "assistant":
        items = []
        for block in (raw.get("message") or {}).get("content") or []:
            t = block.get("type")
            if t == "text" and block.get("text", "").strip():
                items.append({"k": "text", "text": _clip(block["text"], 8000)})
            elif t == "thinking" and block.get("thinking", "").strip():
                items.append({"k": "thinking", "text": _clip(block["thinking"], 4000)})
            elif t == "tool_use":
                name = block.get("name", "?")
                if name == "StructuredOutput":
                    items.append({"k": "output", "text": _clip(json.dumps(block.get("input"), indent=2), 8000)})
                else:
                    items.append({"k": "tool", "name": name, "text": _tool_input(name, block.get("input") or {})})
        return items
    if kind == "user":
        content = (raw.get("message") or {}).get("content")
        if not isinstance(content, list):
            return []
        return [{"k": "result", "text": _clip(_result_text(b.get("content")), 1500), "error": bool(b.get("is_error"))}
                for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
    if kind == "result":
        cost = raw.get("total_cost_usd")
        bits = [raw.get("subtype", "?"), f"{raw.get('num_turns', '?')} turns"]
        if cost is not None:
            bits.append(f"${cost:.4f} session total")
        if raw.get("duration_ms"):
            bits.append(f"{raw['duration_ms'] / 1000:.0f}s")
        if raw.get("permission_denials"):
            bits.append(f"{len(raw['permission_denials'])} permission denials")
        return [{"k": "done", "text": " · ".join(bits), "error": bool(raw.get("is_error"))}]
    if kind in ("stderr", "stdout", "note"):
        return [{"k": kind, "text": raw.get("text", "")}]
    return []
