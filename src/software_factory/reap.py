"""End the processes an agent run leaves running.

Each run gets a random mark, set as $FACTORY_RUN_MARK on the process it launches, and its process tree is
sampled while it runs, except a sandboxed run in a PID namespace (found by its mark only). When the run ends
(and, for a run the server was stopped in the middle of, at the next startup) every process with proof that
the run started it is ended: SIGTERM, then SIGKILL after a grace period. Proof is one of
  - the run's mark in the process's environment;
  - membership of the sampled tree (same pid and same start time);
  - the process group or session of, or descent from, a process proven by either.
A working directory, a port or a command name is never proof. Pid 1, the factory itself, its process group and
session, and other users' processes are never touched, and each pid's start time is read again just before it
is signalled, so a reused pid is skipped.

Process tables come from /proc on Linux and from libproc and sysctl(KERN_PROCARGS2) on macOS (through ctypes;
`ps` is setuid there, which some sandboxes refuse to run). An environment is only ever asked whether it holds
the exact mark entry: its text is never logged, stored or returned.
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import logging
import os
import secrets as _secrets
import signal
import struct
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .proc import GRACE
from .sandbox import redact

log = logging.getLogger("software_factory")

MARK_VAR = "FACTORY_RUN_MARK"
SAMPLE_SECONDS = 1.0  # how often a running agent's process tree is sampled
POLL = 0.05  # how often the grace period checks whether the signalled processes are gone
WORDS, CHARS = 5, 80  # of a command line, as an ended process is reported
LINUX = sys.platform.startswith("linux")


def new_mark() -> str:
    return _secrets.token_hex(16)


def samples(sandboxed: bool, pid_namespace: bool) -> bool:
    """Whether a run's process tree is sampled: not a sandboxed run whose sandbox kills its PID namespace on exit
    (that one is swept by its mark only)."""
    return not (sandboxed and pid_namespace)


@dataclass
class Proc:
    pid: int
    ppid: int
    pgid: int
    sid: int | None
    uid: int
    started: str
    command: str = ""


# ---- reading the process table ---------------------------------------------------------------------------

def _linux_proc(pid: int) -> Proc | None:
    """From /proc/<pid>/stat (after `(comm)`: state, ppid, pgrp, session, …, starttime as field 22) and the owner
    of /proc/<pid>; None when the process is gone or a zombie."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
        uid = os.stat(f"/proc/{pid}").st_uid
    except (FileNotFoundError, ProcessLookupError):
        return None
    fields = text[text.rindex(")") + 2:].split()
    if fields[0] in ("Z", "X"):
        return None
    return Proc(pid, int(fields[1]), int(fields[2]), int(fields[3]), uid, fields[19])


_libproc = _libc = None
_BSDINFO, _BSDINFO_SIZE, _ZOMBIE = 3, 136, 5  # PROC_PIDTBSDINFO, sizeof(struct proc_bsdinfo), SZOMB


def _mac_libs() -> tuple:
    global _libproc, _libc
    if _libproc is None:
        _libproc = ctypes.CDLL(ctypes.util.find_library("proc"), use_errno=True)
        _libc = ctypes.CDLL(None, use_errno=True)
    return _libproc, _libc


def _mac_proc(pid: int) -> Proc | None:
    """struct proc_bsdinfo: pid, ppid and uid at bytes 12-24, pgid at 100, start time (s, µs) at 120."""
    libproc, _ = _mac_libs()
    buf = ctypes.create_string_buffer(_BSDINFO_SIZE)
    if libproc.proc_pidinfo(pid, _BSDINFO, ctypes.c_uint64(0), buf, _BSDINFO_SIZE) != _BSDINFO_SIZE:
        return None
    status = struct.unpack_from("<I", buf.raw, 4)[0]
    if status == _ZOMBIE:
        return None
    _, ppid, uid = struct.unpack_from("<3I", buf.raw, 12)
    pgid = struct.unpack_from("<I", buf.raw, 100)[0]
    sec, usec = struct.unpack_from("<QQ", buf.raw, 120)
    try:
        sid = os.getsid(pid)
    except OSError:
        sid = None
    return Proc(pid, ppid, pgid, sid, uid, f"{sec}.{usec:06d}")


