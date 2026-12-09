"""The git operations the orchestrator performs itself. Agents never push."""

from __future__ import annotations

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


async def remove_worktree(repo: Path, worktree: Path, branch: str) -> None:
    if worktree.exists():
        await git(repo, "worktree", "remove", "--force", str(worktree), check=False)
    await git(repo, "worktree", "prune", check=False)
    await git(repo, "branch", "-D", branch, check=False)


async def current_branch(worktree: Path) -> str:
    return (await git(worktree, "branch", "--show-current")).strip()


async def head(worktree: Path) -> str:
    return (await git(worktree, "rev-parse", "HEAD")).strip()


async def dirty(worktree: Path) -> list[str]:
    return [line for line in (await git(worktree, "status", "--porcelain")).splitlines() if line.strip()]


async def commits_ahead(worktree: Path, base: str) -> int:
    return int((await git(worktree, "rev-list", "--count", f"origin/{base}..HEAD")).strip())


async def push(worktree: Path, branch: str) -> None:
    await git(worktree, "push", "-u", "origin", f"HEAD:refs/heads/{branch}")


async def delete_remote_branch(repo: Path, branch: str) -> None:
    await git(repo, "push", "origin", "--delete", branch, check=False)


async def changed_files(worktree: Path, base: str) -> list[tuple[str, str]]:
    """(status letter, original path) for each file the branch changes vs. the base."""
    out = await git(worktree, "diff", "--name-status", f"origin/{base}...HEAD")
    rows = []
    for line in out.splitlines():
        status, *paths = line.split("\t")
        if paths:
            rows.append((status[0], paths[0]))
    return rows


async def sync_with_base(worktree: Path, base: str) -> str | None:
    """Merge the latest base into the branch. Returns the conflict output, or None."""
    await git(worktree, "fetch", "origin", base)
    try:
        await git(worktree, "merge", "--no-edit", f"origin/{base}")
    except CommandError as e:
        await git(worktree, "merge", "--abort", check=False)
        return e.output
    return None
