"""Share the page on this machine's Tailscale tailnet while the server runs (`factory serve --tailnet`).

It runs `tailscale serve <port>` in the foreground as a child of the server and stops it when the server
stops. A port that something already serves is left alone. Only `status --json`, `serve status --json`
and `serve <port>` are ever run: never `funnel`, never `--bg`. $FACTORY_TAILSCALE names the command.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

MAC_APP = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
TIMEOUT = 10  # seconds for each `tailscale` call
EARLY_EXIT = 1  # seconds a started `tailscale serve` must stay up to count as started
STOP_WAIT = 5  # seconds to wait after SIGTERM before killing it
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class Unavailable(Exception):
    """The tailnet can't be shared; the message is the one-line reason."""


def find() -> str | None:
    """The `tailscale` command: $FACTORY_TAILSCALE, then PATH, then (on macOS) the app's own binary."""
    if custom := os.environ.get("FACTORY_TAILSCALE"):
        return custom if os.path.isfile(custom) and os.access(custom, os.X_OK) else None
    if found := shutil.which("tailscale"):
        return found
    if sys.platform == "darwin" and os.path.exists(MAC_APP):
        return MAC_APP
    return None


def _last_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _run(binary: str, *args: str) -> str:
    """Run one `tailscale` command and return its stdout; any failure becomes Unavailable."""
    what = f"tailscale {' '.join(a for a in args if a != '--json')}"
    try:
        done = subprocess.run([binary, *args], capture_output=True, text=True, timeout=TIMEOUT,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Unavailable(f"{what} timed out") from None
    except OSError as e:
        raise Unavailable(f"{what} couldn't be run: {e.strerror or e}") from None
    if done.returncode != 0:
        raise Unavailable(f"{what} failed: {_last_line(done.stderr) or f'exit status {done.returncode}'}")
    return done.stdout


def name(binary: str) -> str:
    """This machine's name on the tailnet, e.g. `mac.tail1234.ts.net`."""
    out = _run(binary, "status", "--json")
    try:
        status = json.loads(out)
    except ValueError:
        status = None
    if not isinstance(status, dict):
        raise Unavailable("tailscale status didn't answer with JSON")
    state = status.get("BackendState")
    if state != "Running":
        raise Unavailable(f"Tailscale isn't connected (BackendState: {state})")
    me = status.get("Self")
    dns = me.get("DNSName") if isinstance(me, dict) else None
    dns = dns.rstrip(".").lower() if isinstance(dns, str) else ""
    if not dns:
        raise Unavailable("Tailscale didn't say this machine's name")
    return dns


def _port(target: object) -> int | None:
    """The port of a proxy target on a loopback host (`http://127.0.0.1:8765`, `localhost:8765`, `8765`)."""
    if isinstance(target, int):
        return target
    if not isinstance(target, str):
        return None
    target = target.strip()
    if target.isdigit():
        return int(target)
    parts = urlsplit(target if "://" in target else f"tcp://{target}")
    try:
        port = parts.port
    except ValueError:
        return None
    return port if parts.hostname in LOOPBACK else None


def served_ports(status: dict) -> set[int]:
    """The local ports that `tailscale serve status --json` says are already served."""
    targets: list[object] = []
    for site in (status.get("Web") or {}).values():
        for handler in ((site or {}).get("Handlers") or {}).values() if isinstance(site, dict) else ():
            if isinstance(handler, dict):
                targets.append(handler.get("Proxy"))
    for forward in (status.get("TCP") or {}).values():
        if isinstance(forward, dict):
            targets.append(forward.get("TCPForward"))
    return {port for port in map(_port, targets) if port is not None}


def funnel_on(status: dict) -> bool:
    """Whether `tailscale serve status --json` has Funnel (the public internet) turned on anywhere."""
    allow = status.get("AllowFunnel")
    return isinstance(allow, dict) and any(allow.values())


def is_served(binary: str, port: int) -> bool:
    """Whether something already serves `port` on the tailnet. Funnel turned on refuses sharing altogether:
    the page has no login, and the tailnet name is the one extra Host it would answer to."""
    out = _run(binary, "serve", "status", "--json")
    try:
        status = json.loads(out) if out.strip() else None
    except ValueError:
        status = None
    if not isinstance(status, dict):
        return False
    if funnel_on(status):
        raise Unavailable("this machine has Tailscale Funnel turned on (public internet); turn it off to share")
    return port in served_ports(status)


@dataclass
class Share:
    """The tailnet name the page is shared on; `proc` is the `tailscale serve` this process started, if any."""
    name: str
    proc: subprocess.Popen | None = None
    output: Path | None = None

    @classmethod
    def start(cls, port: int) -> Share:
        binary = find()
        if not binary:
            raise Unavailable("tailscale not found (set FACTORY_TAILSCALE)")
        share = cls(name(binary))
        if is_served(binary, port):
            return share
        fd, path = tempfile.mkstemp(prefix="factory-tailscale-", suffix=".log")
        share.output = Path(path)
        try:
            with os.fdopen(fd, "wb") as out:
                share.proc = subprocess.Popen([binary, "serve", str(port)], stdin=subprocess.DEVNULL,
                                              stdout=out, stderr=subprocess.STDOUT)
        except OSError as e:
            share.stop()
            raise Unavailable(f"tailscale serve couldn't be started: {e.strerror or e}") from None
        try:
            code = share.proc.wait(timeout=EARLY_EXIT)
        except subprocess.TimeoutExpired:
            return share
        reason = _last_line(share.output.read_text(errors="replace")) or f"exit status {code}"
        share.stop()
        raise Unavailable(f"tailscale serve stopped at once: {reason}")

    def stop(self) -> None:
        """Stop the `tailscale serve` this process started; a serve that was already there is never touched."""
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=STOP_WAIT)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if self.output:
            self.output.unlink(missing_ok=True)
            self.output = None


start = Share.start
