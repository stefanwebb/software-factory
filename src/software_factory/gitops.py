"""The git operations the orchestrator performs itself. Agents never push."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .proc import CommandError, run


async def git(cwd: Path, *args: str, check: bool = True) -> str:
    return (await run(["git", *args], cwd, check=check)).stdout


async def create_worktree(repo: Path, worktree: Path, branch: str, base: str) -> None:
    await git(repo, "fetch", "origin", base)
    worktree.parent.mkdir(parents=True, exist_ok=True)
    if worktree.exists():
        return
    await git(repo, "worktree", "add", "-b", branch, str(worktree), f"origin/{base}")


async def add_worktree_at(repo: Path, worktree: Path, branch: str, commit: str) -> None:
    """A new worktree on a new branch at `commit`, with no fetch. Never reuses an existing path or branch."""
    if worktree.exists():
        raise FileExistsError(f"worktree {worktree} already exists")
    worktree.parent.mkdir(parents=True, exist_ok=True)
    await git(repo, "worktree", "add", "-b", branch, str(worktree), commit)


async def has_commit(repo: Path, sha: str) -> bool:
    return (await run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], repo, check=False)).code == 0


async def remove_worktree(repo: Path, worktree: Path, branch: str) -> None:
    if worktree.exists():
        await git(repo, "worktree", "remove", "--force", str(worktree), check=False)
    await git(repo, "worktree", "prune", check=False)
    await git(repo, "branch", "-D", branch, check=False)


async def current_branch(worktree: Path) -> str:
    return (await git(worktree, "branch", "--show-current")).strip()


async def head(worktree: Path) -> str:
    return (await git(worktree, "rev-parse", "HEAD")).strip()


async def rev_parse(worktree: Path, ref: str) -> str:
    return (await git(worktree, "rev-parse", ref)).strip()


async def fetch_base(worktree: Path, base: str) -> str:
    """Fetch the base from origin and return its commit."""
    await git(worktree, "fetch", "origin", base)
    return await rev_parse(worktree, f"origin/{base}")


async def dirty(worktree: Path) -> list[str]:
    return [line for line in (await git(worktree, "status", "--porcelain")).splitlines() if line.strip()]


async def commits_ahead(worktree: Path, base_ref: str) -> int:
    return int((await git(worktree, "rev-list", "--count", f"{base_ref}..HEAD")).strip())


async def push(worktree: Path, branch: str) -> None:
    await git(worktree, "push", "-u", "origin", f"HEAD:refs/heads/{branch}")


async def pushed_head(worktree: Path, branch: str) -> str | None:
    """The commit `origin` had for the branch at the last push or fetch; None if it was never pushed."""
    res = await run(["git", "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}"], worktree, check=False)
    return res.stdout.strip() or None


async def delete_remote_branch(repo: Path, branch: str) -> None:
    await git(repo, "push", "origin", "--delete", branch, check=False)


async def show_file(cwd: Path, ref: str, path: str) -> str | None:
    """The file at `path` as it is at `ref`, or None if it doesn't exist there."""
    res = await run(["git", "show", f"{ref}:{path}"], cwd, check=False)
    return res.stdout if res.code == 0 else None


async def changed_files(worktree: Path, base_ref: str, *, renames: bool = True) -> list[tuple[str, str]]:
    """(status letter, original path) for each file the branch changes vs. `base_ref`.

    With renames=False a rename shows as a deletion of the old path plus an addition of the new one.
    """
    # -z: paths come raw and NUL-separated, never quoted or escaped (core.quotePath), so patterns match them.
    out = await git(worktree, "diff", "--name-status", "-z", *([] if renames else ["--no-renames"]),
                    f"{base_ref}...HEAD")
    fields = out.split("\0")
    rows, i = [], 0
    while i + 1 < len(fields) and fields[i]:
        status = fields[i]
        rows.append((status[0], fields[i + 1]))
        i += 3 if status[0] in "RC" else 2
    return rows


async def merger_changes(worktree: Path, before: str, base_ref: str) -> list[str]:
    """The paths HEAD changes compared with git's own merge of `before` and `base_ref`: what the merger did.

    With conflicts, git's merge holds conflict markers, so any resolution of a conflicted file counts.
    """
    cmd = ["git", "merge-tree", "--write-tree", before, base_ref]
    res = await run(cmd, worktree, check=False)
    if res.code not in (0, 1):
        raise CommandError(cmd, res.code, res.stderr or res.stdout)
    tree = res.stdout.split("\n", 1)[0].strip()
    out = await git(worktree, "diff", "--name-only", "-z", "--no-renames", tree, "HEAD")
    return [p for p in out.split("\0") if p]


