"""Token usage and API-equivalent spend per job, and the PR description sections.

Costs come from Claude Code itself: each run's `result` event reports, per
model, the tokens used and their price at list rates (`costUSD`). On a
subscription plan that's a measure of usage, not a bill.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

COST_START, COST_END = "<!-- factory:cost:start -->", "<!-- factory:cost:end -->"
SUMMARY_START, SUMMARY_END = "<!-- factory:summary:start -->", "<!-- factory:summary:end -->"
FIELDS = ("input", "output", "cache_read", "cache_write")


def totals(job: dict) -> dict:
    out = {k: 0 for k in FIELDS} | {"cost_usd": 0.0}
    for run in job["runs"]:
        for u in run.get("usage", {}).values():
            for k in FIELDS:
                out[k] += u.get(k, 0)
            out["cost_usd"] += u.get("cost_usd", 0.0)
    out["cost_usd"] = round(out["cost_usd"], 4)
    return out


def by_model(job: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for run in job["runs"]:
        for model, u in run.get("usage", {}).items():
            row = out.setdefault(model, {k: 0 for k in FIELDS} | {"cost_usd": 0.0})
            for k in FIELDS:
                row[k] += u.get(k, 0)
            row["cost_usd"] += u.get("cost_usd", 0.0)
    return out


def _n(x: int) -> str:
    return f"{x:,}"


def _usd(x: float) -> str:
    return f"${x:,.2f}" if x >= 0.995 or x == 0 else f"${x:.3f}"


def cost_section(job: dict) -> str:
    rows = []
    for run in job["runs"]:
        if run["kind"] != "agent":
            continue
        partial = run["status"] not in ("ok",)
        for model, u in run.get("usage", {}).items():
            note = f" ({run['status']})" if partial else ""
            rows.append(f"| {run['step']}{note} | {run['round'] or '–'} | {run['agent']} | `{model}` | "
                        f"{_n(u['input'])} | {_n(u['output'])} | {_n(u['cache_read'])} | {_n(u['cache_write'])} | "
                        f"{_usd(u['cost_usd'])} |")
    t = totals(job)
    models = by_model(job)
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        COST_START,
        "## Factory usage",
        "",
        f"**{_usd(t['cost_usd'])}** API-equivalent spend · "
        f"{_n(sum(t[k] for k in FIELDS))} tokens across {sum(1 for r in job['runs'] if r['kind'] == 'agent')} "
        f"agent runs",
        "",
        "| Step | Round | Agent | Model | Input | Output | Cache read | Cache write | Cost |",
        "|---|---|---|---|---:|---:|---:|---:|---:|",
        *rows,
        f"| **Total** | | | | **{_n(t['input'])}** | **{_n(t['output'])}** | **{_n(t['cache_read'])}** | "
        f"**{_n(t['cache_write'])}** | **{_usd(t['cost_usd'])}** |",
    ]
    if len(models) > 1:
        lines += ["", "By model: " + " · ".join(f"`{m}` {_usd(u['cost_usd'])}" for m, u in sorted(models.items()))]
    lines += [
        "",
        f"<sub>Priced by Claude Code at API list prices. On a subscription plan this measures usage, "
        f"not what you're billed. Runs that were cancelled or failed before finishing report tokens "
        f"but no price. Updated {when}, stage `{job['stage']}`, round {job['round']}.</sub>",
        COST_END,
    ]
    return "\n".join(lines)


def summary_section(bullets: list[str]) -> str:
    body = "\n".join(f"- {b}" for b in bullets) or "- (no summary yet)"
    return f"{SUMMARY_START}\n## Summary\n{body}\n{SUMMARY_END}"


def _replace(body: str, start: str, end: str, section: str) -> str:
    pattern = re.compile(re.escape(start) + r".*?" + re.escape(end), re.S)
    if pattern.search(body):
        return pattern.sub(lambda _: section, body, count=1)
    return body.rstrip() + "\n\n" + section + "\n"


def pr_body(current: str, job: dict, summary: list[str] | None) -> str:
    """The PR description with the factory's sections replaced; anything else is kept."""
    body = current or f"Closes #{job['issue']}\n"
    if summary is not None:
        body = _replace(body, SUMMARY_START, SUMMARY_END, summary_section(summary))
    return _replace(body, COST_START, COST_END, cost_section(job))
