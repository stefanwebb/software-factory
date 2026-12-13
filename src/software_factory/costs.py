"""Token usage and API-equivalent spend per job, and the PR description sections.

Costs come from Claude Code itself: each run's `result` event reports, per
model, the tokens used and their price at list rates (`costUSD`). On a
subscription plan that's a measure of usage, not a bill.
"""

from __future__ import annotations

import re
import statistics
from datetime import datetime, timedelta, timezone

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


PERIODS = {"all": None, "7d": 7, "30d": 30}
# "gate" and "merge-gate" are the local check runs of jobs from before the checks moved to the pull request.
STEP_ORDER = ("intake", "spec", "build", "gate", "review", "approve", "merge-gate", "ci", "merge")


def _parse(ts) -> datetime | None:
    if not isinstance(ts, str):
        return None
    try:
        when = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _entry(u) -> dict:
    """One usage entry's tokens per field and cost, tolerant of missing or odd values."""
    u = u if isinstance(u, dict) else {}
    out = {k: u.get(k) or 0 for k in FIELDS}
    out["cost_usd"] = u.get("cost_usd") or 0.0
    out["tokens"] = sum(out[k] for k in FIELDS)
    return out


def _run_figures(run: dict) -> dict:
    """A run's tokens per field, cost, whole seconds (None while unfinished) and whether it is unpriced."""
    usage = run.get("usage") or {}
    entries = [_entry(u) for u in usage.values()] if isinstance(usage, dict) else []
    out = {k: sum(e[k] for e in entries) for k in (*FIELDS, "tokens", "cost_usd")}
    started, ended = _parse(run.get("started")), _parse(run.get("ended"))
    out["seconds"] = max(0, round((ended - started).total_seconds())) if started and ended else None
    out["unpriced"] = out["tokens"] > 0 and out["cost_usd"] == 0
    return out


def _row(**keys) -> dict:
    return keys | {"runs": 0} | {k: 0 for k in FIELDS} | {"tokens": 0, "cost_usd": 0.0, "share": 0, "seconds": 0,
                                                          "median_seconds": None, "unpriced": 0, "_durations": []}


def _add(row: dict, figures: dict, counted: bool = True, priced: bool = True) -> None:
    """Add a run's figures to a row: `counted` the run and its time, `priced` its tokens, cost and unpriced flag."""
    if priced:
        for k in (*FIELDS, "tokens", "cost_usd"):
            row[k] += figures[k]
        row["unpriced"] += 1 if figures["unpriced"] else 0
    if counted:
        row["runs"] += 1
        if figures["seconds"] is not None:
            row["seconds"] += figures["seconds"]
            row["_durations"].append(figures["seconds"])


def _finish(row: dict, total_cost: float) -> dict:
    durations = row.pop("_durations")
    row["cost_usd"] = round(row["cost_usd"], 4)
    row["share"] = row["cost_usd"] / total_cost if total_cost else 0
    row["median_seconds"] = statistics.median(durations) if durations else None
    return row


def usage(jobs, period: str = "all", now: datetime | None = None) -> dict:
    """Every run's tokens, cost and time across `jobs`, by step, model, round and job, for one period.

    Each breakdown adds up to `total` (by model: runs, tokens, cost and seconds, not `unpriced`).
    """
    if period not in PERIODS:
        raise ValueError(f"unknown period {period!r}: use one of {', '.join(PERIODS)}")
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=PERIODS[period]) if PERIODS[period] else None
    total = _row()
    steps: dict[tuple, dict] = {}
    models: dict[str | None, dict] = {}
    rounds = {"before": _row(round="before"), "1": _row(round="1"), "later": _row(round="later")}
    by_job: dict[str, dict] = {}
    for job in jobs:
        for run in job.get("runs") or []:
            if cutoff:
                started = _parse(run.get("started"))
                if not started or started < cutoff:
                    continue
            figures = _run_figures(run)
            _add(total, figures)
            step = run.get("step") or "unknown"
            agent = (run.get("agent") or None) if step == "review" else None
            _add(steps.setdefault((step, agent), _row(step=step, agent=agent)), figures)
            n = run.get("round")
            n = n if isinstance(n, int) else 0
            _add(rounds["before" if n < 1 else "1" if n == 1 else "later"], figures)
            jid = job.get("id")
            _add(by_job.setdefault(jid, _row(id=jid, issue=job.get("issue"), title=job.get("title"),
                                             stage=job.get("stage"), rounds=job.get("round"))), figures)
            # the run and its time go to the model it was launched with, its tokens and cost to each model it used
            model = run.get("model") or None
            _add(models.setdefault(model, _row(model=model)), figures, priced=False)
            per_model = run.get("usage") or {}
            for name, u in (per_model.items() if isinstance(per_model, dict) else ()):
                e = _entry(u)
                e["unpriced"] = e["tokens"] > 0 and e["cost_usd"] == 0
                _add(models.setdefault(name or None, _row(model=name or None)), e, counted=False)
    total_cost = round(total["cost_usd"], 4)

    def finished(rows, key) -> list[dict]:
        return sorted((_finish(r, total_cost) for r in rows), key=key)

    def step_key(row: dict) -> tuple:
        step = row["step"]
        rank = STEP_ORDER.index(step) if step in STEP_ORDER else len(STEP_ORDER)
        return rank, step, row["agent"] or ""

    return {
        "period": period,
        "since": cutoff.strftime("%Y-%m-%dT%H:%M:%SZ") if cutoff else None,
        "total": _finish(total, total_cost),
        "by_step": finished(steps.values(), step_key),
        "by_model": finished(models.values(), lambda r: (r["model"] is None, -r["cost_usd"], r["model"] or "")),
        "by_round": [_finish(r, total_cost) for r in rounds.values()],
        "by_job": finished(by_job.values(), lambda r: (-r["cost_usd"], str(r["id"]))),
    }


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