async def commit_of(cwd: Path, ref: str) -> str | None:
    """The commit `ref` points at, or None if it doesn't resolve to one."""
    res = await run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd, check=False)
    return (res.stdout.strip() or None) if res.code == 0 else None


async def merge_base(cwd: Path, a: str, b: str) -> str | None:
    res = await run(["git", "merge-base", a, b], cwd, check=False)
    return (res.stdout.strip() or None) if res.code == 0 else None


_STATUS = {"A": "added", "M": "modified", "T": "modified", "D": "deleted", "R": "renamed"}


def _parse_name_status(out: str) -> list[tuple[str, str | None, str]]:
    """(status, old path for a rename, path) from `diff --name-status -z`."""
    fields = out.split("\0")
    rows, i = [], 0
    while i + 1 < len(fields) and fields[i]:
        letter = fields[i][0]
        if letter in "RC":
            rows.append((_STATUS.get(letter, "renamed"), fields[i + 1], fields[i + 2]))
            i += 3
        else:
            rows.append((_STATUS.get(letter, "modified"), None, fields[i + 1]))
            i += 2
    return rows


def _parse_numstat(out: str) -> dict[str, tuple[int | None, int | None]]:
    """New path -> (additions, deletions) from `diff --numstat -z`; (None, None) for a binary file."""
    fields = out.split("\0")
    stats, i = {}, 0
    while i < len(fields) and fields[i]:
        adds, dels, path = fields[i].split("\t", 2)
        if path:
            i += 1
        else:  # a rename: the old and new paths follow as their own fields
            path = fields[i + 2]
            i += 3
        stats[path] = (None, None) if adds == "-" else (int(adds), int(dels))
    return stats


async def diff_stats(cwd: Path, base: str, head: str) -> list[dict]:
    """Each file `head` changes against `base`, in git's order, with its status and line counts."""
    opts = ["diff", "--no-ext-diff", "--no-color", "-M", "-z"]
    names = _parse_name_status(await git(cwd, *opts, "--name-status", base, head))
    stats = _parse_numstat(await git(cwd, *opts, "--numstat", base, head))
    files = []
    for status, old, path in names:
        adds, dels = stats.get(path, (None, None))
        files.append({"path": path, "old_path": old, "status": status,
                      "additions": adds, "deletions": dels, "binary": adds is None})
    return files


@dataclass
class Conflict:
    output: str
    paths: list[str]


async def sync_with_base(worktree: Path, base: str) -> Conflict | None:
    """Merge the latest base into the branch. Returns None, or the failed merge's output and unmerged paths."""
    await git(worktree, "fetch", "origin", base)
    try:
        await git(worktree, "merge", "--no-edit", f"origin/{base}")
    except CommandError as e:
        unmerged = await git(worktree, "diff", "--name-only", "--diff-filter=U", check=False)
        await git(worktree, "merge", "--abort", check=False)
        return Conflict(e.output, sorted({line.strip() for line in unmerged.splitlines() if line.strip()}))
    return None


async def is_ancestor(cwd: Path, ancestor: str, commit: str) -> bool:
    """Whether `ancestor` is `commit` or one of its ancestors."""
    return (await run(["git", "merge-base", "--is-ancestor", ancestor, commit], cwd, check=False)).code == 0


async def add_detached_worktree(repo: Path, worktree: Path, commit: str) -> None:
    """A worktree at `commit` with no branch, replacing whatever was left at `worktree` by an earlier one."""
    await remove_detached_worktree(repo, worktree)
    worktree.parent.mkdir(parents=True, exist_ok=True)
    await git(repo, "worktree", "add", "--detach", str(worktree), commit)


async def remove_detached_worktree(repo: Path, worktree: Path) -> None:
    if worktree.exists():
        await git(repo, "worktree", "remove", "--force", str(worktree), check=False)
    await git(repo, "worktree", "prune", check=False)


async def contains(worktree: Path, ref: str) -> bool:
    """Whether HEAD already has `ref` merged in."""
    return (await run(["git", "merge-base", "--is-ancestor", ref, "HEAD"], worktree, check=False)).code == 0