def _mac_pids() -> list[int]:
    libproc, _ = _mac_libs()
    n = libproc.proc_listallpids(None, 0)
    if n <= 0:
        raise OSError(ctypes.get_errno(), "proc_listallpids failed")
    buf = (ctypes.c_int * (n + 256))()
    n = libproc.proc_listallpids(buf, ctypes.sizeof(buf))
    if n <= 0:
        raise OSError(ctypes.get_errno(), "proc_listallpids failed")
    return [p for p in buf[:n] if p > 0]


def _mac_args(pid: int) -> tuple[list[bytes], list[bytes]] | None:
    """A process's argv and environment from sysctl KERN_PROCARGS2; None when it can't be read."""
    _, libc = _mac_libs()
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t(0)
    if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 4:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        return None
    raw = buf.raw[:size.value]
    argc = struct.unpack_from("<i", raw, 0)[0]
    rest = raw[4:]
    end = rest.find(b"\0")  # the executable's path, then NUL padding
    if end < 0:
        return None
    strings = rest[end:].lstrip(b"\0").split(b"\0")
    argv = strings[:argc]
    env = []
    for s in strings[argc:]:
        if not s:
            break  # the environment ends at an empty string; Apple's own strings follow
        env.append(s)
    return argv, env


def list_processes() -> list[Proc]:
    """Every process this user can see; one that vanishes while it's read is left out."""
    out = []
    if LINUX:
        pids = [int(name) for name in os.listdir("/proc") if name.isdigit()]
        read = _linux_proc
    else:
        pids, read = _mac_pids(), _mac_proc
    for pid in pids:
        try:
            if (p := read(pid)) is not None:
                out.append(p)
        except (OSError, ValueError, IndexError, struct.error):
            continue
    return out


def start_time(pid: int) -> str | None:
    """The process's start time now; None when it's gone (or a zombie) or can't be read."""
    try:
        p = _linux_proc(pid) if LINUX else _mac_proc(pid)
    except (OSError, ValueError, IndexError, struct.error):
        return None
    return p.started if p else None


def has_mark(pid: int, mark: str) -> bool:
    """Whether the process's environment holds exactly `FACTORY_RUN_MARK=<mark>`. Only the answer leaves here."""
    entry = f"{MARK_VAR}={mark}".encode()
    try:
        if LINUX:
            with open(f"/proc/{pid}/environ", "rb") as f:
                return entry in f.read().split(b"\0")
        got = _mac_args(pid)
        return got is not None and entry in got[1]
    except (OSError, ValueError, struct.error):
        return False


def command(pid: int) -> str:
    """The process's command line, '' when it can't be read."""
    try:
        if LINUX:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read().rstrip(b"\0").split(b"\0")
        else:
            got = _mac_args(pid)
            argv = got[0] if got else []
        return " ".join(a.decode(errors="replace") for a in argv)
    except (OSError, ValueError, struct.error):
        return ""


# ---- what belongs to a run -------------------------------------------------------------------------------

def descendants(procs: Iterable[Proc], roots: Iterable[int]) -> set[int]:
    """The pids of every descendant of `roots` (not the roots themselves)."""
    children: dict[int, list[int]] = {}
    for p in procs:
        children.setdefault(p.ppid, []).append(p.pid)
    out: set[int] = set()
    todo = list(roots)
    while todo:
        for child in children.get(todo.pop(), []):
            if child not in out:
                out.add(child)
                todo.append(child)
    return out


def _never() -> tuple[int, int, int, int]:
    """The factory's pid, group, session and uid: never ended, nor anything in its group or session."""
    me = os.getpid()
    return me, os.getpgid(me), os.getsid(me), os.getuid()


def _excluded(p: Proc, never: tuple[int, int, int, int]) -> bool:
    me, group, session, uid = never
    return p.pid <= 1 or p.pid == me or p.pgid == group or p.sid == session or p.uid != uid


