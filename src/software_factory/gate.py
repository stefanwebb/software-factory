"""The deterministic gate: does the job's branch pass the repo's own checks?

It runs the main checkout's factory/checks.sh inside the job's worktree, so a
branch can't change the checks it is judged by. It also fails any branch that
modifies or deletes a protected path, or adds, modifies, deletes or renames a
forbidden one (by default anything under .claude/). The checks run the
branch's own code (tests the builder wrote), so with [sandbox] on they run
inside the sandbox.
"""

from __future__ import annotations

import asyncio
import errno
import fnmatch
import math
import os
import stat
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from . import gitops
from .claude import child_env
from .config import Config
from .proc import terminate
from .sandbox import Launch

TAIL = 80
REPORT_MAX_BYTES = 5 * 1024 * 1024


def report_snapshot(path: Path) -> tuple | None:
    """(inode, device, size, mtime_ns) of path itself (not a symlink's target), or None when it's absent."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st.st_ino, st.st_dev, st.st_size, st.st_mtime_ns


def _read_report(worktree: Path, rel: str, before: tuple | None, start: float) -> tuple[bytes | None, str]:
    """(bytes, "") for a fresh regular-file report inside the worktree, else (None, reason)."""
    root = os.path.realpath(worktree)
    if os.path.commonpath([root, os.path.realpath(Path(worktree) / rel)]) != root:
        return None, f"{rel} is outside the worktree"
    # The checks may leave a process behind that swaps a folder for a symlink after the realpath check, so the
    # path is walked from an fd on the worktree, refusing a symlink at every level, and checked on what was opened.
    *folders, name = PurePosixPath(rel).parts
    fd = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in folders:
            try:
                parent, fd = fd, os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd)
            except FileNotFoundError:
                return None, f"{rel} not found"
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    return None, f"{rel} isn't a regular file"
                raise
            os.close(parent)
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None, f"{rel} not found"
        if not stat.S_ISREG(st.st_mode):
            return None, f"{rel} isn't a regular file"
        try:
            parent, fd = fd, os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.ENOTDIR):
                return None, f"{rel} isn't a regular file"
            raise
        os.close(parent)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev):
            return None, f"{rel} isn't a regular file"
        if (fst.st_ino, fst.st_dev, fst.st_size, fst.st_mtime_ns) == before or fst.st_mtime < math.floor(start):
            return None, f"{rel} wasn't written by this run"
        too_big = f"{rel} is larger than 5 MiB"
        if fst.st_size > REPORT_MAX_BYTES:
            return None, too_big
        chunks, size = [], 0
        while size <= REPORT_MAX_BYTES and (chunk := os.read(fd, REPORT_MAX_BYTES + 1 - size)):
            chunks.append(chunk)
            size += len(chunk)
    finally:
        os.close(fd)
    if size > REPORT_MAX_BYTES:
        return None, too_big
    return b"".join(chunks), ""


def keep_report(worktree: Path, rel: str, dest: Path, before: tuple | None, start: float) -> str:
    """Copy the checks' JUnit report to dest if this run wrote it, else remove dest; the summary bullet. Never raises.

    The report comes from the branch's own tests, so it may be missing, stale, a symlink, a FIFO or huge.
    """
    try:
        data, reason = _read_report(worktree, rel, before, start)
        if data is not None:
            dest.write_bytes(data)
            return f"Test report: kept {rel} as {dest.name}"
    except Exception as e:  # noqa: BLE001 - a bad report must never break the gate
        reason = f"{rel} couldn't be read ({e})"
    try:
        dest.unlink(missing_ok=True)
    except OSError:
        pass
    return f"Test report: none kept: {reason}"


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
        pattern = next((p for p in patterns if fnmatch.fnmatch(path, p)), None)
        if pattern is not None:
            hits.append((status, path, pattern))
    return hits


async def run_checks(config: Config, worktree: Path, emit: Callable[[str], None], procs: set,
                     launch: Launch | None = None) -> tuple[int, str, int]:
    start = time.monotonic()
    cmd, env = ["bash", str(config.paths.checks)], child_env(FACTORY_WORKTREE=str(worktree))
    if launch is not None:
        cmd, env = launch.wrap(cmd), launch.env
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(worktree), stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL, env=env, start_new_session=True,
    )
    procs.add(proc)
    lines: list[str] = []

    async def pump() -> None:
        assert proc.stdout
        while line := await proc.stdout.readline():
            text = line.decode(errors="replace").rstrip("\n")
            lines.append(text)
            emit(text)

    try:
        await asyncio.wait_for(pump(), config["checks_timeout"])
        code = await proc.wait()
    except asyncio.TimeoutError:
        await terminate(proc)
        lines.append(f"factory: checks.sh killed after {config['checks_timeout']}s")
        emit(lines[-1])
        code = 124
    except asyncio.CancelledError:
        await terminate(proc)
        raise
    finally:
        procs.discard(proc)
    return code, "\n".join(lines), int(time.monotonic() - start)


async def gate(config: Config, job: dict, round_dir: Path, *, merge: bool, base_ref: str,
               emit: Callable[[str], None], procs: set, launch: Launch | None = None) -> str:
    """Write round-N/checks.md (or merge-checks.md) and return PASS or FAIL."""
    worktree = Path(job["worktree"])
    report_rel = config.checks_report
    commit = await gitops.head(worktree)
    protected = await protected_changes(config, worktree, base_ref)
    for p in protected:
        emit(f"factory: protected path changed: {p}")
    forbidden = await forbidden_changes(config, worktree, base_ref)
    for p in forbidden:
        emit(f"factory: forbidden path changed: {p}")
    if report_rel:
        before, start = report_snapshot(worktree / report_rel), time.time()
    code, log, seconds = await run_checks(config, worktree, emit, procs, launch)
    verdict = "PASS" if code == 0 and not protected and not forbidden else "FAIL"
    name = "merge-checks" if merge else "checks"
    round_dir.mkdir(parents=True, exist_ok=True)
    (round_dir / f"{name}.log").write_text(log + "\n")
    tail = "\n".join(log.rstrip().splitlines()[-TAIL:])
    summary = [
        f"checks.sh {'passed' if code == 0 else f'failed with exit {code}'} in {seconds}s",
        "Protected paths: " + (f"changed: {', '.join(protected)}" if protected else "none changed"),
        "Forbidden paths: " + (f"changed: {', '.join(forbidden)}" if forbidden else "none changed"),
        f"Commit {commit[:7]}" + (f", after syncing with origin/{job['base']}" if merge else ""),
    ]
    if report_rel:
        summary.append(keep_report(worktree, report_rel, round_dir / f"{name}-report.xml", before, start))
    (round_dir / f"{name}.md").write_text(
        f"GATE: {verdict}\nCOMMIT: {commit}\n\n## Summary\n" + "\n".join(f"- {s}" for s in summary)
        + "\n\n## Protected paths\n" + ("\n".join(f"- {p}" for p in protected) if protected else "None changed.")
        + "\n\n## Forbidden paths\n" + ("\n".join(f"- {p}" for p in forbidden) if forbidden else "None changed.")
        + f"\n\n## checks.sh\nExit {code} in {seconds}s. Last {TAIL} lines of {name}.log:\n\n```\n{tail}\n```\n"
    )
    return verdict
