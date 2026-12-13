"""The git operations the orchestrator performs itself. Agents never push."""

from __future__ import annotations

from dataclasses import dataclass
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