async def git_dirs(worktree: Path) -> tuple[Path, Path]:
    """(the worktree's own git dir, the repository's common git dir), both absolute."""
    out = await git(worktree, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    git_dir, common = out.strip().splitlines()
    return Path(git_dir).resolve(), Path(common).resolve()


async def commits_containing(worktree: Path, base_ref: str, secrets: list[str]) -> list[str]:
    """The branch's commits (vs. `base_ref`) whose message or files contain any of `secrets`."""
    revs = (await git(worktree, "rev-list", f"{base_ref}..HEAD")).split()
    if not revs or not secrets:
        return []
    hits = set()
    for rev in revs:
        message = await git(worktree, "show", "-s", "--format=%an%n%ae%n%B", rev)
        if any(s in message for s in secrets):
            hits.add(rev)
    args = [a for s in secrets for a in ("-e", s)]
    out = await git(worktree, "grep", "-F", "-l", *args, *revs, "--", check=False)
    hits.update(line.split(":", 1)[0] for line in out.splitlines() if ":" in line)
    return sorted(hits)


@dataclass
class CheckoutUpdate:
    """What `update_checkout` did to the main checkout's base branch."""
    outcome: str  # updated, current, no-branch, local-commits, files-in-way, busy, offline or failed
    old: str | None = None
    new: str | None = None
    behind: int = 0  # commits the local base lacks (local-commits, files-in-way)
    count: int = 0  # commits the update moved the base by
    files: list[str] = field(default_factory=list)  # the files in the way, as git names them
    changed: list[str] = field(default_factory=list)  # repo-relative paths the update changed
    detail: str = ""  # git's output, for failed


IN_PROGRESS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply", "index.lock")


async def operation_in_progress(repo: Path) -> bool:
    """Whether a merge, rebase, cherry-pick or bisect is under way in the checkout, or its index is locked."""
    out = await git(repo, "rev-parse", *(a for name in IN_PROGRESS for a in ("--git-path", name)))
    return any((repo / line).exists() for line in out.splitlines() if line.strip())


def _files_in_way(output: str) -> list[str]:
    """The tab-indented paths of git's "would be overwritten" lists, in git's order."""
    files, listing = [], False
    for line in output.splitlines():
        if "would be overwritten" in line:
            listing = True
        elif listing and line.startswith("\t"):
            files.append(line.strip())
        else:
            listing = False
    return files


async def update_checkout(repo: Path, base: str) -> CheckoutUpdate:
    """Bring the checkout's local `base` branch up to origin's, by fast-forward only. It never makes a merge
    commit, resets, stashes, switches or creates a branch: anything in the way is reported instead."""
    try:
        await git(repo, "fetch", "origin", base)
    except CommandError as e:
        return CheckoutUpdate("offline", detail=e.output)
    local = (await run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{base}"], repo,
                       check=False)).stdout.strip()
    if not local:
        return CheckoutUpdate("no-branch")
    if await operation_in_progress(repo):
        return CheckoutUpdate("busy")
    remote = await rev_parse(repo, f"refs/remotes/origin/{base}")
    if local == remote:
        return CheckoutUpdate("current", old=local, new=local)
    behind = int((await git(repo, "rev-list", "--count", f"{local}..{remote}")).strip())
    if (await run(["git", "merge-base", "--is-ancestor", local, remote], repo, check=False)).code != 0:
        return CheckoutUpdate("local-commits", old=local, new=remote, behind=behind)
    if await current_branch(repo) == base:
        res = await run(["git", "merge", "--ff-only", remote], repo, check=False, env={"LC_ALL": "C"})
        if res.code != 0:
            output = (res.stderr + res.stdout).strip()
            if files := _files_in_way(output):
                return CheckoutUpdate("files-in-way", old=local, new=remote, behind=behind, files=files)
            return CheckoutUpdate("failed", old=local, new=remote, behind=behind, detail=output)
    else:
        # No `+`: git refuses anything but a fast-forward, and a branch checked out in another worktree.
        res = await run(["git", "fetch", "origin", f"{base}:{base}"], repo, check=False)
        if res.code != 0:
            return CheckoutUpdate("failed", old=local, new=remote, behind=behind,
                                  detail=(res.stderr + res.stdout).strip())
    new = await rev_parse(repo, f"refs/heads/{base}")
    changed = [p for p in (await git(repo, "diff", "--name-only", "-z", local, new)).split("\0") if p]
    count = int((await git(repo, "rev-list", "--count", f"{local}..{new}")).strip())
    return CheckoutUpdate("updated", old=local, new=new, count=count, changed=changed)
