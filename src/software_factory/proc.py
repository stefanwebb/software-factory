"""Small async subprocess helpers shared by the git, gh and gate wrappers."""

from __future__ import annotations

import asyncio
import os
import signal
from dataclasses import dataclass
from pathlib import Path

GRACE = 5.0  # seconds a process gets after SIGTERM before SIGKILL


class CommandError(Exception):
    def __init__(self, cmd: list[str], code: int, output: str):
        self.cmd, self.code, self.output = cmd, code, output
        super().__init__(f"`{' '.join(cmd[:4])}{' …' if len(cmd) > 4 else ''}` exited {code}: {output.strip()[-2000:]}")


@dataclass
class Result:
    code: int
    stdout: str
    stderr: str


async def run(cmd: list[str], cwd: Path, *, input: str | None = None, check: bool = True,
              env: dict[str, str] | None = None) -> Result:
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(cwd),
        stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={**os.environ, **(env or {})}, start_new_session=True,
    )
    try:
        out, err = await proc.communicate(input.encode() if input is not None else None)
    except asyncio.CancelledError:
        await terminate(proc)
        raise
    res = Result(proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace"))
    if check and res.code != 0:
        raise CommandError(cmd, res.code, res.stderr or res.stdout)
    return res


async def terminate(proc: asyncio.subprocess.Process, grace: float = GRACE) -> None:
    """Stop a process and its children (each child runs in its own session)."""
    if proc.returncode is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        except PermissionError:
            # macOS refuses killpg once the group's leader has exited (a zombie): signal the process itself.
            try:
                proc.send_signal(sig)
            except ProcessLookupError:
                return
        try:
            await asyncio.wait_for(proc.wait(), grace)
            return
        except asyncio.TimeoutError:
            continue