def tree(root: int, label: str) -> list[dict]:
    """The sampled tree: `root` and its descendants, as {pid, started}; [] when the table can't be read."""
    try:
        procs = list_processes()
        members = {root} | descendants(procs, [root])
        return [{"pid": p.pid, "started": p.started} for p in procs if p.pid in members]
    except Exception as e:
        log.warning("run %s: couldn't sample its processes: %s", label, e)
        return []


def find(mark: str | None, seen: Iterable[dict], label: str, procs: list[Proc] | None = None) -> list[Proc]:
    """The run's processes still running: marked or sampled ones, their groups, sessions and descendants."""
    try:
        procs = list_processes() if procs is None else procs
        known = {(int(s["pid"]), str(s["started"])) for s in seen}
        never = _never()
        candidates = [p for p in procs if not _excluded(p, never)]
        roots = {p.pid for p in candidates if (p.pid, p.started) in known or (mark and has_mark(p.pid, mark))}
        groups = {p.pgid for p in candidates if p.pid in roots and p.pgid > 1}
        sessions = {p.sid for p in candidates if p.pid in roots and p.sid is not None and p.sid > 1}
        below = descendants(procs, roots)
        found = [p for p in candidates if p.pid in roots or p.pid in below or p.pgid in groups or p.sid in sessions]
        for p in found:
            p.command = command(p.pid)
        return found
    except Exception as e:
        log.warning("run %s: couldn't look for the processes it left running: %s", label, e)
        return []


# ---- ending them -----------------------------------------------------------------------------------------

def _signal(procs: list[Proc], sig: int, label: str) -> list[Proc]:
    """Signal each process that is still the same one (its start time unchanged); returns those signalled."""
    out = []
    for p in procs:
        if start_time(p.pid) != p.started:
            continue
        try:
            os.kill(p.pid, sig)
            out.append(p)
        except ProcessLookupError:
            continue
        except OSError as e:
            log.warning("run %s: couldn't signal process %d: %s", label, p.pid, e)
    return out


def _alive(procs: list[Proc]) -> list[Proc]:
    return [p for p in procs if start_time(p.pid) == p.started]


async def end(found: list[Proc], label: str, grace: float = GRACE) -> list[Proc]:
    """SIGTERM, then SIGKILL for those still running after `grace` seconds; returns the processes signalled."""
    try:
        ended = await asyncio.to_thread(_signal, found, signal.SIGTERM, label)
        deadline = time.monotonic() + grace
        left = ended
        while left and time.monotonic() < deadline:
            await asyncio.sleep(POLL)
            left = await asyncio.to_thread(_alive, left)
        if left:
            await asyncio.to_thread(_signal, left, signal.SIGKILL, label)
        return ended
    except Exception as e:
        log.warning("run %s: couldn't end the processes it left running: %s", label, e)
        return []


def end_sync(found: list[Proc], label: str, grace: float = GRACE) -> list[Proc]:
    """`end` for synchronous callers (the factory's startup)."""
    try:
        ended = _signal(found, signal.SIGTERM, label)
        deadline = time.monotonic() + grace
        left = ended
        while left and time.monotonic() < deadline:
            time.sleep(POLL)
            left = _alive(left)
        if left:
            _signal(left, signal.SIGKILL, label)
        return ended
    except Exception as e:
        log.warning("run %s: couldn't end the processes it left running: %s", label, e)
        return []


def describe(cmd: str, secrets: Iterable[str]) -> str:
    """How an ended process is reported: its command's first words, cut short, with secrets redacted."""
    return " ".join(redact(cmd, secrets).split()[:WORDS])[:CHARS]


def summary(role: str, commands: list[str]) -> str:
    """The activity line for the processes a run's sweep ended."""
    n = len(commands)
    listed = "; ".join(commands[:5]) + ("; …" if n > 5 else "")
    return f"ended {n} process{'' if n == 1 else 'es'} the {role} left running: {listed}"
