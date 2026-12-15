"""The path rules a job's branch is held to: protected, forbidden and escalate paths.

The orchestrator checks the first two before it pushes a builder's or merger's
work: it won't push a branch that modifies or deletes a protected path, or
adds, modifies, deletes or renames a forbidden one (by default anything under
.claude/). Escalate paths are checked at the approve step, and in the merger's work on a job a person
approved despite them.
"""

from __future__ import annotations

import fnmatch
from pathlib import Path

from . import gitops
from .config import Config


async def protected_changes(config: Config, worktree: Path, base_ref: str) -> list[str]:
    hits = []
    for status, path in await gitops.changed_files(worktree, base_ref):
        if status != "A" and any(fnmatch.fnmatch(path, p) for p in config["protected_paths"]):
            hits.append(f"{status} {path}")
    return hits


async def forbidden_changes(config: Config, worktree: Path, base_ref: str) -> list[str]:
    """'<status> <path>' for each changed file matching forbidden_paths, whatever the change (renames as D + A).

    Matching ignores case: on a case-insensitive filesystem (macOS by default) `.Claude/` is `.claude/`.
    """
    patterns = [p.lower() for p in config.forbidden_paths]
    if not patterns:
        return []
    return [f"{status} {path}" for status, path in await gitops.changed_files(worktree, base_ref, renames=False)
            if any(fnmatch.fnmatchcase(path.lower(), p) for p in patterns)]


async def escalated_paths(config: Config, worktree: Path, base_ref: str) -> list[tuple[str, str, str]]:
    """(status, path, first matching pattern) for each changed file that matches escalate_paths."""
    patterns = config.escalate_paths
    if not patterns:
        return []
    hits = []
    for status, path in await gitops.changed_files(worktree, base_ref, renames=False):
        pattern = _escalate_pattern(patterns, path)
        if pattern is not None:
            hits.append((status, path, pattern))
    return hits


def escalated_among(config: Config, paths: list[str]) -> list[tuple[str, str]]:
    """(path, first matching pattern) for each of `paths` that matches escalate_paths."""
    return [(path, pattern) for path in paths
            if (pattern := _escalate_pattern(config.escalate_paths, path)) is not None]


def _escalate_pattern(patterns: list[str], path: str) -> str | None:
    return next((p for p in patterns if fnmatch.fnmatch(path, p)), None)
