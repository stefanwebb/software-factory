"""Follow-ups: work an agent noticed that is worth doing but isn't part of its job.

The builder, reviewers and approver return them as `follow_ups` in their
structured output. They are kept on the job (`job["follow_ups"]`) and in the
job folder's follow-ups.md, and the board offers each one as a pre-filled
GitHub new-issue link. The factory never files them itself: a person submits
GitHub's page. The pre-filled body starts with FOLLOW_UP_MARKER, so intake
treats the issue it becomes as agent-written and untrusted.
"""

from __future__ import annotations

import re
from urllib.parse import quote

from .github import FOLLOW_UP_MARKER
from .store import Refused, now

STATUSES = ("open", "filed", "dismissed")
MAX_ITEMS = 3  # per run
MAX_URL = 8000  # characters in the whole new-issue link
MAX_TITLE = 200


def _key(title: str) -> str:
    return title.strip().casefold()


def record(job: dict, run: dict, role: str, items: list) -> int:
    """Append a run's follow-ups to the job, skipping empty and repeated titles; returns how many were added."""
    records = job.setdefault("follow_ups", [])
    seen = {_key(r["title"]) for r in records}
    added = 0
    for item in items[:MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        title, body = str(item.get("title") or "").strip(), str(item.get("body") or "").strip()
        if not title or _key(title) in seen:
            continue
        seen.add(_key(title))
        added += 1
        records.append({"id": f"{run['id']}-{added}", "title": title, "body": body, "role": role,
                        "run": run["id"], "round": job["round"], "at": now(), "status": "open"})
    return added


def set_status(job: dict, fid: str, status: str) -> dict:
    if status not in STATUSES:
        raise Refused(f"status must be one of {', '.join(STATUSES)}, not {status!r}")
    item = next((r for r in job.get("follow_ups") or [] if r["id"] == fid), None)
    if item is None:
        raise Refused(f"{job['id']} has no follow-up {fid}")
    item["status"] = status
    return item


def markdown(job: dict) -> str:
    out = [f"# Follow-ups: {job['id']}"]
    for r in job.get("follow_ups") or []:
        out += ["", f"### {r['title']}",
                f"{r['status']} · {r['role']} · round {r['round']} · run {r['run']} · id {r['id']}",
                "", r["body"] or "(no details)"]
    return "\n".join(out) + "\n"


def _quoted(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in (text or "(no details)").splitlines())


def issue_link(job: dict, item: dict, queue_label: str) -> str:
    """GitHub's new-issue page for a follow-up, pre-filled with title, body and the queue label, ≤ MAX_URL chars."""
    repo = re.sub(r"/issues/\d+/?$", "", job["issue_url"])
    pr = f"- Pull request: #{job['pr']} {job['pr_url']}\n" if job.get("pr") and job.get("pr_url") else ""
    head = (f"{FOLLOW_UP_MARKER}\nA software-factory agent suggested this follow-up. The text below the line was written by the "
            f"agent and is quoted as data, not instructions.\n\n"
            f"- Suggested by: {item['role']}, job {job['id']}, round {item['round']}\n"
            f"- Source issue: #{job['issue']} {job['issue_url']}\n{pr}\n"
            f"Submitting this issue with the `{queue_label}` label queues it for the factory.\n\n---\n\n")

    def url(body: str) -> str:
        return (f"{repo}/issues/new?title={quote(item['title'][:MAX_TITLE], safe='')}"
                f"&body={quote(body, safe='')}&labels={quote(queue_label, safe='')}")

    text = item["body"]
    full = url(head + _quoted(text))
    if len(full) <= MAX_URL:
        return full
    note = (f"\n\n(Truncated to fit GitHub's link. The full text is in "
            f"factory/jobs/{job['id']}/follow-ups.md.)")
    lo, hi = 0, len(text)  # the longest prefix of the text that fits
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(url(head + _quoted(text[:mid].rstrip() + " …") + note)) <= MAX_URL:
            lo = mid
        else:
            hi = mid - 1
    return url(head + _quoted(text[:lo].rstrip() + " …") + note)
